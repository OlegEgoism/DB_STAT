"""Background maintenance jobs (VACUUM/ANALYZE/EXPLAIN) and backend termination.

Обе операции запускает администратор, они аудируются и работают с целевой БД через пул соединений.
"""

import logging
import time
from functools import partial

import psycopg2
from django.conf import settings
from django.db import close_old_connections
from django.http import JsonResponse
from django.utils import timezone
from psycopg2 import sql

from db_statistics.job_locks import submit_job, with_job_lock
from db_statistics.models import MaintenanceJob
from db_statistics.queries import maintenance_sql
from db_statistics.views.audit import MAINTENANCE_OPERATION_LABELS, _backend_termination_audit_info, _maintenance_operation_audit_info, _write_audit
from db_statistics.views.auth import _current_db_user, _destructive_action_permission_error, _require_payload_connection
from db_statistics.views.distribution import count_distribution
from db_statistics.views.helpers import _read_json_body
from db_statistics.views.pool import NOT_RESPONDING_MESSAGE, QUERY_CANCELED_SQLSTATE, ServerNotRespondingError, TargetServer, _fetch_db_row, _open_database_connection, _query_or_error, _safe_db_error_message

logger = logging.getLogger(__name__)


def _stop_backend(request, *, kind, invalid_pid_message, not_found_message, failed_message, success_message, audit_action_type, audit_label, cancel_only=False):
    """Общая логика отмены запроса (cancel_only) и завершения сессии.

    Различия — что именно показывала строка (kind: query, session, lock или idle_transaction,
    см. performance_sql.backend_token_sql) и формулировки сообщений/аудита,
    поэтому текст сообщений передаётся вызывающей стороной, а не собирается
    здесь по шаблону (у "запроса" и "сессии" разный род в русском —
    "не найден"/"не найдена").
    """
    permission_error = _destructive_action_permission_error(request)
    if permission_error:
        return permission_error
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response

    try:
        pid = int(payload.get("pid"))
        if pid <= 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return JsonResponse({"ok": False, "message": invalid_pid_message}, status=400)

    token = str(payload.get("token") or "")
    if not token:
        return JsonResponse({"ok": False, "message": "Страница устарела: обновите её и повторите действие"}, status=400)

    stop_query = partial(maintenance_sql.stop_backend_sql, kind=kind, cancel_only=cancel_only)
    row, error_response = _query_or_error(f"Не удалось {'отменить запрос' if cancel_only else 'завершить процесс'} с PID {pid}", lambda: _fetch_db_row(db_connection, stop_query, [pid, token]))
    if error_response:
        return error_response

    if not row:
        return JsonResponse({"ok": False, "message": not_found_message(pid)}, status=404)
    if not row[0]:
        return JsonResponse({"ok": False, "message": failed_message(pid)}, status=409)

    _write_audit(audit_action_type, _backend_termination_audit_info(audit_label, db_connection, row), db_user=_current_db_user(request))
    return JsonResponse({"ok": True, "message": success_message(pid), "pid": pid})


def _serialize_maintenance_job(job):
    """Преобразует сохранённую задачу в безопасный ответ API."""
    return {
        "id": str(job.pk),
        "kind": "maintenance",
        "connection_id": job.connection_id,
        "connection_name": job.connection.name,
        "username": job.user.login if job.user else "—",
        "status": job.status,
        "operation": job.operation,
        "schema_name": job.schema_name,
        "table_name": job.table_name,
        "message": job.message,
        "details": job.details,
        "statistics": job.statistics,
        "duration_seconds": job.duration_seconds,
        "created": job.created.isoformat(),
        "started": job.started.isoformat() if job.started else None,
        "finished": job.finished.isoformat() if job.finished else None,
    }


def _stop_abandoned_run(db_connection, job_id):
    """Прерывает на сервере операцию, которую приложение перестало ждать: через PgBouncer сервер сам её не остановит."""
    try:
        _fetch_db_row(db_connection, maintenance_sql.STOP_PREVIOUS_RUN_SQL, [f"db-stat-job-{job_id}"])
    except psycopg2.Error as exc:
        logger.warning("Не удалось прервать операцию job_id=%s на сервере: %s", job_id, exc)


class _JobRefusedError(Exception):
    """Операцию нельзя выполнять; текст исключения — причина для пользователя."""


def _check_job_allowed(job):
    """Между постановкой в очередь и запуском подключение могли удалить, а автора — отключить."""
    if not job.connection.is_active:
        raise _JobRefusedError("Операция не выполнена: подключение удалено")
    if job.user and not job.user.is_active:
        raise _JobRefusedError("Операция не выполнена: её автор отключён")


_FAILURE_REASONS = {
    "25006": "Сервер доступен только для чтения: это реплика",
    "3F000": "Такой схемы больше нет",
    "42501": "У роли подключения нет прав на эту операцию",
    "42P01": "Такой таблицы больше нет",
    "42704": "Такой таблицы больше нет",
    "53100": "На сервере закончилось место на диске",
    "53200": "Серверу не хватило памяти",
    "55P03": "Таблица занята другой операцией: посмотрите вкладку «Блокировки»",
    "57P01": "Сессию операции завершили на сервере",
}


def _failure_reason(exc, elapsed_seconds):
    """Причина сбоя словами или None, если она видна только в журнале."""
    if isinstance(exc, ServerNotRespondingError):
        return NOT_RESPONDING_MESSAGE
    if exc.pgcode == QUERY_CANCELED_SQLSTATE:
        limit_seconds = settings.DB_BACKGROUND_STATEMENT_TIMEOUT_MS / 1000
        if limit_seconds and elapsed_seconds >= limit_seconds:
            return f"Превышен предел времени: {limit_seconds / 60:g} мин. Его задаёт DB_BACKGROUND_STATEMENT_TIMEOUT_MS"
        return "Операцию отменили на сервере"
    return _FAILURE_REASONS.get(exc.pgcode)


def _stop_previous_run(cursor, job_id):
    """Помечает сессию именем задачи и завершает её прошлый запуск, если он ещё идёт на сервере."""
    application_name = f"db-stat-job-{job_id}"
    deadline = time.monotonic() + 30
    while True:
        cursor.execute(maintenance_sql.STOP_PREVIOUS_RUN_SQL, [application_name])
        if not cursor.fetchall() or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    cursor.execute("SET application_name = %s", [application_name])


def _read_table_statistics(cursor, server, schema_name, table_name, analyzed_after):
    """Статистика таблицы после операции или None, если сервер её ещё не обновил.

    До PostgreSQL 15 счётчики приходят с задержкой. analyzed_after — момент начала операции с ANALYZE:
    пока его результата не видно, это цифры до операции, и показывать их нельзя.
    """
    query = maintenance_sql.table_statistics_sql(server)
    deadline = time.monotonic() + 5
    while True:
        cursor.execute(query, [schema_name, table_name])
        row = cursor.fetchone()
        if not row or analyzed_after is None or (row[4] and row[4] >= analyzed_after):
            break
        if time.monotonic() > deadline:
            return None
        time.sleep(0.3)
    if row and analyzed_after and server.is_greenplum:
        # Координатор узнаёт об ANALYZE раньше, чем сегменты обновляют свои счётчики.
        time.sleep(1.5)
        cursor.execute(query, [schema_name, table_name])
        row = cursor.fetchone()
    return row


def _perform(job):
    """Выполняет операцию задачи на целевом сервере. Возвращает (строки плана, статистика для окна результата)."""
    operation, schema_name, table_name = job.operation, job.schema_name, job.table_name
    # VACUUM запрещён внутри транзакции, поэтому autocommit включается
    # сразу после открытия соединения, до выполнения запроса.
    with _open_database_connection(job.connection, background=True) as connection:
        connection.autocommit = True
        with connection.cursor() as cursor:
            _stop_previous_run(cursor, job.pk)
            if operation == "row_distribution":
                distribution = count_distribution(connection, schema_name, table_name, allow_estimate=False)
                if distribution is None:
                    raise _JobRefusedError("Выбранная таблица не найдена")
                return [], distribution
            return _perform_maintenance(cursor, TargetServer(connection), operation, schema_name, table_name)


def _perform_maintenance(cursor, server, operation, schema_name, table_name):
    table_identifier = sql.Identifier(schema_name, table_name)
    analyzed_after = None
    if operation != "explain_analyze":
        cursor.execute(maintenance_sql.can_maintain_sql(server), [schema_name, table_name])
        if cursor.fetchone() == (False,):
            raise _JobRefusedError(f"Нет прав на обслуживание таблицы {schema_name}.{table_name} или её партиций: нужен их владелец или владелец базы")
        cursor.execute("SELECT clock_timestamp()")
        analyzed_after = cursor.fetchone()[0]
    cursor.execute(maintenance_sql.operation_statement(operation, table_identifier))
    details = [str(row[0]) for row in cursor.fetchmany(500)] if operation == "explain_analyze" else []
    # После VACUUM принудительно обновляем оценки планировщика.
    # В Greenplum/Greengage значения pg_stat_user_tables на
    # coordinator без ANALYZE могут оставаться устаревшими.
    if operation in {"vacuum", "vacuum_full"}:
        cursor.execute(sql.SQL("ANALYZE {table}").format(table=table_identifier))
    # Greenplum 6 после VACUUM FULL не сбрасывает счётчики сегментов: мёртвые строки остались бы на экране.
    has_stale_counters = operation == "vacuum_full" and server.is_greenplum and server.version_num < 100000
    row = None if has_stale_counters else _read_table_statistics(cursor, server, schema_name, table_name, analyzed_after)
    if not row:
        return details, None
    last_vacuum = max(filter(None, row[2:4]), default=None)
    last_analyze = max(filter(None, row[4:6]), default=None)
    return details, {"live_rows": int(row[0]), "dead_rows": int(row[1]), "last_vacuum": last_vacuum and last_vacuum.isoformat(), "last_analyze": last_analyze and last_analyze.isoformat(), "is_estimate": True}


def _submit_maintenance_job(job_id):
    # Подсчёт строк запускают и аналитики: в общей очереди он задерживал бы VACUUM администратора.
    is_count = MaintenanceJob.objects.filter(pk=job_id, operation="row_distribution").exists()
    submit_job(settings.DISTRIBUTION_JOB_EXECUTOR if is_count else settings.MAINTENANCE_JOB_EXECUTOR, _run_maintenance_operation, job_id)


@with_job_lock
def _run_maintenance_operation(job_id):
    """Выполняет операцию над таблицей в фоне и обновляет состояние задачи."""
    close_old_connections()
    # Подключение читается до захвата задачи: его правка отменяет очередь, поэтому захваченная задача не уйдёт на новый адрес.
    job = MaintenanceJob.objects.select_related("connection", "user").filter(pk=job_id).first()
    claimed = MaintenanceJob.objects.filter(pk=job_id, status="queued").update(status="running", message="Операция выполняется", started=timezone.now())
    if not job or not claimed:
        close_old_connections()
        return
    schema_name = job.schema_name
    table_name = job.table_name
    operation = job.operation
    username = job.user.login if job.user else "system"
    db_connection = job.connection
    started_at = time.monotonic()
    try:
        _check_job_allowed(job)
        details, statistics = _perform(job)
    except _JobRefusedError as exc:
        result = {"status": "failed", "message": str(exc), "details": []}
    except psycopg2.Error as exc:
        if isinstance(exc, ServerNotRespondingError):
            _stop_abandoned_run(db_connection, job_id)
        # Routed through _safe_db_error_message (like every other DB-facing
        # endpoint) instead of the raw str(exc): the admin who owns this job
        # can still see the full driver error in the server log this logs to.
        action_description = f"Не удалось выполнить {MAINTENANCE_OPERATION_LABELS.get(operation, operation.upper())} для {schema_name}.{table_name}"
        message = _safe_db_error_message(action_description, exc)
        reason = _failure_reason(exc, time.monotonic() - started_at)
        result = {"status": "failed", "message": f"{action_description}. {reason}" if reason else message, "details": []}
    except Exception:
        # This runs on a background thread (ThreadPoolExecutor) with no caller
        # waiting on the Future — anything other than psycopg2.Error used to
        # propagate into the discarded Future and vanish with no log line and
        # no status update, leaving the job stuck in "running" forever (only
        # apps.py's startup recovery would ever notice). Catch-all here so a
        # bug always still marks the job failed and gets logged.
        logger.exception("Непредвиденная ошибка при выполнении задачи обслуживания job_id=%s", job_id)
        result = {"status": "failed", "message": "Внутренняя ошибка при выполнении операции. Подробности см. в журнале сервера приложения", "details": []}
    else:
        result = {"status": "completed", "message": "Операция успешно завершена", "details": details, "statistics": statistics}
    result["duration_seconds"] = round(time.monotonic() - started_at, 3)

    MaintenanceJob.objects.filter(pk=job_id).update(status=result["status"], message=result["message"], details=result.get("details", []), statistics=result.get("statistics"), duration_seconds=result["duration_seconds"], finished=timezone.now())

    audit_info = _maintenance_operation_audit_info(operation, db_connection, schema_name, table_name, ("успешно завершено" if result["status"] == "completed" else "ошибка выполнения"), result.get("message") if result["status"] == "failed" else None)
    _write_audit(operation, audit_info, username=username)
    close_old_connections()
