from functools import partial

from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from psycopg2 import sql

from db_statistics.queries import data_sql
from db_statistics.queries.data_sql import FUNCTION_SEARCH_COLUMNS, SCHEMA_SEARCH_COLUMNS, TABLE_SEARCH_COLUMNS, TEMP_TABLE_SEARCH_COLUMNS, TOAST_TABLE_SEARCH_COLUMNS, VIEW_SEARCH_COLUMNS
from db_statistics.views.audit import _connection_audit_fields, _format_audit_details, _write_audit
from db_statistics.views.auth import _current_db_user, _destructive_action_permission_error, _get_connection_for_request, _greenplum_only_error, _require_greenplum_connection, _require_payload_connection
from db_statistics.views.formatting import _format_bytes
from db_statistics.views.helpers import _read_json_body
from db_statistics.views.pagination import _list_query_params, _multi_column_search_filter, _search_and_favorites_filter
from db_statistics.views.pool import TargetServer, _fetch_db_rows, _open_database_connection, _query_or_error


def _optional_int(value):
    """Целое число или None, если значение неизвестно (например, у таблицы без статистики)."""
    return None if value is None else int(value)


def _split_page_and_chart(rows, offset, page_size):
    """Делит ответ _page_and_chart_sql на страницу списка и объекты диаграммы: (страница, диаграмма, всего строк, общий размер)."""
    page_rows = [row[4:] for row in rows if offset < row[0] <= offset + page_size]
    chart_rows = [row[4:] for row in sorted(rows, key=lambda row: row[1]) if row[1] <= data_sql.CHART_ITEMS]
    total_count, total_size_bytes = (int(rows[0][2]), int(rows[0][3])) if rows else (0, 0)
    return page_rows, chart_rows, total_count, total_size_bytes


@require_http_methods(["POST"])
def database_schema_sizes(request):
    """Возвращает размеры и статистику схем базы данных."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    page, page_size, offset, search, sort_column, direction = _list_query_params(payload, {"schema_name": "schema_name", "schema_owner": "schema_owner", "table_count": "table_count", "size_bytes": "size_bytes"}, "size_bytes")

    where_sql, params = _search_and_favorites_filter(request, payload, db_connection, search, SCHEMA_SEARCH_COLUMNS, "schema", ("namespace.nspname",))

    schema_sizes_query = partial(data_sql.schema_sizes_sql, direction=direction, sort_column=sort_column, where_sql=where_sql)

    rows, error_response = _query_or_error("Не удалось получить размеры схем", lambda: _fetch_db_rows(db_connection, schema_sizes_query, [*params, offset, offset + page_size]))
    if error_response:
        return error_response
    page_rows, chart_rows, total_count, total_size_bytes = _split_page_and_chart(rows, offset, page_size)

    schemas = [{"schema_name": row[0], "schema_owner": row[1], "table_count": int(row[2]), "size_bytes": int(row[3]), "table_size": row[4]} for row in page_rows]
    chart = [{"name": row[0], "size_bytes": int(row[3])} for row in chart_rows]
    return JsonResponse({"ok": True, "schemas": schemas, "chart": chart, "total_size_bytes": total_size_bytes, "page": page, "page_size": page_size, "total_count": total_count})


@require_http_methods(["POST"])
def database_table_sizes(request):
    """Возвращает размеры и статистику таблиц базы данных."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    page, page_size, offset, search, sort_column, direction = _list_query_params(
        payload, {"schema_name": "schema_name", "table_name": "table_name", "table_owner": "table_owner", "size_bytes": "size_bytes", "index_size_bytes": "index_size_bytes", "index_count": "index_count", "row_count": "row_count"}, "size_bytes"
    )

    where_sql, params = _search_and_favorites_filter(request, payload, db_connection, search, TABLE_SEARCH_COLUMNS, "table", ("namespace.nspname", "table_class.relname"))
    partitions_schema, partitions_table = str(payload.get("partitions_schema") or ""), str(payload.get("partitions_table") or "")
    if partitions_table:
        where_sql, params = f"{data_sql.PARTITIONS_OF_TABLE_SQL} {where_sql}", [partitions_schema, partitions_table, *params]
    # Среди избранного могут быть отдельные партиции, поэтому там каждая строка — сам объект, а не вся его таблица.
    merge_partitions = not partitions_table and not payload.get("favorites_only")

    table_sizes_query = partial(data_sql.table_sizes_sql, direction=direction, sort_column=sort_column, where_sql=where_sql, merge_partitions=merge_partitions)

    rows, error_response = _query_or_error("Не удалось получить размеры таблиц", lambda: _fetch_db_rows(db_connection, table_sizes_query, [*params, offset, offset + page_size]))
    if error_response:
        return error_response
    page_rows, chart_rows, total_count, total_size_bytes = _split_page_and_chart(rows, offset, page_size)

    tables = [
        {
            "schema_name": row[0],
            "table_name": row[1],
            "table_owner": row[2],
            "size_bytes": int(row[3]),
            "table_size": row[4],
            "index_size_bytes": int(row[5]),
            "index_size": row[6],
            "index_count": int(row[7]),
            "row_count": _optional_int(row[8]),
            "is_row_count_partial": row[9],
            "partition_count": int(row[10]),
            "is_locked": row[11],
        }
        for row in page_rows
    ]
    chart = [{"name": f"{row[0]}.{row[1]}", "size_bytes": int(row[3])} for row in chart_rows]
    return JsonResponse({"ok": True, "tables": tables, "chart": chart, "total_size_bytes": total_size_bytes, "page": page, "page_size": page_size, "total_count": total_count})


@require_http_methods(["POST"])
def database_views_list(request):
    """Возвращает список обычных и материализованных представлений."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    page, page_size, offset, search, sort_column, direction = _list_query_params(
        payload, {"schema_name": "schema_name", "view_name": "view_name", "view_owner": "view_owner", "view_type": "view_type", "size_bytes": "size_bytes", "index_size_bytes": "index_size_bytes", "row_count": "row_count"}, "schema_name"
    )
    view_type = payload.get("view_type") or ""

    where_sql = ""
    params = []
    type_sql = ""
    if view_type == "ordinary":
        type_sql = "AND view_class.relkind = 'v'"
    elif view_type == "materialized":
        type_sql = "AND view_class.relkind = 'm'"
    where_sql, params = _search_and_favorites_filter(request, payload, db_connection, search, VIEW_SEARCH_COLUMNS, "view", ("namespace.nspname", "view_class.relname"))

    views_query = partial(data_sql.views_sql, direction=direction, sort_column=sort_column, type_sql=type_sql, where_sql=where_sql)

    rows, error_response = _query_or_error("Не удалось получить представления", lambda: _fetch_db_rows(db_connection, views_query, [*params, page_size, offset]))
    if error_response:
        return error_response

    items = [{"schema_name": row[0], "view_name": row[1], "view_owner": row[2], "view_type": row[3], "size_bytes": int(row[4]), "view_size": row[5], "index_size_bytes": int(row[6]), "index_size": row[7], "row_count": _optional_int(row[8]), "is_locked": row[13]} for row in rows]
    total_count = int(rows[0][9]) if rows else 0
    materialized_count = int(rows[0][10]) if rows else 0
    ordinary_count = int(rows[0][11]) if rows else 0
    materialized_size_bytes = int(rows[0][12]) if rows else 0
    summary = {"materialized_count": materialized_count, "ordinary_count": ordinary_count, "materialized_size_bytes": materialized_size_bytes, "materialized_size": _format_bytes(materialized_size_bytes)}
    return JsonResponse({"ok": True, "views": items, "summary": summary, "page": page, "page_size": page_size, "total_count": total_count})


@require_http_methods(["POST"])
def database_functions_list(request):
    """Возвращает список функций базы данных и их сигнатуры."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response

    page, page_size, offset, search, sort_column, direction = _list_query_params(payload, {"schema_name": "schema_name", "function_name": "function_name", "return_type": "return_type", "arguments": "arguments"}, "schema_name")

    where_sql, params = _search_and_favorites_filter(request, payload, db_connection, search, FUNCTION_SEARCH_COLUMNS, "function", ("namespace.nspname", "procedure.proname", "pg_catalog.pg_get_function_arguments(procedure.oid)"))

    functions_query = data_sql.functions_sql(direction=direction, sort_column=sort_column, where_sql=where_sql)

    rows, error_response = _query_or_error("Не удалось получить функции", lambda: _fetch_db_rows(db_connection, functions_query, [*params, page_size, offset]))
    if error_response:
        return error_response

    functions = [{"schema_name": row[0], "function_name": row[1], "return_type": row[2], "arguments": row[3]} for row in rows]
    total_count = int(rows[0][4]) if rows else 0
    return JsonResponse({"ok": True, "functions": functions, "page": page, "page_size": page_size, "total_count": total_count})


@require_http_methods(["POST"])
def distribution_tables(request):
    """Возвращает таблицы, доступные для анализа распределения."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_greenplum_connection(request, payload)
    if error_response:
        return error_response
    rows, error_response = _query_or_error("Не удалось получить список таблиц", lambda: _fetch_db_rows(db_connection, data_sql.distribution_tables_sql))
    if error_response:
        return error_response

    tables = [{"schema_name": row[0], "table_name": row[1], "object_type": row[2]} for row in rows]
    return JsonResponse({"ok": True, "tables": tables})


# При меньшем среднем числе строк на сегмент разброс случаен и о перекосе не говорит.
MIN_ROWS_PER_SEGMENT_FOR_SKEW = 100


def _distribution_metrics(counts, *, is_replicated=False):
    """Показатели перекоса. skew_ratio равен None, если часть сегментов пуста: отношение к нулю не определено."""
    total_rows = sum(counts)
    min_rows, max_rows = min(counts, default=0), max(counts, default=0)
    if min_rows:
        skew_ratio = round(max_rows / min_rows, 2)
    else:
        skew_ratio = None if max_rows else 0
    if not total_rows:
        status = "нет строк"
    elif is_replicated:
        # На каждом сегменте полная копия: перекоса не бывает, а копии не складываются.
        status, total_rows = "норм.", max_rows
    elif total_rows < MIN_ROWS_PER_SEGMENT_FOR_SKEW * len(counts):
        status = "мало строк"
    elif skew_ratio is None or skew_ratio >= 1.5:
        status = "высокий"
    else:
        status = "средний" if skew_ratio >= 1.2 else "норм."
    return {"total_rows": total_rows, "used_segments": sum(1 for count in counts if count), "total_segments": len(counts), "min_rows": min_rows, "max_rows": max_rows, "avg_rows": round(sum(counts) / len(counts), 2) if counts else 0, "skew_ratio": skew_ratio, "status": status}


@require_http_methods(["POST"])
def distribution_info(request):
    """Возвращает распределение строк таблицы по сегментам."""
    payload = _read_json_body(request)
    connection_id = payload.get("id")
    schema_name = str(payload.get("schema_name") or "")
    table_name = str(payload.get("table_name") or "")
    if not connection_id:
        return JsonResponse({"ok": False, "message": "Подключение не выбрано"}, status=400)
    if not schema_name or not table_name:
        return JsonResponse({"ok": False, "message": "Таблица не выбрана"}, status=400)

    db_connection = _get_connection_for_request(request, connection_id)
    if not db_connection.is_greenplum_compatible:
        return _greenplum_only_error()

    def _fetch_distribution_rows():
        with _open_database_connection(db_connection) as connection:
            with connection.cursor() as cursor:
                cursor.execute(data_sql.distribution_table_sql(TargetServer(connection)), [schema_name, table_name])
                table_row = cursor.fetchone()
                if not table_row:
                    return None
                is_replicated = table_row[0] == "r"
                cursor.execute(data_sql.PRIMARY_SEGMENTS_SQL)
                segment_ids = [int(row[0]) for row in cursor.fetchall()]
                if is_replicated:
                    cursor.execute(data_sql.table_row_count_sql(schema_name, table_name))
                    copy_rows = int(cursor.fetchone()[0])
                    return True, {segment_id: copy_rows for segment_id in segment_ids}
                cursor.execute(data_sql.segment_distribution_sql(schema_name, table_name))
                # Сегменты без единой строки запрос не возвращает, поэтому список сегментов берётся из конфигурации.
                return False, {**dict.fromkeys(segment_ids, 0), **{int(row[0]): int(row[1]) for row in cursor.fetchall()}}

    result, error_response = _query_or_error("Не удалось получить распределение", _fetch_distribution_rows)
    if error_response:
        return error_response
    if result is None:
        return JsonResponse({"ok": False, "message": "Выбранная таблица не найдена"}, status=404)

    is_replicated, counts = result
    segments = [{"segment_id": segment_id, "row_count": counts[segment_id]} for segment_id in sorted(counts)]
    return JsonResponse({"ok": True, "schema_name": schema_name, "table_name": table_name, "is_replicated": is_replicated, "segments": segments, "metrics": _distribution_metrics([item["row_count"] for item in segments], is_replicated=is_replicated)})


@require_http_methods(["POST"])
def database_temp_table_sizes(request):
    """Возвращает размеры активных временных таблиц."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    page, page_size, offset, search, sort_column, direction = _list_query_params(payload, {"schema_name": "schema_name", "table_name": "table_name", "table_owner": "table_owner", "size_bytes": "size_bytes", "session_label": "session_label"}, "size_bytes")

    where_sql = ""
    params = []
    if search:
        where_sql, params = _multi_column_search_filter(search, TEMP_TABLE_SEARCH_COLUMNS)

    temp_table_sizes_query = partial(data_sql.temp_table_sizes_sql, direction=direction, sort_column=sort_column, where_sql=where_sql)

    rows, error_response = _query_or_error("Не удалось получить временные таблицы", lambda: _fetch_db_rows(db_connection, temp_table_sizes_query, [*params, offset, offset + page_size]))
    if error_response:
        return error_response
    page_rows, chart_rows, total_count, total_size_bytes = _split_page_and_chart(rows, offset, page_size)

    temp_tables = [{"schema_name": row[0], "table_name": row[1], "table_owner": row[2], "size_bytes": int(row[3]), "table_size": row[4], "session_label": row[5]} for row in page_rows]
    chart = [{"name": f"{row[0]}.{row[1]}", "size_bytes": int(row[3])} for row in chart_rows]
    return JsonResponse({"ok": True, "temp_tables": temp_tables, "chart": chart, "total_size_bytes": total_size_bytes, "page": page, "page_size": page_size, "total_count": total_count})


@require_http_methods(["POST"])
def database_toast_table_sizes(request):
    """Возвращает TOAST-таблицы с данными: размер, доля от таблицы-владельца и мёртвые версии строк."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    page, page_size, offset, search, sort_column, direction = _list_query_params(
        payload, {"schema_name": "schema_name", "table_name": "table_name", "toast_table_name": "toast_table_name", "toast_total_bytes": "toast_total_bytes", "heap_bytes": "heap_bytes", "toast_share": "toast_share", "dead_chunks": "dead_chunks"}, "toast_total_bytes"
    )

    # Избранное общее с вкладкой «Таблицы»: ключ — таблица-владелец (схема + имя), а не TOAST-таблица.
    where_sql, params = _search_and_favorites_filter(request, payload, db_connection, search, TOAST_TABLE_SEARCH_COLUMNS, "table", ("parent_namespace.nspname", "parent.relname"))

    toast_tables_query = partial(data_sql.toast_tables_sql, direction=direction, sort_column=sort_column, where_sql=where_sql)

    rows, error_response = _query_or_error("Не удалось получить TOAST-таблицы", lambda: _fetch_db_rows(db_connection, toast_tables_query, [*params, page_size, offset]))
    if error_response:
        return error_response

    toast_tables = [
        {
            "schema_name": row[0],
            "table_name": row[1],
            "toast_table_name": row[2],
            "toast_bytes": int(row[3]),
            "toast_index_bytes": int(row[4]),
            "toast_total_bytes": int(row[5]),
            "toast_total_size": row[6],
            "heap_size": row[7],
            "heap_bytes": int(row[8]),
            "toast_share": float(row[9]),
            "live_chunks": int(row[10]),
            "dead_chunks": int(row[11]),
        }
        for row in rows
    ]
    total_count = int(rows[0][12]) if rows else 0
    all_toast_size = rows[0][14] if rows else "0 bytes"
    return JsonResponse({"ok": True, "toast_tables": toast_tables, "page": page, "page_size": page_size, "total_count": total_count, "all_toast_size": all_toast_size})


@require_http_methods(["POST"])
def delete_temp_table(request):
    """Удаляет выбранную временную таблицу в целевой базе данных."""
    permission_error = _destructive_action_permission_error(request)
    if permission_error:
        return permission_error

    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response

    schema_name = str(payload.get("schema_name") or "").strip()
    table_name = str(payload.get("table_name") or "").strip()
    if not schema_name or not table_name:
        return JsonResponse({"ok": False, "message": "Укажите схему и имя временной таблицы"}, status=400)

    def drop_table():
        with _open_database_connection(db_connection) as connection:
            with connection.cursor() as cursor:
                cursor.execute(data_sql.TEMP_TABLE_EXISTS_SQL, [schema_name, table_name])
                if cursor.fetchone() is None:
                    return False
                cursor.execute(sql.SQL("DROP TABLE {}.{}").format(sql.Identifier(schema_name), sql.Identifier(table_name)))
            connection.commit()
        return True

    deleted, error_response = _query_or_error("Не удалось удалить временную таблицу", drop_table)
    if error_response:
        return error_response
    if not deleted:
        return JsonResponse({"ok": False, "message": "Временная таблица не найдена"}, status=404)

    _write_audit(
        "temp_table_delete", _format_audit_details([("Действие", "Удаление временной таблицы"), *_connection_audit_fields(db_connection, server_label=True), ("Схема", schema_name), ("Таблица", table_name), ("Результат", "успешно удалена")]), db_user=_current_db_user(request)
    )
    return JsonResponse({"ok": True, "message": f"Временная таблица {schema_name}.{table_name} удалена", "schema_name": schema_name, "table_name": table_name})
