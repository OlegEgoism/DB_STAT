"""Запросы раздела «Администрирование»: память, обслуживание и роли БД."""

from db_statistics.queries.common import relation_totals_ctes, setting_sql, table_stats_source


def memory_sql(server):
    """Текст запроса: значения передаются параметрами, не подставляются в текст."""
    return f"""{relation_totals_ctes(server)}
        SELECT
            {setting_sql("gp_vmem_protect_limit")} AS gp_vmem_protect_limit,
            {setting_sql("shared_buffers")} AS shared_buffers,
            {setting_sql("work_mem")} AS work_mem,
            {setting_sql("maintenance_work_mem")} AS maintenance_work_mem,
            {setting_sql("statement_mem")} AS statement_mem,
            {setting_sql("max_statement_mem")} AS max_statement_mem,
            (SELECT pg_database_size(current_database()))::bigint AS total_size_bytes,
            relation_totals.index_bytes,
            relation_totals.temp_bytes,
            relation_totals.materialized_bytes
        FROM relation_totals;
    """


def maintenance_sql(server, *, direction, sort_column, where_sql):
    """Текст запроса: значения передаются параметрами, не подставляются в текст."""
    return f"""
        WITH maintenance AS (
            SELECT
                schemaname,
                relname,
                COALESCE(n_live_tup, 0)::bigint AS live_rows,
                COALESCE(n_dead_tup, 0)::bigint AS dead_rows,
                CASE
                    WHEN COALESCE(n_live_tup, 0) + COALESCE(n_dead_tup, 0) = 0 THEN 0
                    ELSE ROUND(COALESCE(n_dead_tup, 0) * 100.0 / (COALESCE(n_live_tup, 0) + COALESCE(n_dead_tup, 0)), 2)
                END AS dead_percent,
                CASE
                    WHEN last_vacuum IS NULL THEN last_autovacuum
                    WHEN last_autovacuum IS NULL THEN last_vacuum
                    ELSE GREATEST(last_vacuum, last_autovacuum)
                END AS last_vacuum_at,
                CASE
                    WHEN last_analyze IS NULL THEN last_autoanalyze
                    WHEN last_autoanalyze IS NULL THEN last_analyze
                    ELSE GREATEST(last_analyze, last_autoanalyze)
                END AS last_analyze_at
            FROM {table_stats_source(server)} AS table_stats
        )
        SELECT
            schemaname,
            relname,
            live_rows,
            dead_rows,
            dead_percent,
            last_vacuum_at,
            last_analyze_at,
            COUNT(*) OVER() AS total_count
        FROM maintenance
        {where_sql}
        -- «Никогда» — самая старая дата, поэтому она последняя при сортировке «сначала новые».
        ORDER BY {sort_column} {direction} NULLS {"FIRST" if direction == "ASC" else "LAST"}, schemaname ASC, relname ASC
        LIMIT %s OFFSET %s;
    """


def roles_sql(*, direction, sort_column, where_sql):
    """Текст запроса: значения передаются параметрами, не подставляются в текст."""
    return f"""
        WITH roles AS (
            SELECT
                role_info.rolname AS name,
                role_info.rolsuper AS superuser,
                role_info.rolcreatedb AS createdb,
                role_info.rolcreaterole AS createrole,
                role_info.rolinherit AS inherit,
                role_info.rolreplication AS replication,
                role_info.rolconnlimit AS connection_limit,
                role_info.rolvaliduntil AS valid_until,
                COUNT(membership.member)::bigint AS member_count
            FROM pg_catalog.pg_roles AS role_info
            LEFT JOIN pg_catalog.pg_auth_members AS membership
                ON membership.roleid = role_info.oid
            WHERE role_info.rolcanlogin = %s
              {where_sql}
            GROUP BY
                role_info.rolname,
                role_info.rolsuper,
                role_info.rolcreatedb,
                role_info.rolcreaterole,
                role_info.rolinherit,
                role_info.rolreplication,
                role_info.rolconnlimit,
                role_info.rolvaliduntil
        )
        SELECT
            name,
            superuser,
            createdb,
            createrole,
            inherit,
            replication,
            connection_limit,
            valid_until::text AS valid_until_text,
            member_count,
            COUNT(*) OVER() AS total_count,
            SUM(CASE WHEN superuser THEN 1 ELSE 0 END) OVER() AS superuser_count,
            SUM(CASE WHEN createdb THEN 1 ELSE 0 END) OVER() AS createdb_count,
            SUM(CASE WHEN replication THEN 1 ELSE 0 END) OVER() AS replication_count,
            SUM(CASE WHEN superuser OR createdb OR createrole OR replication THEN 1 ELSE 0 END) OVER() AS privileged_count
        FROM roles
        ORDER BY {sort_column} {direction}, name ASC
        LIMIT %s OFFSET %s;
    """
