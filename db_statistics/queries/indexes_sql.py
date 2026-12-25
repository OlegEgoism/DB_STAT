"""Запрос вкладки «Индексы»: размер, использование, повторы и неисправные индексы."""

from db_statistics.queries.common import EXCLUDED_SYSTEM_SCHEMAS_SQL

INDEX_SEARCH_COLUMNS = ("schema_name", "table_name", "index_name")
# Какие строки показывает фильтр.
INDEX_KINDS = {"": "TRUE", "unused": "is_unused", "duplicate": "duplicate_of IS NOT NULL", "invalid": "NOT is_valid"}


def _measured_sql(server, locked):
    """Размер и число чтений каждого индекса. Один запрос читает индекс на всех сегментах Greenplum, поэтому берётся максимум."""
    source = "gp_dist_random('pg_catalog.pg_class')" if server.is_greenplum else "pg_catalog.pg_class"
    return f"""
            SELECT relid, SUM(size_bytes)::bigint AS size_bytes, MAX(scans)::bigint AS scans
            FROM (
                SELECT class.oid AS relid, pg_relation_size(class.oid) AS size_bytes, pg_stat_get_numscans(class.oid) AS scans, random() AS keep_on_segment
                FROM {source} AS class
                WHERE class.oid >= 16384
                  AND class.relkind = 'i'
                  -- Индексов TOAST в списке нет, а у заблокированной таблицы они тоже заблокированы.
                  AND class.relnamespace NOT IN (SELECT oid FROM pg_catalog.pg_namespace WHERE nspname LIKE 'pg_toast%%')
                  AND class.oid NOT IN (SELECT indexrelid FROM pg_catalog.pg_index WHERE indrelid IN ({locked}))
            ) AS copies
            GROUP BY relid"""


def _roots_sql(server):
    """Индексы партиций и индекс партиционированной таблицы, к которому они относятся (с PostgreSQL 11)."""
    if server.version_num < 110000:
        return "SELECT NULL::oid AS relid, NULL::oid AS root_relid WHERE FALSE"
    return """
            WITH RECURSIVE tree AS (
                SELECT oid AS relid, oid AS root_relid FROM pg_catalog.pg_class WHERE relkind = 'I' AND NOT relispartition
                UNION ALL
                SELECT inherits.inhrelid, tree.root_relid
                FROM tree
                JOIN pg_catalog.pg_inherits AS inherits
                    ON inherits.inhparent = tree.relid
            )
            SELECT relid, root_relid FROM tree WHERE relid <> root_relid"""


def indexes_sql(server, *, direction, sort_column, where_sql, kind):
    """Страница списка индексов. Индекс партиционированной таблицы — одна строка с суммой по партициям.

    Повтор — индекс с теми же колонками, порядком, условием и методом, что и другой индекс таблицы. Индексы,
    которые держат уникальность или ограничение, лишними не считаются, даже если их никто не читает.
    """
    locked = ", ".join(str(relid) for relid in server.locked_relations) or "0"
    return f"""
        WITH measured AS ({_measured_sql(server, locked)}
        ),
        roots AS ({_roots_sql(server)}
        ),
        totals AS (
            SELECT COALESCE(roots.root_relid, measured.relid) AS relid, SUM(measured.size_bytes)::bigint AS size_bytes, SUM(measured.scans)::bigint AS scans, COUNT(roots.relid) AS partition_count
            FROM measured
            LEFT JOIN roots
                ON roots.relid = measured.relid
            GROUP BY 1
        ),
        indexes AS (
            SELECT
                namespace.nspname AS schema_name,
                table_class.relname AS table_name,
                index_class.relname AS index_name,
                access_method.amname AS method,
                totals.size_bytes,
                totals.scans,
                COALESCE(totals.partition_count, 0) AS partition_count,
                index_info.indisunique OR index_info.indisexclusion OR EXISTS (SELECT 1 FROM pg_catalog.pg_constraint WHERE conindid = index_info.indexrelid AND contype <> 'f') AS is_constraint,
                index_info.indisvalid AND index_info.indisready AS is_valid,
                -- Эти функции тоже ждут блокировку таблицы.
                CASE WHEN index_info.indrelid NOT IN ({locked}) THEN pg_get_indexdef(index_info.indexrelid) END AS definition,
                index_info.indexrelid,
                CASE WHEN index_info.indrelid IN ({locked}) THEN index_info.indexrelid::text ELSE concat_ws('|', index_info.indrelid, index_class.relam, index_info.indkey, index_info.indclass, index_info.indoption, index_info.indcollation, pg_get_expr(index_info.indexprs, index_info.indrelid), '|', pg_get_expr(index_info.indpred, index_info.indrelid)) END AS signature
            FROM pg_catalog.pg_index AS index_info
            JOIN pg_catalog.pg_class AS index_class
                ON index_class.oid = index_info.indexrelid
            JOIN pg_catalog.pg_class AS table_class
                ON table_class.oid = index_info.indrelid
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = table_class.relnamespace
            JOIN pg_catalog.pg_am AS access_method
                ON access_method.oid = index_class.relam
            LEFT JOIN totals
                ON totals.relid = index_info.indexrelid
            WHERE index_info.indexrelid NOT IN (SELECT relid FROM roots)
              AND namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
              AND namespace.nspname NOT LIKE 'pg_toast%%'
              AND namespace.nspname NOT LIKE 'pg_temp_%%'
              AND namespace.nspname NOT IN ('pg_aoseg', 'pg_bitmapindex')
        ),
        compared AS (
            SELECT
                indexes.*,
                row_number() OVER same_index AS copy_number,
                first_value(index_name) OVER same_index AS first_name,
                first_value(is_valid) OVER same_index AS is_first_valid
            FROM indexes
            WINDOW same_index AS (PARTITION BY signature ORDER BY is_valid DESC, is_constraint DESC, indexrelid)
        ),
        marked AS (
            SELECT
                compared.*,
                is_valid AND NOT is_constraint AND scans = 0 AS is_unused,
                CASE WHEN copy_number > 1 AND NOT is_constraint AND is_first_valid THEN first_name END AS duplicate_of
            FROM compared
        )
        SELECT
            schema_name, table_name, index_name, method, size_bytes, scans, partition_count, is_constraint, is_valid, is_unused, duplicate_of, definition,
            COUNT(*) OVER () AS total_count,
            COALESCE(SUM(size_bytes) OVER (), 0)::bigint AS total_size_bytes
        FROM marked
        WHERE {INDEX_KINDS[kind]}
          {where_sql}
        ORDER BY {sort_column} {direction} NULLS LAST, schema_name, table_name, index_name
        LIMIT %s OFFSET %s;
    """


STATISTICS_SINCE_SQL = "SELECT COALESCE(stats_reset, pg_postmaster_start_time()) FROM pg_catalog.pg_stat_database WHERE datname = current_database()"
