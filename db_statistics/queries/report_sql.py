"""Запросы PDF-отчёта: разделы сводки по подключению (используются в views/reports.py)."""

from db_statistics.queries.common import HIDDEN_SESSIONS_SQL, client_connections_sql, database_stats_source, table_scans_source, table_stats_source
from db_statistics.queries.data_sql import schemas_ctes, tables_ctes, temp_tables_ctes
from db_statistics.queries.performance_sql import NOT_REPLICATION_SQL, blocking_pairs_sql, wait_columns_sql

REPORT_MAX_ROWS = 50
USER_SCHEMAS_FILTER_SQL = "namespace.nspname NOT IN ('pg_catalog', 'information_schema') AND namespace.nspname NOT LIKE 'pg_toast%%'"


def report_general_info_sql(server):
    """Общая информация о сервере и базе."""
    return f"""SELECT version(), current_database(), pg_database_size(current_database()), current_setting('server_encoding'), current_setting('TimeZone'), pg_postmaster_start_time(), now() - pg_postmaster_start_time(), {client_connections_sql(server)}, current_setting('max_connections'), ({HIDDEN_SESSIONS_SQL})"""


def report_schema_sizes_sql(server):
    """Размеры схем, включая пустые."""
    return f"""{schemas_ctes(server)} SELECT namespace.nspname, pg_get_userbyid(namespace.nspowner), COALESCE(schemas.table_count, 0), COALESCE(schemas.size_bytes, 0), pg_size_pretty(COALESCE(schemas.size_bytes, 0)) FROM pg_namespace namespace LEFT JOIN schemas ON schemas.schema_name=namespace.nspname WHERE {USER_SCHEMAS_FILTER_SQL} ORDER BY 4 DESC, 1 LIMIT {REPORT_MAX_ROWS}"""


def report_performance_summary_sql(server):
    """Счётчики базы с момента сброса статистики."""
    return f"""SELECT numbackends, xact_commit, xact_rollback, blks_hit, blks_read, ROUND(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2), tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted, temp_files, temp_bytes, deadlocks, blk_read_time, blk_write_time, stats_reset FROM {database_stats_source(server)} AS database_stats WHERE datname=current_database()"""


def report_largest_tables_sql(server):
    """Крупнейшие таблицы: партиционированная таблица — одна строка, как на вкладке."""
    return f"""{tables_ctes(server)} SELECT schema_name, table_name, table_owner, size_bytes, pg_size_pretty(size_bytes), index_size_bytes, pg_size_pretty(index_size_bytes), CASE WHEN is_row_count_partial THEN '≥ ' ELSE '' END || row_count, partition_count FROM tables ORDER BY size_bytes DESC, schema_name, table_name LIMIT {REPORT_MAX_ROWS}"""


def report_temp_tables_sql(server):
    """Временные таблицы."""
    return f"""{temp_tables_ctes(server)} SELECT schema_name, table_name, table_owner, size_bytes, pg_size_pretty(size_bytes) FROM temp_tables ORDER BY size_bytes DESC, schema_name, table_name LIMIT {REPORT_MAX_ROWS}"""


REPORT_ACTIVE_QUERIES_SQL = f"""SELECT pid, usename, state, now()-query_start, query FROM pg_stat_activity AS activity WHERE state='active' AND pid<>pg_backend_pid() AND {NOT_REPLICATION_SQL} ORDER BY query_start LIMIT {REPORT_MAX_ROWS}"""


REPORT_ACTIVE_SESSIONS_SQL = f"""SELECT pid, usename, datname, application_name, COALESCE(client_addr::text,'local'), state, now()-backend_start FROM pg_stat_activity ORDER BY backend_start LIMIT {REPORT_MAX_ROWS}"""


def report_locks_sql(server):
    """Блокировки: тот же расчёт, что и на вкладке."""
    return f"""SELECT blocked_pid, blocked_user, blocker_pid, blocker_user, blocked_duration, blocked_query FROM ({blocking_pairs_sql(server)}) AS pairs ORDER BY blocked_duration DESC NULLS LAST LIMIT {REPORT_MAX_ROWS}"""


REPORT_IDLE_TRANSACTIONS_SQL = f"""SELECT pid, usename, application_name, COALESCE(client_addr::text,'local'), state, now()-xact_start, query FROM pg_stat_activity WHERE xact_start IS NOT NULL AND pid<>pg_backend_pid() ORDER BY xact_start LIMIT {REPORT_MAX_ROWS}"""


def report_wait_events_sql(server):
    """Ожидания сессий с учётом версии сервера."""
    return f"""SELECT COALESCE(wait_event_type, 'CPU / без ожидания'), COALESCE(wait_event, '—'), count(*) FROM (SELECT {wait_columns_sql(server, "activity")} FROM pg_stat_activity AS activity WHERE datname=current_database() AND pid<>pg_backend_pid()) AS waits GROUP BY wait_event_type, wait_event ORDER BY 3 DESC"""


def report_table_access_sql(server):
    """Доступ к таблицам."""
    return f"""SELECT table_stats.schemaname, table_stats.relname, COALESCE(scans.seq_scan, 0), COALESCE(scans.idx_scan, 0), ROUND(100.0 * COALESCE(scans.idx_scan, 0) / NULLIF(COALESCE(scans.seq_scan, 0) + COALESCE(scans.idx_scan, 0), 0), 2), n_live_tup, n_dead_tup, ROUND(100.0 * n_dead_tup / NULLIF(n_live_tup + n_dead_tup, 0), 2), last_autovacuum, last_autoanalyze FROM {table_stats_source(server)} AS table_stats LEFT JOIN (SELECT relid AS scans_relid, seq_scan, idx_scan FROM {table_scans_source(server)} AS source) AS scans ON scans.scans_relid = table_stats.relid ORDER BY n_live_tup DESC NULLS LAST LIMIT {REPORT_MAX_ROWS}"""


REPORT_MEMORY_SQL = """SELECT name, setting, unit FROM pg_settings WHERE name IN ('shared_buffers','work_mem','maintenance_work_mem','effective_cache_size','temp_buffers','statement_mem','max_statement_mem','gp_vmem_protect_limit') ORDER BY name"""


def report_maintenance_sql(server):
    """Статистика обслуживания."""
    return f"""SELECT schemaname, relname, n_live_tup, n_dead_tup, last_vacuum, last_autovacuum, last_analyze, last_autoanalyze FROM {table_stats_source(server)} AS table_stats ORDER BY n_dead_tup DESC NULLS LAST LIMIT {REPORT_MAX_ROWS}"""


REPORT_USERS_SQL = f"""SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolconnlimit FROM pg_roles WHERE rolcanlogin ORDER BY rolname LIMIT {REPORT_MAX_ROWS}"""


REPORT_GROUPS_SQL = f"""SELECT role.rolname, count(member.oid), COALESCE(string_agg(member.rolname, ', ' ORDER BY member.rolname),'—') FROM pg_roles role LEFT JOIN pg_auth_members membership ON membership.roleid=role.oid LEFT JOIN pg_roles member ON member.oid=membership.member WHERE NOT role.rolcanlogin GROUP BY role.rolname ORDER BY role.rolname LIMIT {REPORT_MAX_ROWS}"""


REPORT_EXPENSIVE_QUERIES_SQL = f"""SELECT calls, ROUND(COALESCE((to_json(statement)->>'total_exec_time')::numeric, (to_json(statement)->>'total_time')::numeric), 2), ROUND(COALESCE((to_json(statement)->>'mean_exec_time')::numeric, (to_json(statement)->>'mean_time')::numeric), 2), rows, query FROM pg_stat_statements statement ORDER BY COALESCE((to_json(statement)->>'total_exec_time')::numeric, (to_json(statement)->>'total_time')::numeric) DESC LIMIT {REPORT_MAX_ROWS}"""


REPORT_GP_SEGMENTS_SQL = "SELECT content, dbid, role, preferred_role, mode, status, hostname, port FROM gp_segment_configuration ORDER BY content, role"


REPORT_PG_STAT_STATEMENTS_CHECK_SQL = "SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements'"
