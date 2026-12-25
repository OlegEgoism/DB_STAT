"""Вкладка «Состояние»: проверки сервера, события и история показателей."""

import logging
from datetime import timedelta

import psycopg2
from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from db_statistics.models import HealthEvent, MetricSample
from db_statistics.queries import health_sql
from db_statistics.queries.infrastructure_sql import CONFIG_SQL
from db_statistics.views.auth import _require_payload_connection
from db_statistics.views.formatting import _format_bytes, _format_local_datetime
from db_statistics.views.helpers import _read_json_body
from db_statistics.views.infrastructure import _segments_from_rows, _segments_health
from db_statistics.views.pool import SectionReader, ServerNotRespondingError, _query_or_error

logger = logging.getLogger(__name__)

GIGABYTE = 1024**3
# Номера транзакций 32-битные: при 2,1 млрд непросмотренных VACUUM сервер перестаёт принимать запись.
XID_LIMIT = 2_146_483_648
HISTORY_HOURS = (24, 24 * 7, 24 * 30)
HISTORY_POINTS = 300


def _level(value, warning, danger):
    return "danger" if value >= danger else "warning" if value >= warning else "ok"


def _minutes(seconds):
    return f"{int(seconds // 60)} мин"


def _check_connections(rows):
    used, limit = rows[0]
    percent = 100 * used / limit if limit else 0
    return _level(percent, 75, 90), f"{percent:.0f}%", f"Занято {used} из {limit}"


def _check_xid(rows):
    place, database, age = rows[0]
    percent = 100 * age / XID_LIMIT
    return _level(percent, 50, 75), f"{percent:.1f}%", f"Возраст {age / 1e6:.1f} млн, база {database}, {place}"


HIDDEN_DETAILS = "Роль подключения не видит чужие сессии: выдайте ей pg_monitor"


def _check_recovery(rows):
    is_replica, age, is_applied, has_receiver, is_from_archive = rows[0]
    if not is_replica:
        return "ok", "Основной", "Принимает запись"
    age = int(age or 0)
    if is_from_archive:
        # Простаивающий основной сервер и отставание здесь неразличимы, поэтому уровень не повышается.
        return "ok", "Реплика", f"Журнал приходит из архива, последняя транзакция {age} с назад"
    if has_receiver is False:
        return "danger" if age >= 3600 else "warning", "Реплика", f"Нет связи с основным сервером, последняя транзакция {age} с назад"
    # Всё полученное применено: отставания нет, даже если основной сервер давно ничего не писал.
    lag = 0 if is_applied else age
    return _level(lag, 300, 3600), "Реплика", f"Только чтение, отставание {lag} с"


def _check_replicas(rows):
    # pg_basebackup тоже виден как реплика, но это обычное резервное копирование.
    rows = [row for row in rows if row[2] != "backup"]
    if not rows:
        return "ok", "0", "Реплики не подключены"
    if any(row[2] is None for row in rows):
        return "unknown", str(len(rows)), HIDDEN_DETAILS
    lag = max((row[3] or 0) for row in rows)
    level = _level(lag, GIGABYTE, 10 * GIGABYTE)
    details = f"Наибольшее отставание {_format_bytes(lag)}"
    broken = [row for row in rows if row[2] != "streaming"]
    if broken:
        level = "warning" if level == "ok" else level
        details += "; не в потоковом режиме: " + ", ".join(f"{row[0]} ({row[2]})" for row in broken)
    return level, str(len(rows)), details


def compare_replicas(db_connection, checks):
    """Замечает пропавшую реплику: сервер о ней ничего не сообщает, поэтому число сравнивается с историей за сутки."""
    check = next((check for check in checks if check["key"] == "replicas" and check["value"].isdigit()), None)
    if not check:
        return
    since = timezone.now() - timedelta(days=1)
    expected = max((count or 0 for count in MetricSample.objects.filter(connection=db_connection, created__gte=since).values_list("values__replicas", flat=True)), default=0)
    if int(check["value"]) < expected and check["level"] in ("ok", "unknown"):
        check.update(level="warning", details=f"Подключено реплик: {check['value']}, за последние сутки было {expected}")


def _check_slots(rows):
    inactive = [row for row in rows if not row[1]]
    if not inactive:
        return "ok", str(len(rows)), "Неиспользуемых слотов нет"
    name, _active, kept = inactive[0]
    # Слот без потребителя не даёт удалять журнал, пока не кончится диск.
    return "danger" if (kept or 0) >= 10 * GIGABYTE else "warning", str(len(rows)), f"Не используется: {len(inactive)}. Слот {name} удерживает {_format_bytes(kept or 0)} журнала"


def _check_archiver(rows):
    mode, failed_count, last_failed, _last_archived, is_failing = rows[0]
    if mode == "off":
        return "ok", "Выключено", "Архивация журнала не настроена"
    if is_failing:
        return "danger", "Ошибка", f"Последняя попытка не удалась: {_format_local_datetime(last_failed)}, всего ошибок {failed_count}"
    return "ok", "Работает", f"Ошибок с начала статистики: {failed_count}"


def _check_long_transactions(rows):
    count, longest, hidden = rows[0]
    if not count and hidden:
        return "unknown", "—", HIDDEN_DETAILS
    if not count:
        return "ok", "0", "Нет транзакций дольше 15 минут"
    return "danger" if longest >= 4 * 3600 else "warning", str(count), f"Самая долгая: {_minutes(longest)}. Она мешает очистке и может держать блокировки"


def _check_prepared(rows):
    count, longest = rows[0]
    if not count:
        return "ok", "0", "Нет забытых PREPARE TRANSACTION"
    return "danger" if longest >= 3600 else "warning", str(count), f"Самая старая: {_minutes(longest)}. Завершите её: COMMIT PREPARED или ROLLBACK PREPARED"


def _check_waiting(rows):
    count = rows[0][0]
    return _level(count, 1, 10), str(count), "Сессий ждут блокировку: см. вкладку «Блокировки»" if count else "Никто не ждёт блокировку"


def _check_segments(rows):
    level, text = _segments_health(_segments_from_rows(rows))
    return level, {"ok": "Норма"}.get(level, "Внимание"), text


def _check_disk(rows):
    if not rows:
        return "unknown", "—", "Нет данных"
    host, free = rows[0]
    level = "danger" if free < 5 * GIGABYTE else "warning" if free < 20 * GIGABYTE else "ok"
    return level, _format_bytes(free), f"Меньше всего свободно на сервере {host.strip()}"


# (ключ, название, запрос, проверка, только для Greenplum)
CHECKS = (
    ("connections", "Подключения", health_sql.connections_sql, _check_connections, False),
    ("xid", "Возраст транзакций (XID)", health_sql.xid_age_sql, _check_xid, False),
    ("recovery", "Роль сервера", health_sql.recovery_sql, _check_recovery, False),
    ("replicas", "Реплики", health_sql.replicas_sql, _check_replicas, False),
    ("slots", "Слоты репликации", health_sql.slots_sql, _check_slots, False),
    ("archiver", "Архивация журнала", health_sql.ARCHIVER_SQL, _check_archiver, False),
    ("transactions", "Долгие транзакции", health_sql.LONG_TRANSACTIONS_SQL, _check_long_transactions, False),
    ("prepared", "Подготовленные транзакции", health_sql.PREPARED_TRANSACTIONS_SQL, _check_prepared, False),
    ("waiting", "Ожидание блокировок", health_sql.WAITING_SESSIONS_SQL, _check_waiting, False),
    ("segments", "Сегменты", CONFIG_SQL, _check_segments, True),
    ("disk", "Место на дисках сегментов", health_sql.DISK_FREE_SQL, _check_disk, True),
)


def run_checks(reader, *, is_greenplum):
    """Выполняет проверки. Недоступная проверка (нет прав или представления) не мешает остальным."""
    results = []
    for key, label, query, check, greenplum_only in CHECKS:
        if greenplum_only and not is_greenplum:
            continue
        try:
            level, value, details = check(reader.fetch(query))
        except ServerNotRespondingError:
            raise
        except psycopg2.Error as exc:
            if exc.pgcode is None:
                raise  # это обрыв связи, а не отказ одной проверки
            logger.info("Проверка «%s» недоступна: SQLSTATE %s", label, exc.pgcode)
            level, value, details = "unknown", "—", "Недоступно роли подключения или этой версии сервера"
        results.append({"key": key, "label": label, "level": level, "value": value, "details": details})
    return results


@require_http_methods(["POST"])
def health_overview(request):
    """Возвращает результаты проверок и последние события."""
    db_connection, error_response = _require_payload_connection(request, _read_json_body(request))
    if error_response:
        return error_response

    def check():
        with SectionReader(db_connection) as reader:
            checks = run_checks(reader, is_greenplum=db_connection.is_greenplum_compatible)
        compare_replicas(db_connection, checks)
        return checks

    checks, error_response = _query_or_error("Не удалось проверить состояние сервера", check)
    if error_response:
        return error_response
    events = [
        {"level": event.level, "label": event.label, "message": event.message, "created": _format_local_datetime(event.created), "resolved": _format_local_datetime(event.resolved) if event.resolved else None} for event in HealthEvent.objects.filter(connection=db_connection)[:20]
    ]
    return JsonResponse({"ok": True, "checks": checks, "events": events, "collection_interval": settings.METRICS_INTERVAL_SECONDS})


def _rate(current, previous, key, seconds):
    """Прирост счётчика в секунду; None после сброса статистики, когда счётчик стал меньше."""
    if key not in current or key not in previous or current[key] < previous[key]:
        return None
    return round((current[key] - previous[key]) / seconds, 2)


def _history_points(samples):
    """Точки графика. Скорость и доля кэша считаются по приросту счётчиков между соседними точками."""
    points = []
    previous = None
    for sample in samples:
        values = sample.values or {}
        point = {"time": timezone.localtime(sample.created).isoformat(), "is_available": sample.is_available, "tps": None, "cache_hit": None}
        point.update({key: values.get(key) for key in ("connections", "active", "size_bytes")})
        if previous and values and previous.values:
            seconds = max((sample.created - previous.created).total_seconds(), 1)
            point["tps"] = _rate(values, previous.values, "transactions", seconds)
            hits, reads = _rate(values, previous.values, "blocks_hit", 1), _rate(values, previous.values, "blocks_read", 1)
            if hits is not None and reads is not None and hits + reads:
                point["cache_hit"] = round(100 * hits / (hits + reads), 2)
        points.append(point)
        previous = sample
    return points


@require_http_methods(["POST"])
def health_history(request):
    """Возвращает историю показателей за сутки, неделю или месяц."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    hours = payload.get("hours") if payload.get("hours") in HISTORY_HOURS else HISTORY_HOURS[0]
    samples = list(MetricSample.objects.filter(connection=db_connection, created__gte=timezone.now() - timedelta(hours=hours)).order_by("created"))
    # Больше точек экран всё равно не покажет. Недоступность сервера не прореживается.
    step = -(-len(samples) // HISTORY_POINTS) or 1
    samples = [sample for index, sample in enumerate(samples) if index % step == 0 or index == len(samples) - 1 or not sample.is_available]
    return JsonResponse({"ok": True, "hours": hours, "points": _history_points(samples)})
