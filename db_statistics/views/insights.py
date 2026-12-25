"""Вкладки для поиска причин медленной работы: «Тяжёлые запросы», «Индексы» и «Ресурсы» Greenplum."""

from functools import partial

import psycopg2
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from db_statistics.queries import indexes_sql, resources_sql, statements_sql
from db_statistics.views.auth import _require_greenplum_connection, _require_payload_connection
from db_statistics.views.formatting import _format_bytes, _format_local_datetime
from db_statistics.views.helpers import _read_json_body
from db_statistics.views.pagination import _like_search_pattern, _list_query_params, _multi_column_search_filter
from db_statistics.views.pool import SectionReader, ServerNotRespondingError, _fetch_db_resultsets, _query_or_error

NOT_INSTALLED = "Расширение pg_stat_statements не установлено. Добавьте его в shared_preload_libraries, перезапустите сервер и выполните в этой базе CREATE EXTENSION pg_stat_statements"
NOT_LOADED = "Расширение pg_stat_statements установлено, но не загружено. Добавьте его в shared_preload_libraries и перезапустите сервер"
OBJECT_NOT_IN_PREREQUISITE_STATE = "55000"


@require_http_methods(["POST"])
def statements_list(request):
    """Возвращает запросы текущей базы с накопленной статистикой."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    columns = {name: name for name in ("calls", "total_ms", "mean_ms", "row_count", "hit_percent", "temp_bytes", "username")}
    page, page_size, offset, search, sort_column, direction = _list_query_params(payload, columns, "total_ms")
    empty = {"ok": True, "statements": [], "page": 1, "page_size": page_size, "total_count": 0}

    def fetch():
        with SectionReader(db_connection) as reader:
            schema = reader.fetch(statements_sql.EXTENSION_SCHEMA_SQL)
            if not schema:
                return NOT_INSTALLED
            params = [_like_search_pattern(search)] if search else []
            try:
                return reader.fetch(statements_sql.statements_sql(schema[0][0], direction=direction, sort_column=sort_column, search=bool(search)), [*params, page_size, offset])
            except psycopg2.Error as exc:
                if exc.pgcode == OBJECT_NOT_IN_PREREQUISITE_STATE:
                    return NOT_LOADED
                raise

    rows, error_response = _query_or_error("Не удалось получить тяжёлые запросы", fetch)
    if error_response:
        return error_response
    if isinstance(rows, str):
        return JsonResponse({**empty, "notice": rows})
    statements = [{"calls": row[0], "total_ms": row[1], "mean_ms": row[2], "row_count": row[3], "hit_percent": row[4], "temp_size": _format_bytes(row[5]), "username": row[6], "sql": row[7], "time_percent": row[9]} for row in rows]
    return JsonResponse({**empty, "statements": statements, "page": page, "total_count": int(rows[0][8]) if rows else 0, "notice": ""})


@require_http_methods(["POST"])
def indexes_list(request):
    """Возвращает индексы с признаками «не используется», «повтор» и «неисправен»."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    columns = {name: name for name in ("schema_name", "table_name", "index_name", "size_bytes", "scans")}
    page, page_size, offset, search, sort_column, direction = _list_query_params(payload, columns, "size_bytes")
    kind = payload.get("kind") if payload.get("kind") in tuple(indexes_sql.INDEX_KINDS) else ""
    where_sql, params = _multi_column_search_filter(search, indexes_sql.INDEX_SEARCH_COLUMNS) if search else ("", [])
    query = partial(indexes_sql.indexes_sql, direction=direction, sort_column=sort_column, where_sql=where_sql, kind=kind)

    result, error_response = _query_or_error("Не удалось получить индексы", lambda: _fetch_db_resultsets(db_connection, (query, [*params, page_size, offset]), (indexes_sql.STATISTICS_SINCE_SQL, None)))
    if error_response:
        return error_response
    rows, since = result
    names = ("schema_name", "table_name", "index_name", "method", "size_bytes", "scans", "partition_count", "is_constraint", "is_valid", "is_unused", "duplicate_of", "definition")
    indexes = [{**dict(zip(names, row[:12], strict=True)), "size": _format_bytes(row[4])} for row in rows]
    total_count, total_size = (int(rows[0][12]), _format_bytes(rows[0][13])) if rows else (0, _format_bytes(0))
    return JsonResponse({"ok": True, "indexes": indexes, "page": page, "page_size": page_size, "total_count": total_count, "total_size": total_size, "statistics_since": _format_local_datetime(since[0][0] if since else None)})


@require_http_methods(["POST"])
def resources_overview(request):
    """Возвращает очереди или группы ресурсов, spill-файлы и раздутые таблицы Greenplum."""
    db_connection, error_response = _require_greenplum_connection(request, _read_json_body(request))
    if error_response:
        return error_response
    unavailable = []

    def fetch():
        with SectionReader(db_connection) as reader:

            def section(name, query):
                try:
                    return reader.fetch(query)
                except ServerNotRespondingError:
                    raise
                except psycopg2.Error as exc:
                    if exc.pgcode is None:
                        raise
                    unavailable.append(name)
                    return []

            manager = reader.fetch(resources_sql.MANAGER_SQL)[0][0]
            # none — управление ресурсами выключено, queue — очереди, остальные значения — разные виды групп.
            limits = [] if manager == "none" else section("limits", resources_sql.QUEUES_SQL if manager == "queue" else resources_sql.GROUPS_SQL)
            return manager, limits, section("spill", resources_sql.SPILL_SQL), section("bloat", resources_sql.BLOAT_SQL)

    result, error_response = _query_or_error("Не удалось получить ресурсы кластера", fetch)
    if error_response:
        return error_response
    manager, limits, spill, bloat = result
    return JsonResponse(
        {
            "ok": True,
            "manager": manager,
            "limits": [{"name": row[0], "limit": row[1], "running": row[2], "waiting": row[3], "memory_limit": _format_bytes(row[4]) if row[4] else None, "memory_used": _format_bytes(row[5]) if row[5] is not None else None} for row in limits],
            "spill": [{"pid": row[0], "username": row[1], "database": row[2], "size": _format_bytes(row[3]), "files": row[4], "sql": row[5] or "—"} for row in spill],
            "bloat": [{"schema_name": row[0], "table_name": row[1], "size": _format_bytes(row[2]), "expected_size": _format_bytes(row[3]), "ratio": round(row[2] / row[3], 1) if row[3] else None} for row in bloat],
            "unavailable": unavailable,
        }
    )
