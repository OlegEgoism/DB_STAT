"""Запросы раздела «Инфраструктура»: обзор БД, расширения, конфигурация, сегменты Greenplum."""

from db_statistics.queries.common import client_connections_sql, database_stats_source, setting_sql
from db_statistics.queries.health_sql import xid_age_sql

EXTENSIONS_SQL = """
        SELECT
            extension.extname,
            extension.extversion,
            namespace.nspname,
            COALESCE(description.description, '—') AS description
        FROM pg_catalog.pg_extension AS extension
        JOIN pg_catalog.pg_namespace AS namespace
            ON namespace.oid = extension.extnamespace
        LEFT JOIN pg_catalog.pg_description AS description
            ON description.objoid = extension.oid
           AND description.classoid = 'pg_catalog.pg_extension'::regclass
        ORDER BY extension.extname;
"""


CONFIG_SQL = """
        SELECT
            content AS segment,
            role,
            preferred_role,
            mode,
            status,
            port,
            hostname,
            address
        FROM pg_catalog.gp_segment_configuration
        ORDER BY dbid ASC;
"""


def overview_sql(server):
    """Текст запроса: значения передаются параметрами, не подставляются в текст."""
    return f"""
        SELECT
            (SELECT COUNT(*) FROM pg_catalog.pg_roles WHERE rolcanlogin)::bigint AS user_count,
            (SELECT COUNT(*) FROM pg_catalog.pg_roles WHERE NOT rolcanlogin)::bigint AS group_count,
            {client_connections_sql(server)}::bigint AS current_connections,
            (SELECT setting::int FROM pg_catalog.pg_settings WHERE name = 'max_connections') AS max_connections,
            (SELECT ROUND({client_connections_sql(server)} * 100.0 / setting::int, 2) FROM pg_catalog.pg_settings WHERE name = 'max_connections') AS connection_usage_percent,
            pg_postmaster_start_time() AS server_started_at,
            date_trunc('second', now() - pg_postmaster_start_time()) AS server_uptime,
            {setting_sql("server_version")} AS server_version,
            {setting_sql("server_encoding")} AS server_encoding,
            {setting_sql("TimeZone")} AS timezone,
            {setting_sql("superuser_reserved_connections")} AS superuser_reserved_connections,
            {setting_sql("idle_in_transaction_session_timeout")} AS idle_in_transaction_session_timeout,
            {setting_sql("default_transaction_isolation")} AS default_transaction_isolation,
            {setting_sql("DateStyle")} AS date_style,
            database_stats.xact_commit::bigint,
            database_stats.xact_rollback::bigint,
            ROUND(database_stats.xact_rollback * 100.0 / NULLIF(database_stats.xact_commit + database_stats.xact_rollback, 0), 2) AS rollback_percent,
            ROUND(database_stats.blks_hit * 100.0 / NULLIF(database_stats.blks_hit + database_stats.blks_read, 0), 2) AS cache_hit_percent,
            (SELECT oldest.xid_age FROM ({xid_age_sql(server)}) AS oldest) AS xid_age
        FROM (SELECT 1) AS single_row
        LEFT JOIN {database_stats_source(server)} AS database_stats
            ON database_stats.datname = current_database();
    """
