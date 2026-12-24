"""Запросы раздела «Инфраструктура»: обзор БД, расширения, конфигурация, сегменты Greenplum."""

from db_statistics.queries.common import client_connections_sql, relation_totals_ctes, setting_sql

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
    return f"""{relation_totals_ctes(server)}
        SELECT
            version() AS database_version,
            {setting_sql("statement_mem")} AS statement_mem,
            {setting_sql("max_statement_mem")} AS max_statement_mem,
            {setting_sql("gp_vmem_protect_limit")} AS gp_vmem_protect_limit,
            (SELECT pg_database_size(%s))::bigint AS total_size_bytes,
            relation_totals.index_bytes,
            relation_totals.temp_bytes,
            relation_totals.materialized_bytes,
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
            {setting_sql("statement_timeout")} AS statement_timeout,
            {setting_sql("lock_timeout")} AS lock_timeout,
            {setting_sql("idle_in_transaction_session_timeout")} AS idle_in_transaction_session_timeout,
            {setting_sql("default_transaction_isolation")} AS default_transaction_isolation,
            {setting_sql("DateStyle")} AS date_style,
            (SELECT COALESCE(xact_commit, 0)::bigint FROM pg_catalog.pg_stat_database WHERE datname = %s) AS xact_commit,
            (SELECT COALESCE(xact_rollback, 0)::bigint FROM pg_catalog.pg_stat_database WHERE datname = %s) AS xact_rollback,
            (
                SELECT ROUND(
                    COALESCE(xact_rollback, 0)::numeric /
                    NULLIF(COALESCE(xact_commit, 0) + COALESCE(xact_rollback, 0), 0) * 100,
                    2
                )
                FROM pg_catalog.pg_stat_database
                WHERE datname = %s
            ) AS rollback_percent,
            (
                SELECT ROUND(
                    COALESCE(blks_hit, 0)::numeric /
                    NULLIF(COALESCE(blks_hit, 0) + COALESCE(blks_read, 0), 0) * 100,
                    2
                )
                FROM pg_catalog.pg_stat_database
                WHERE datname = %s
            ) AS cache_hit_percent,
            (SELECT age(datfrozenxid)::bigint FROM pg_catalog.pg_database WHERE datname = %s) AS xid_age
        FROM relation_totals;
    """
