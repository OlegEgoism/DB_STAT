"""Запросы вкладки «Тяжёлые запросы» (расширение pg_stat_statements)."""

from psycopg2 import sql

EXTENSION_SCHEMA_SQL = "SELECT namespace.nspname FROM pg_catalog.pg_extension AS extension JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = extension.extnamespace WHERE extension.extname = 'pg_stat_statements'"


def statements_sql(schema_name, *, direction, sort_column, search):
    """Страница списка запросов текущей базы.

    Колонки времени переименованы в версии 13 (total_time → total_exec_time), поэтому они читаются через to_json.
    Расширение может стоять в любой схеме.
    """
    search_sql = "AND statement.query ILIKE %s ESCAPE '!'" if search else ""
    text = f"""
        WITH statements AS (
            SELECT
                statement.calls::bigint AS calls,
                COALESCE((to_json(statement)->>'total_exec_time')::float, (to_json(statement)->>'total_time')::float) AS total_ms,
                statement.rows::bigint AS row_count,
                statement.shared_blks_hit::bigint AS blocks_hit,
                statement.shared_blks_read::bigint AS blocks_read,
                statement.temp_blks_written::bigint * current_setting('block_size')::int AS temp_bytes,
                COALESCE(role.rolname, '—') AS username,
                statement.query
            FROM {{schema}}.pg_stat_statements AS statement
            LEFT JOIN pg_catalog.pg_roles AS role
                ON role.oid = statement.userid
            WHERE statement.dbid = (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())
              {search_sql}
        )
        SELECT
            calls, total_ms, total_ms / GREATEST(calls, 1) AS mean_ms, row_count,
            ROUND(100.0 * blocks_hit / NULLIF(blocks_hit + blocks_read, 0), 1)::float AS hit_percent,
            temp_bytes, username, query,
            COUNT(*) OVER () AS total_count,
            100 * total_ms / NULLIF(SUM(total_ms) OVER (), 0) AS time_percent
        FROM statements
        ORDER BY {sort_column} {direction} NULLS LAST, query
        LIMIT %s OFFSET %s;
    """
    return sql.SQL(text).format(schema=sql.Identifier(schema_name))
