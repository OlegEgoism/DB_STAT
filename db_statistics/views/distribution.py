"""Распределение строк таблицы Greenplum по сегментам: быстрая оценка и точный подсчёт."""

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from db_statistics.queries import data_sql
from db_statistics.views.auth import _require_greenplum_connection
from db_statistics.views.helpers import _read_json_body
from db_statistics.views.pool import TargetServer, _open_database_connection, _query_or_error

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


def _estimate_counts(cursor, server, schema_name, table_name, segment_ids, is_replicated):
    """Быстрая оценка для большой таблицы. Возвращает (большая ли таблица, строки по сегментам или None, если оценить не по чему).

    Строки каждой партиции берутся из ANALYZE и делятся по размеру её данных на сегментах. У партиций без ANALYZE
    плотность строк считается такой же, как в среднем у остальных.
    """
    cursor.execute(data_sql.DISTRIBUTION_LEAVES_SQL, [schema_name, table_name])
    leaves = cursor.fetchall()
    relids = [relid for relid, _rows in leaves]
    if set(relids) & set(server.locked_relations):
        return False, None  # функция размера ждала бы блокировку; подсчёт сразу сообщит о ней
    cursor.execute(data_sql.SEGMENT_ESTIMATES_SQL, [relids, [rows for _relid, rows in leaves], relids])
    measured = {segment_id: (size, rows, unknown) for segment_id, size, rows, unknown in cursor.fetchall()}
    total_bytes, known_rows, unknown_bytes = (sum(row[index] for row in measured.values()) for index in range(3))
    if total_bytes <= settings.DISTRIBUTION_EXACT_COUNT_MAX_BYTES:
        return False, None
    if not known_rows:
        return True, None
    rows_per_byte = known_rows / (total_bytes - unknown_bytes)
    counts = {segment_id: round(rows + unknown * rows_per_byte) for segment_id, (_size, rows, unknown) in measured.items()}
    if is_replicated:
        return True, dict.fromkeys(segment_ids, sum(counts.values()))
    return True, {**dict.fromkeys(segment_ids, 0), **counts}


def count_distribution(connection, schema_name, table_name, *, allow_estimate):
    """Распределение таблицы для ответа API или None, если такой таблицы нет."""
    server = TargetServer(connection)
    with connection.cursor() as cursor:
        cursor.execute(data_sql.distribution_table_sql(server), [schema_name, table_name])
        table_row = cursor.fetchone()
        if not table_row:
            return None
        is_replicated = table_row[0] == "r"
        cursor.execute(data_sql.PRIMARY_SEGMENTS_SQL)
        segment_ids = [int(row[0]) for row in cursor.fetchall()]
        is_large, counts = _estimate_counts(cursor, server, schema_name, table_name, segment_ids, is_replicated) if allow_estimate else (False, None)
        is_estimate = counts is not None
        if is_large and not is_estimate:
            return {"schema_name": schema_name, "table_name": table_name, "is_replicated": is_replicated, "is_estimate": False, "needs_count": True, "segments": [], "metrics": {}}
        if counts is None and is_replicated:
            cursor.execute(data_sql.table_row_count_sql(schema_name, table_name))
            counts = dict.fromkeys(segment_ids, int(cursor.fetchone()[0]))
        elif counts is None:
            cursor.execute(data_sql.segment_distribution_sql(schema_name, table_name))
            # Сегменты без единой строки запрос не возвращает, поэтому список сегментов берётся из конфигурации.
            counts = {**dict.fromkeys(segment_ids, 0), **{int(row[0]): int(row[1]) for row in cursor.fetchall()}}
    segments = [{"segment_id": segment_id, "row_count": counts[segment_id]} for segment_id in sorted(counts)]
    metrics = _distribution_metrics([item["row_count"] for item in segments], is_replicated=is_replicated)
    return {"schema_name": schema_name, "table_name": table_name, "is_replicated": is_replicated, "is_estimate": is_estimate, "segments": segments, "metrics": metrics}


def _requested_table(request):
    """Подключение и таблица из запроса: (подключение, схема, таблица, ответ с ошибкой)."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_greenplum_connection(request, payload)
    if error_response:
        return None, None, None, error_response
    schema_name = str(payload.get("schema_name") or "")
    table_name = str(payload.get("table_name") or "")
    if not schema_name or not table_name:
        return None, None, None, JsonResponse({"ok": False, "message": "Таблица не выбрана"}, status=400)
    return db_connection, schema_name, table_name, None


@require_http_methods(["POST"])
def distribution_info(request):
    """Возвращает распределение строк таблицы по сегментам: для больших таблиц — оценку."""
    db_connection, schema_name, table_name, error_response = _requested_table(request)
    if error_response:
        return error_response

    def fetch():
        with _open_database_connection(db_connection) as connection:
            return count_distribution(connection, schema_name, table_name, allow_estimate=True)

    result, error_response = _query_or_error("Не удалось получить распределение", fetch)
    if error_response:
        return error_response
    if result is None:
        return JsonResponse({"ok": False, "message": "Выбранная таблица не найдена"}, status=404)
    return JsonResponse({"ok": True, **result})
