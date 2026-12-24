from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from db_statistics.queries import infrastructure_sql
from db_statistics.views.auth import _require_greenplum_connection, _require_payload_connection
from db_statistics.views.formatting import _format_local_datetime
from db_statistics.views.helpers import _read_json_body
from db_statistics.views.pool import _fetch_db_resultsets, _fetch_db_rows, _query_or_error


@require_http_methods(["POST"])
def database_overview(request):
    """Возвращает основные показатели и размеры базы данных."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response

    result, error_response = _query_or_error("Не удалось получить обзор БД", lambda: _fetch_db_resultsets(db_connection, (infrastructure_sql.overview_sql, [db_connection.database] * 6), (infrastructure_sql.EXTENSIONS_SQL, None)))
    if error_response:
        return error_response
    overview_rows, extension_rows = result
    row = overview_rows[0]
    total_bytes, index_bytes, temp_bytes, materialized_bytes = (int(value or 0) for value in row[4:8])

    installed_extensions = [{"name": extension_row[0] or "—", "version": extension_row[1] or "—", "schema": extension_row[2] or "—", "description": extension_row[3] or "—"} for extension_row in extension_rows]

    metrics = [
        {"key": "total", "label": "Общий размер БД", "size_bytes": total_bytes},
        {"key": "indexes", "label": "Размер индексов", "size_bytes": index_bytes},
        {"key": "data_without_indexes", "label": "Размер БД без индексов", "size_bytes": max(total_bytes - index_bytes, 0)},
        {"key": "temp_tables", "label": "Размер временных таблиц", "size_bytes": temp_bytes},
        {"key": "materialized_views", "label": "Размер материализованных представлений", "size_bytes": materialized_bytes},
    ]
    memory_settings = [
        {"key": "statement_mem", "label": "Память на один запрос", "setting": "statement_mem", "value": row[1] or "—"},
        {"key": "max_statement_mem", "label": "Максимальная память на запрос", "setting": "max_statement_mem", "value": row[2] or "—"},
        {"key": "gp_vmem_protect_limit", "label": "Лимит виртуальной памяти сегмента", "setting": "gp_vmem_protect_limit", "value": row[3] or "—"},
    ]
    connection_info = [{"label": "Хост", "value": db_connection.host}, {"label": "Порт", "value": db_connection.port}]
    role_counts = [{"label": "Пользователи", "count": int(row[8] or 0)}, {"label": "Группы", "count": int(row[9] or 0)}]
    connection_slots = [
        {"key": "current_connections", "label": "Текущие подключения", "value": int(row[10] or 0)},
        {"key": "max_connections", "label": "Максимум подключений", "value": int(row[11] or 0)},
        {"key": "usage_percent", "label": "Использование", "value": float(row[12] or 0)},
    ]
    transaction_total = int(row[24] or 0) + int(row[25] or 0)
    activity_stats = [
        {"key": "xact_commit", "label": "Коммитов", "value": int(row[24] or 0)},
        {"key": "xact_rollback", "label": "Роллбеков", "value": int(row[25] or 0)},
        {"key": "total_transactions", "label": "Всего транзакций", "value": transaction_total},
        {"key": "rollback_percent", "label": "Откат (Rollback), %", "value": f"{float(row[26] or 0):.2f}%"},
        {"key": "cache_hit_percent", "label": "Доля попаданий в кэш", "value": f"{float(row[27] or 0):.2f}%"},
        {"key": "xid_age", "label": "Возраст транзакций (XID)", "value": int(row[28] or 0)},
    ]
    basic_settings = [
        {"key": "host", "label": "Хост", "value": db_connection.host},
        {"key": "port", "label": "Порт", "value": db_connection.port},
        {"key": "server_uptime", "label": "Время работы БД", "value": str(row[14]) if row[14] else "—"},
        {"key": "server_started_at", "label": "Запущена", "value": _format_local_datetime(row[13])},
        {"key": "server_version", "label": "Версия сервера", "value": row[15] or "—"},
        {"key": "server_encoding", "label": "Кодировка сервера", "value": row[16] or "—"},
        {"key": "timezone", "label": "Часовой пояс", "value": row[17] or "—"},
        {"key": "superuser_reserved_connections", "label": "Резерв подключений суперпользователя", "value": row[18] or "—"},
        {"key": "statement_timeout", "label": "Таймаут запроса", "value": row[19] or "—"},
        {"key": "lock_timeout", "label": "Таймаут ожидания блокировки", "value": row[20] or "—"},
        {"key": "idle_in_transaction_session_timeout", "label": "Таймаут простоя в транзакции", "value": row[21] or "—"},
        {"key": "default_transaction_isolation", "label": "Уровень изоляции по умолчанию", "value": row[22] or "—"},
        {"key": "date_style", "label": "Формат даты", "value": row[23] or "—"},
    ]
    return JsonResponse(
        {
            "ok": True,
            "database": db_connection.database,
            "database_version": row[0] or "—",
            "connection_info": connection_info,
            "metrics": metrics,
            "memory_settings": memory_settings,
            "role_counts": role_counts,
            "connection_slots": connection_slots,
            "activity_stats": activity_stats,
            "basic_settings": basic_settings,
            "installed_extensions": installed_extensions,
        }
    )


def _segments_health(segments):
    """Оценка кластера: (уровень, текст). Уровень — ok, warning или danger.

    В кластере без зеркал режим «не синхронизирован» — норма, синхронизировать не с чем.
    """
    data_segments = [item for item in segments if item["segment"] >= 0]
    if not data_segments:
        return "warning", "Нет данных"
    down = sum(1 for item in data_segments if item["status"] != "u")
    if down:
        return "danger", f"Есть проблемы: {down} сегментов не подняты"
    has_mirrors = any(item["role"] == "m" for item in data_segments)
    unsynced = sum(1 for item in data_segments if item["mode"] != "s") if has_mirrors else 0
    if unsynced:
        return "warning", f"Есть проблемы: {unsynced} сегментов не синхронизированы"
    swapped = sum(1 for item in data_segments if item["role"] != item["preferred_role"])
    if swapped:
        return "warning", f"Сегментов не в своей роли: {swapped}. Нужна балансировка: gprecoverseg -r"
    if any(item["segment"] < 0 and item["status"] != "u" for item in segments):
        return "warning", "Сегменты подняты, но резервный координатор не работает"
    return "ok", "Все сегменты подняты и синхронизированы" if has_mirrors else "Все сегменты подняты, зеркал нет"


def _segments_metrics(segments):
    """Показатели сегментов с данными; координатор не учитывается."""
    data_segments = [item for item in segments if item["segment"] >= 0]
    up = sum(1 for item in data_segments if item["status"] == "u")
    values = [
        ("Общее количество сегментов", len(data_segments)),
        ("Cегменты работают", up),
        ("Cегменты не работают", len(data_segments) - up),
        ("Cинхронизированные сегменты", sum(1 for item in data_segments if item["mode"] == "s")),
        ("Основные сегменты", sum(1 for item in data_segments if item["role"] == "p")),
        ("Зеркальные сегменты", sum(1 for item in data_segments if item["role"] == "m")),
        # Округление вниз: 100 % только тогда, когда работают все сегменты.
        ("Процент здоровья", up * 100 // len(data_segments) if data_segments else 0),
    ]
    return [{"name": name, "value": value} for name, value in values]


@require_http_methods(["POST"])
def segments_info(request):
    """Возвращает состояние и конфигурацию сегментов Greenplum."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_greenplum_connection(request, payload)
    if error_response:
        return error_response
    rows, error_response = _query_or_error("Не удалось получить информацию о сегментах", lambda: _fetch_db_rows(db_connection, infrastructure_sql.CONFIG_SQL))
    if error_response:
        return error_response
    segments = [{"segment": row[0], "role": row[1], "preferred_role": row[2], "mode": row[3], "status": row[4], "port": row[5], "hostname": row[6], "address": row[7]} for row in rows]
    mirrored = {item["segment"] for item in segments if item["role"] == "m" and item["segment"] >= 0}
    for item in segments:
        # У координатора и у сегмента без зеркала режим ничего не означает: Greenplum всегда пишет там «n».
        item["is_synced"] = item["mode"] == "s" if item["segment"] in mirrored else None
    health_level, health = _segments_health(segments)
    return JsonResponse({"ok": True, "segments": segments, "health": health, "health_level": health_level, "metrics": _segments_metrics(segments)})
