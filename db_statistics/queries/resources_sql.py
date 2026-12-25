"""Запросы вкладки «Ресурсы» Greenplum/Greengage: очереди или группы ресурсов, spill-файлы, раздутые таблицы."""

# Параметра нет в ранних сборках версии 6: там работают только очереди.
MANAGER_SQL = "SELECT COALESCE((SELECT setting FROM pg_catalog.pg_settings WHERE name = 'gp_resource_manager'), 'queue')"

QUEUES_SQL = """
        SELECT rsqname::text, NULLIF(rsqcountlimit, -1)::bigint, rsqcountvalue::bigint, rsqwaiters::bigint, NULLIF(rsqmemorylimit, -1)::bigint, rsqmemoryvalue::bigint
        FROM gp_toolkit.gp_resqueue_status
        ORDER BY rsqwaiters DESC, rsqname;
"""

# В версии 7 колонка rsgname переименована в groupname, поэтому имя читается через to_json.
GROUPS_SQL = """
        SELECT
            COALESCE(to_json(status)->>'groupname', to_json(status)->>'rsgname'),
            NULLIF(to_json(config)->>'concurrency', '-1')::bigint,
            status.num_running::bigint,
            status.num_queueing::bigint,
            NULL::bigint,
            NULL::bigint
        FROM gp_toolkit.gp_resgroup_status AS status
        LEFT JOIN gp_toolkit.gp_resgroup_config AS config
            ON config.groupid = status.groupid
        ORDER BY status.num_queueing DESC, 1;
"""

SPILL_SQL = """
        SELECT pid, usename::text, datname::text, SUM(size)::bigint, SUM(numfiles)::bigint, MAX(query)
        FROM gp_toolkit.gp_workfile_usage_per_query
        GROUP BY pid, usename, datname
        ORDER BY 4 DESC
        LIMIT 50;
"""

BLOAT_SQL = """
        SELECT bdinspname::text, bdirelname::text, bdirelpages::bigint * current_setting('block_size')::int, bdiexppages::bigint * current_setting('block_size')::int
        FROM gp_toolkit.gp_bloat_diag
        ORDER BY bdirelpages - bdiexppages DESC
        LIMIT 50;
"""
