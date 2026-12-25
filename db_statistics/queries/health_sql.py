"""Запросы вкладки «Состояние»: то, что само сообщает о приближении аварии."""

from db_statistics.queries.common import HIDDEN_SESSIONS_SQL, client_connections_sql, database_stats_source


def _wal_names(server):
    """До PostgreSQL 10 журнал назывался xlog, а позиции — location."""
    if server.version_num >= 100000:
        return {"current": "pg_current_wal_lsn()", "replayed": "pg_last_wal_replay_lsn()", "received": "pg_last_wal_receive_lsn()", "diff": "pg_wal_lsn_diff", "replay_column": "replay_lsn"}
    return {"current": "pg_current_xlog_location()", "replayed": "pg_last_xlog_replay_location()", "received": "pg_last_xlog_receive_location()", "diff": "pg_xlog_location_diff", "replay_column": "replay_location"}


def _position_sql(server):
    """Последняя позиция журнала этого сервера: на реплике текущей позиции записи нет."""
    names = _wal_names(server)
    return f"CASE WHEN pg_is_in_recovery() THEN {names['replayed']} ELSE {names['current']} END"


def connections_sql(server):
    """Занятые подключения и предел."""
    return f"SELECT {client_connections_sql(server)}::bigint, current_setting('max_connections')::bigint - current_setting('superuser_reserved_connections')::bigint"


def xid_age_sql(server):
    """Самая старая база: (где, база, возраст). У каждого сегмента Greenplum свой счётчик транзакций."""
    local = "SELECT 'сервер'::text AS place, datname::text AS datname, age(datfrozenxid)::bigint AS xid_age, 0::float AS keep_on_segment FROM pg_catalog.pg_database"
    if server.is_greenplum:
        local = local.replace("'сервер'", "'координатор'")
        local += " UNION ALL SELECT 'сегмент ' || gp_segment_id, datname::text, age(datfrozenxid)::bigint, random() FROM gp_dist_random('pg_catalog.pg_database')"
    return f"SELECT place, datname, xid_age FROM ({local}) AS ages ORDER BY xid_age DESC LIMIT 1"


def recovery_sql(server):
    """Реплика ли это, секунд с последней применённой транзакции, всё ли полученное применено, есть ли связь с основным сервером.

    Связь — NULL, если узнать её нельзя (до PostgreSQL 9.6) или журнал приходит только из архива.
    """
    names = _wal_names(server)
    receiver = "EXISTS (SELECT 1 FROM pg_catalog.pg_stat_wal_receiver)" if server.version_num >= 90600 else "NULL::boolean"
    return f"""
        SELECT
            pg_is_in_recovery(),
            extract(epoch FROM now() - pg_last_xact_replay_timestamp())::float,
            {names["received"]} = {names["replayed"]},
            CASE WHEN {names["received"]} IS NOT NULL THEN {receiver} END,
            {names["received"]} IS NULL
    """


def replicas_sql(server):
    """Подключённые реплики: имя, адрес, состояние, отставание в байтах."""
    names = _wal_names(server)
    return f"SELECT application_name, client_addr::text, state, {names['diff']}({_position_sql(server)}, {names['replay_column']})::bigint FROM pg_catalog.pg_stat_replication ORDER BY 4 DESC NULLS LAST"


def slots_sql(server):
    """Слоты репликации: имя, используется ли, сколько журнала удерживает."""
    return f"SELECT slot_name::text, active, {_wal_names(server)['diff']}({_position_sql(server)}, restart_lsn)::bigint FROM pg_catalog.pg_replication_slots ORDER BY 3 DESC NULLS LAST"


ARCHIVER_SQL = """
        SELECT current_setting('archive_mode'), failed_count::bigint, last_failed_time, last_archived_time, COALESCE(last_failed_time > COALESCE(last_archived_time, '-infinity'), FALSE)
        FROM pg_catalog.pg_stat_archiver
"""

# Роль без pg_monitor видит чужие сессии без времени и состояния. Такие сессии считаются отдельно: их нельзя принять за норму.
# Автоочистка сама по себе идёт долго и никого не удерживает.
LONG_TRANSACTIONS_SQL = f"""
        SELECT COUNT(*), COALESCE(MAX(extract(epoch FROM now() - xact_start)), 0)::float, ({HIDDEN_SESSIONS_SQL})
        FROM pg_catalog.pg_stat_activity
        WHERE xact_start < now() - INTERVAL '15 minutes' AND datid IS NOT NULL AND query NOT LIKE 'autovacuum:%%'
"""

PREPARED_TRANSACTIONS_SQL = """
        SELECT COUNT(*), COALESCE(MAX(extract(epoch FROM now() - prepared)), 0)::float
        FROM pg_catalog.pg_prepared_xacts
        WHERE prepared < now() - INTERVAL '5 minutes'
"""

WAITING_SESSIONS_SQL = "SELECT COUNT(DISTINCT pid) FROM pg_catalog.pg_locks WHERE NOT granted AND locktype <> 'resource queue'"

DISK_FREE_SQL = "SELECT dfhostname::text, MIN(dfspace)::bigint * 1024 FROM gp_toolkit.gp_disk_free GROUP BY dfhostname ORDER BY 2 LIMIT 1"


def metrics_sql(server):
    """Показатели для истории: подключения, активные запросы, самая долгая транзакция, счётчики базы."""
    return f"""
        SELECT
            {client_connections_sql(server)}::bigint,
            (SELECT COUNT(*) FROM pg_catalog.pg_stat_activity WHERE state = 'active' AND pid <> pg_backend_pid())::bigint,
            (SELECT COALESCE(MAX(extract(epoch FROM now() - xact_start)), 0)::bigint FROM pg_catalog.pg_stat_activity WHERE pid <> pg_backend_pid() AND datid IS NOT NULL AND query NOT LIKE 'autovacuum:%%'),
            (database_stats.xact_commit + database_stats.xact_rollback)::bigint,
            database_stats.blks_hit::bigint,
            database_stats.blks_read::bigint,
            ({HIDDEN_SESSIONS_SQL})
        FROM {database_stats_source(server)} AS database_stats
        WHERE database_stats.datname = current_database()
    """


DATABASE_SIZE_SQL = "SELECT pg_database_size(current_database())::bigint"
