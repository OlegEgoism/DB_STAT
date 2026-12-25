"""Сбор истории показателей и события о проблемах.

Отдельного планировщика нет: каждый серверный процесс раз в полминуты смотрит, какие подключения пора опросить.
Подключение достаётся одному процессу — тому, кто первым обновил metrics_collected.
"""

import json
import logging
import time
import urllib.request
from datetime import datetime, timedelta
from http.client import HTTPException

import psycopg2
from django.conf import settings
from django.db import OperationalError, ProgrammingError, connections
from django.db.models import Q
from django.utils import timezone
from psycopg2.pool import PoolError

from db_statistics.models import DBConnection, HealthEvent, MetricSample
from db_statistics.queries import health_sql
from db_statistics.views.health import compare_replicas, run_checks
from db_statistics.views.pool import SectionReader

logger = logging.getLogger(__name__)
POLL_SECONDS = 30
# Размер базы на больших кластерах считается долго, поэтому обновляется раз в час.
SIZE_INTERVAL = timedelta(hours=1)


def _claim(connection_id, now):
    """True, если опрос подключения достался этому процессу."""
    due = Q(metrics_collected__isnull=True) | Q(metrics_collected__lte=now - timedelta(seconds=settings.METRICS_INTERVAL_SECONDS))
    return bool(DBConnection.objects.filter(due, pk=connection_id, is_active=True).update(metrics_collected=now))


def _database_size(reader, db_connection, now):
    """Размер базы: замер не чаще раза в час, в том числе неудачный — на большой базе он может не укладываться в предел."""
    previous = MetricSample.objects.filter(connection=db_connection, is_available=True, created__gte=now - SIZE_INTERVAL).order_by("-created").first()
    measured = previous and previous.values.get("size_measured")
    if measured and now - datetime.fromisoformat(measured) < SIZE_INTERVAL:
        return {"size_bytes": previous.values.get("size_bytes"), "size_measured": measured}
    try:
        size = reader.fetch(health_sql.DATABASE_SIZE_SQL)[0][0]
    except psycopg2.Error as exc:
        logger.info("Размер базы «%s» не получен: %s", db_connection.name, exc)
        size = None
    return {"size_bytes": size, "size_measured": now.isoformat()}


def _read_values(reader, db_connection, now):
    try:
        *row, hidden = reader.fetch(health_sql.metrics_sql)[0]
    except psycopg2.Error as exc:
        if exc.pgcode is None:
            raise
        # Сервер ответил отказом (например, по таймауту): он доступен, нет только этого замера.
        logger.info("Показатели «%s» не получены: SQLSTATE %s", db_connection.name, exc.pgcode)
        return {}
    values = {key: int(value or 0) for key, value in zip(("connections", "active", "longest_transaction", "transactions", "blocks_hit", "blocks_read"), row, strict=True)}
    if hidden:
        # Роль не видит чужих сессий: ноль был бы неправдой.
        values.update(active=None, longest_transaction=None)
    return {**values, **_database_size(reader, db_connection, now)}


def collect(db_connection):
    """Один замер: показатели в историю, результаты проверок — в события."""
    now = timezone.now()
    try:
        with SectionReader(db_connection) as reader:
            values = _read_values(reader, db_connection, now)
            checks = run_checks(reader, is_greenplum=db_connection.is_greenplum_compatible)
    except PoolError:
        # Все соединения заняты пользователями приложения: о самом сервере это ничего не говорит.
        logger.info("Замер «%s» пропущен: пул соединений занят", db_connection.name)
        return
    except psycopg2.Error as exc:
        logger.warning("Подключение «%s» недоступно для сбора показателей: %s", db_connection.name, exc)
        previous = MetricSample.objects.filter(connection=db_connection).order_by("-created").first()
        MetricSample.objects.create(connection=db_connection, created=now, is_available=False)
        # Тревога — со второй неудачи подряд: один обрыв сети не повод будить дежурного.
        # Остальные проверки не выполнялись, поэтому их события не меняются.
        if previous and not previous.is_available:
            update_events(db_connection, [{"key": "availability", "label": "Доступность", "level": "danger", "value": "—", "details": "Не удалось подключиться к серверу или получить ответ"}])
        return
    compare_replicas(db_connection, checks)
    replicas = next(check["value"] for check in checks if check["key"] == "replicas")
    if replicas.isdigit():
        values["replicas"] = int(replicas)
    MetricSample.objects.create(connection=db_connection, created=now, values=values)
    update_events(db_connection, [{"key": "availability", "label": "Доступность", "level": "ok", "value": "", "details": "Сервер отвечает"}, *checks])


def update_events(db_connection, checks):
    """Открывает событие, когда проверка перешла в «внимание» или «критично», и закрывает, когда вернулась в норму.

    Сообщение отправляется только о критичном: иначе они шли бы от каждой минутной блокировки. Если отправить не удалось,
    следующая проверка попробует снова. Об окончании сообщается, если о начале сообщили.
    """
    open_events = {event.key: event for event in HealthEvent.objects.filter(connection=db_connection, resolved__isnull=True)}
    for check in checks:
        event = open_events.get(check["key"])
        if check["level"] == "ok" and event:
            HealthEvent.objects.filter(pk=event.pk).update(resolved=timezone.now())
            if event.notified:
                _notify(db_connection, "Восстановлено", check)
        elif check["level"] in ("warning", "danger"):
            if not event:
                event = HealthEvent.objects.create(connection=db_connection, key=check["key"], label=check["label"], level=check["level"], message=check["details"])
            elif event.level != check["level"]:
                HealthEvent.objects.filter(pk=event.pk).update(level=check["level"], message=check["details"])
            if check["level"] == "danger" and not event.notified and _notify(db_connection, "Критично", check):
                HealthEvent.objects.filter(pk=event.pk).update(notified=True)


def _notify(db_connection, title, check):
    """Отправляет сообщение на ALERT_WEBHOOK_URL в формате {"text": …}: его понимают Slack, Mattermost и Rocket.Chat. True — отправлено."""
    if not settings.ALERT_WEBHOOK_URL:
        return False
    text = f"DB STAT · {title}: {db_connection.name} — {check['label']}. {check['details']}"
    request = urllib.request.Request(settings.ALERT_WEBHOOK_URL, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10):
            return True
    except (OSError, ValueError, HTTPException) as exc:
        # Адрес может содержать секретный ключ, поэтому в журнал он не пишется.
        logger.warning("Уведомление не отправлено: %s", type(exc).__name__)
        return False


def collect_due():
    """Опрашивает подключения, для которых подошло время."""
    for db_connection in DBConnection.objects.filter(is_active=True):
        if not _claim(db_connection.pk, timezone.now()):
            continue
        try:
            collect(db_connection)
        except Exception:
            logger.exception("Не удалось собрать показатели подключения «%s»", db_connection.name)


def collect_forever():
    """Тело фонового потока."""
    time.sleep(5)
    while True:
        try:
            collect_due()
        except (OperationalError, ProgrammingError) as exc:
            logger.warning("Не удалось собрать показатели: %s", exc)
        except Exception:
            logger.exception("Не удалось собрать показатели")
        finally:
            connections.close_all()
        time.sleep(POLL_SECONDS)
