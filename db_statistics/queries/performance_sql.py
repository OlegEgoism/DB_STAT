"""Запросы раздела «Производительность»: активные запросы, сессии, блокировки, простаивающие транзакции."""

# Процессы репликации (walsender) числятся «активными» всё время работы реплики, но запросами не являются.
NOT_REPLICATION_SQL = "NOT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_replication AS replication WHERE replication.pid = activity.pid)"

# Простой внутри открытой транзакции; во втором случае она прервана ошибкой и ждёт ROLLBACK.
IDLE_IN_TRANSACTION_STATES = ("idle in transaction", "idle in transaction (aborted)")

MAX_RELATION_NAMES = 3

_TOKEN_COLUMNS = {"query": "{alias}.state, extract(epoch FROM {alias}.query_start)", "session": "NULL::text", "idle_transaction": "{alias}.state LIKE 'idle in transaction%%', extract(epoch FROM {alias}.xact_start)"}


def backend_token_sql(kind, alias):
    """Отпечаток того, что показывает строка: сессия (session), запрос (query) или простаивающая транзакция.

    Кнопка отправляет его вместе с PID. Пока открыто окно подтверждения, сессия может заняться другой работой,
    а сервер — выдать тот же PID новой сессии: тогда отпечаток не совпадёт и посторонняя работа не пострадает.
    """
    # Не md5(): на серверах в режиме FIPS она запрещена. usesysid и datid видны и роли без pg_read_all_stats.
    return f"concat_ws('|', '{kind}', {alias}.usesysid, {alias}.datid, extract(epoch FROM {alias}.backend_start), {_TOKEN_COLUMNS[kind].format(alias=alias)})"


ACTIVE_QUERIES_SQL = f"""
        WITH locked_relations AS (
            -- Запрос к партиционированной таблице блокирует тысячи партиций: показываются первые имена и число остальных.
            SELECT
                pid,
                array_to_string((array_agg(relation_name ORDER BY is_system, relation_name))[1:{MAX_RELATION_NAMES}], ', ')
                    || CASE WHEN COUNT(*) > {MAX_RELATION_NAMES} THEN ' … +' || (COUNT(*) - {MAX_RELATION_NAMES}) ELSE '' END AS relation_name
            FROM (
                SELECT DISTINCT
                    locks.pid,
                    namespace.nspname = 'pg_catalog' AS is_system,
                    namespace.nspname || '.' || relation.relname AS relation_name
                FROM pg_catalog.pg_locks AS locks
                JOIN pg_catalog.pg_class AS relation
                    ON relation.oid = locks.relation
                JOIN pg_catalog.pg_namespace AS namespace
                    ON namespace.oid = relation.relnamespace
                -- Номер объекта из другой базы здесь мог бы совпасть с посторонней таблицей.
                WHERE locks.database IN (0, (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database()))
                  AND relation.relkind NOT IN ('i', 'I')
            ) AS names
            GROUP BY pid
        )
        SELECT
            activity.pid,
            activity.usename,
            COALESCE(locked_relations.relation_name, '—') AS relation_name,
            activity.state,
            GREATEST(now() - activity.query_start, INTERVAL '0 seconds') AS duration,
            activity.query,
            {backend_token_sql("query", "activity")} AS token
        FROM pg_catalog.pg_stat_activity AS activity
        LEFT JOIN locked_relations
            ON locked_relations.pid = activity.pid
        WHERE activity.state = 'active'
          AND activity.pid <> pg_backend_pid()
          AND {NOT_REPLICATION_SQL}
          AND (%s = '' OR activity.usename ILIKE %s ESCAPE '!')
        ORDER BY duration DESC;
"""


def wait_columns_sql(server, alias):
    """Колонки wait_event_type, wait_event и backend_type для версии сервера.

    Ожидания появились в PostgreSQL 9.6, backend_type — в 10. На 9.4/9.5 и в Greenplum/Greengage 6
    есть признак waiting, а в Greenplum ещё и waiting_reason; to_json возвращает NULL, если колонки нет.
    """
    if server.version_num >= 100000:
        return f"{alias}.wait_event_type, {alias}.wait_event, {alias}.backend_type"
    if server.version_num >= 90600:
        return f"{alias}.wait_event_type, {alias}.wait_event, NULL::text AS backend_type"
    return f"CASE WHEN {alias}.waiting THEN COALESCE(NULLIF(to_json({alias})->>'waiting_reason', 'lock'), 'Lock') END AS wait_event_type, NULL::text AS wait_event, NULL::text AS backend_type"


def user_backend_sql(server):
    """Условие для работы, которую можно завершить: не служебный процесс сервера и не репликация."""
    # У служебных процессов не указана база (datid).
    condition = f"activity.datid IS NOT NULL AND {NOT_REPLICATION_SQL}"
    if server.version_num >= 100000:
        # Тип чужого процесса скрыт от роли без pg_read_all_stats, но завершать сессии ей может быть разрешено.
        condition += " AND COALESCE(activity.backend_type, 'client backend') IN ('client backend', 'parallel worker', 'autovacuum worker')"
    return condition


def sessions_sql(server):
    """Текст запроса сессий с учётом версии сервера."""
    return f"""
        SELECT
            pid,
            usename,
            datname,
            application_name,
            client_addr,
            client_port,
            backend_start,
            xact_start,
            query_start,
            state_change,
            state,
            {wait_columns_sql(server, "activity")},
            now() - backend_start AS session_duration,
            CASE WHEN query_start IS NULL THEN NULL ELSE now() - query_start END AS query_duration,
            query,
            {user_backend_sql(server)} AS can_terminate,
            {backend_token_sql("session", "activity")} AS token,
            {"EXISTS (SELECT 1 FROM pg_catalog.pg_locks AS locks WHERE locks.pid = activity.pid AND locks.locktype = 'resource queue' AND NOT locks.granted)" if server.is_greenplum else "FALSE"} AS waits_for_resources
        FROM pg_catalog.pg_stat_activity AS activity
        WHERE (%s = '' OR usename ILIKE %s ESCAPE '!')
          AND (%s = '' OR state = %s)
        ORDER BY
            CASE WHEN state = 'active' THEN 0 ELSE 1 END,
            backend_start DESC;
    """


PREPARED_TRANSACTION_LABEL = "Подготовленная транзакция (PREPARE TRANSACTION)"

# Какие удерживаемые режимы мешают запрошенному (таблица конфликтов из документации PostgreSQL).
_LOCK_CONFLICTS = {
    "AccessShareLock": ("AccessExclusiveLock",),
    "RowShareLock": ("ExclusiveLock", "AccessExclusiveLock"),
    "RowExclusiveLock": ("ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"),
    "ShareUpdateExclusiveLock": ("ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"),
    "ShareLock": ("RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"),
    "ShareRowExclusiveLock": ("RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"),
    "ExclusiveLock": ("RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"),
    "AccessExclusiveLock": ("AccessShareLock", "RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"),
}
_LOCK_CONFLICTS_VALUES_SQL = ", ".join(f"('{requested}', '{held}')" for requested, held_modes in _LOCK_CONFLICTS.items() for held in held_modes)
_LOCK_OBJECT_COLUMNS = ("locktype", "database", "relation", "page", "tuple", "virtualxid", "transactionid", "classid", "objid", "objsubid")


def _native_blocking_pairs_sql():
    """PostgreSQL 9.6+: виновников называет сам сервер, с учётом режимов и очереди. PID 0 — подготовленная транзакция."""
    return f"""
        SELECT
            blocked.pid AS blocked_pid,
            blocked.usename AS blocked_user,
            now() - blocked.query_start AS blocked_duration,
            blocked.query AS blocked_query,
            blocker.pid AS blocker_pid,
            blocker.usename AS blocker_user,
            now() - blocker.query_start AS blocker_duration,
            CASE WHEN blockers.pid = 0 THEN '{PREPARED_TRANSACTION_LABEL}' ELSE blocker.query END AS blocker_query
        FROM (SELECT DISTINCT pid FROM pg_catalog.pg_locks WHERE NOT granted) AS waiting
        JOIN pg_catalog.pg_stat_activity AS blocked
            ON blocked.pid = waiting.pid
        CROSS JOIN LATERAL (SELECT DISTINCT unnest(pg_catalog.pg_blocking_pids(waiting.pid)) AS pid) AS blockers
        LEFT JOIN pg_catalog.pg_stat_activity AS blocker
            ON blocker.pid = blockers.pid
        WHERE blockers.pid = 0 OR blocker.pid IS NOT NULL
    """


def _computed_blocking_pairs_sql(*, is_greenplum):
    """PostgreSQL 9.4/9.5 и Greenplum/Greengage: виновники вычисляются по pg_locks и таблице конфликтов.

    В Greenplum pg_blocking_pids() видит только координатор, а ждать можно и на сегменте. Поэтому
    блокировки сравниваются внутри одного сегмента, а процессы сводятся к сессии координатора по
    mppsessionid. Ожидание места в очереди ресурсов — не блокировка другим процессом, оно пропускается.

    Порядок очереди в pg_locks не виден. Если никто не удерживает мешающую блокировку, виновником
    считается процесс с мешающим запросом, начатым раньше (priority 1), и только без таких — любой (priority 2).
    """
    if is_greenplum:
        segment = "gp_segment_id"
        session_key = "CASE WHEN mppsessionid > 0 THEN mppsessionid ELSE -pid END"
        sessions = "SELECT DISTINCT ON (sess_id) sess_id AS session_key, pid, usename, query_start, query FROM pg_catalog.pg_stat_activity WHERE sess_id > 0 ORDER BY sess_id, backend_start"
    else:
        segment = "-1"
        session_key = "pid"
        sessions = "SELECT pid AS session_key, pid, usename, query_start, query FROM pg_catalog.pg_stat_activity"
    same_object = "\n           AND ".join(f"other.{column} IS NOT DISTINCT FROM waiting.{column}" for column in _LOCK_OBJECT_COLUMNS)
    return f"""
        WITH locks AS (
            SELECT {", ".join(_LOCK_OBJECT_COLUMNS)}, pid, mode, granted, {segment} AS segment_id, {session_key} AS session_key
            FROM pg_catalog.pg_locks
            WHERE locktype <> 'resource queue'
        ),
        sessions AS ({sessions}),
        lock_conflicts(requested, held) AS (VALUES {_LOCK_CONFLICTS_VALUES_SQL}),
        candidates AS (
            SELECT
                waiting.segment_id,
                waiting.pid AS waiting_pid,
                waiting.session_key AS blocked_key,
                other.session_key AS blocker_key,
                other.pid AS holder_pid,
                CASE WHEN other.granted THEN 0 WHEN blocker.query_start <= blocked.query_start THEN 1 ELSE 2 END AS priority
            FROM locks AS waiting
            JOIN locks AS other
                ON other.segment_id = waiting.segment_id
           AND {same_object}
           AND other.session_key IS DISTINCT FROM waiting.session_key
            JOIN lock_conflicts
                ON lock_conflicts.requested = waiting.mode
               AND lock_conflicts.held = other.mode
            LEFT JOIN sessions AS blocked
                ON blocked.session_key = waiting.session_key
            LEFT JOIN sessions AS blocker
                ON blocker.session_key = other.session_key
            WHERE NOT waiting.granted
        ),
        ranked AS (
            SELECT candidates.*, MIN(priority) OVER (PARTITION BY segment_id, waiting_pid) AS best_priority
            FROM candidates
        )
        SELECT DISTINCT
            blocked.pid AS blocked_pid,
            blocked.usename AS blocked_user,
            now() - blocked.query_start AS blocked_duration,
            blocked.query AS blocked_query,
            blocker.pid AS blocker_pid,
            blocker.usename AS blocker_user,
            now() - blocker.query_start AS blocker_duration,
            CASE
                WHEN ranked.holder_pid IS NULL THEN '{PREPARED_TRANSACTION_LABEL}'
                WHEN blocker.pid IS NULL THEN 'Процесс без сессии на координаторе: сегмент ' || ranked.segment_id || ', PID ' || ranked.holder_pid
                ELSE blocker.query
            END AS blocker_query
        FROM ranked
        JOIN sessions AS blocked
            ON blocked.session_key = ranked.blocked_key
        LEFT JOIN sessions AS blocker
            ON blocker.session_key = ranked.blocker_key
        WHERE ranked.priority = ranked.best_priority
    """


def blocking_pairs_sql(server):
    """Пары «ждёт — мешает» без фильтров: общий источник вкладки «Блокировки» и PDF-отчёта."""
    if server.is_greenplum or server.version_num < 90600:
        return _computed_blocking_pairs_sql(is_greenplum=server.is_greenplum)
    return _native_blocking_pairs_sql()


def blocking_locks_sql(server):
    """Текст запроса вкладки «Блокировки» с фильтрами по пользователям."""
    return f"""
        SELECT blocked_pid, blocked_user, blocked_duration, blocked_query, blocker_pid, blocker_user, blocker_duration, blocker_query,
            (SELECT {backend_token_sql("session", "activity")} FROM pg_catalog.pg_stat_activity AS activity WHERE activity.pid = blocked_pid) AS blocked_token,
            (SELECT {backend_token_sql("session", "activity")} FROM pg_catalog.pg_stat_activity AS activity WHERE activity.pid = blocker_pid) AS blocker_token
        FROM ({blocking_pairs_sql(server)}) AS pairs
        WHERE (%s = '' OR blocked_user ILIKE %s ESCAPE '!')
          AND (%s = '' OR blocker_user ILIKE %s ESCAPE '!')
        ORDER BY blocked_duration DESC NULLS LAST, blocked_pid, blocker_pid;
    """


IDLE_TRANSACTIONS_SQL = f"""
        SELECT
            pid,
            usename,
            application_name,
            client_addr,
            state,
            now() - xact_start AS transaction_duration,
            now() - state_change AS idle_duration,
            query,
            {backend_token_sql("idle_transaction", "activity")} AS token
        FROM pg_catalog.pg_stat_activity AS activity
        WHERE state IN {IDLE_IN_TRANSACTION_STATES}
          AND (%s = '' OR usename ILIKE %s ESCAPE '!')
        -- У транзакции, прерванной ошибкой, сервер стирает xact_start.
        ORDER BY COALESCE(xact_start, state_change);
"""
