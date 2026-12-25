"""Общие SQL-фрагменты, которые используют несколько модулей запросов."""

# Служебные схемы, которые не показываются пользователю как обычные объекты БД.
EXCLUDED_SYSTEM_SCHEMAS_SQL = "('pg_catalog', 'information_schema', 'gp_toolkit')"


# Живые и мёртвые строки таблиц Greenplum/Greengage. Статистика координатора для них неверна:
# на версии 6 мёртвых строк в ней нет вовсе, а после VACUUM счётчики обнуляются до следующего
# ANALYZE. Поэтому значения собираются с сегментов: gp_dist_random() читает pg_class каждого
# сегмента, и функции статистики выполняются там же. У реплицированной таблицы на каждом
# сегменте лежит полная копия, поэтому копии не складываются. Пока сегменты ничего не сообщили
# (они отправляют счётчики с задержкой), показывается значение координатора.
#
# Функции вычисляются во вложенном запросе, а складываются снаружи. Без этого Greenplum 7 сначала собирает
# все копии строки pg_class на один сегмент, и функция трижды возвращает значение этого сегмента вместо
# суммы по всем. random() не даёт планировщику слить вложенный запрос с внешним: одних функций stable мало.
_GREENPLUM_TABLE_STATS_SQL = """(
            SELECT
                coordinator.relid,
                coordinator.schemaname,
                coordinator.relname,
                coordinator.seq_scan,
                coordinator.idx_scan,
                CASE WHEN COALESCE(segments.total_live + segments.total_dead, 0) = 0 THEN coordinator.n_live_tup WHEN policy.policytype = 'r' THEN segments.max_live ELSE segments.total_live END AS n_live_tup,
                CASE WHEN COALESCE(segments.total_live + segments.total_dead, 0) = 0 THEN coordinator.n_dead_tup WHEN policy.policytype = 'r' THEN segments.max_dead ELSE segments.total_dead END AS n_dead_tup,
                coordinator.last_vacuum,
                coordinator.last_autovacuum,
                coordinator.last_analyze,
                coordinator.last_autoanalyze
            FROM pg_catalog.pg_stat_user_tables AS coordinator
            LEFT JOIN (
                SELECT relid, SUM(live) AS total_live, SUM(dead) AS total_dead, MAX(live) AS max_live, MAX(dead) AS max_dead
                FROM (
                    SELECT
                        segment_class.oid AS relid,
                        pg_stat_get_live_tuples(segment_class.oid) AS live,
                        pg_stat_get_dead_tuples(segment_class.oid) AS dead,
                        random() AS keep_on_segment
                    FROM gp_dist_random('pg_catalog.pg_class') AS segment_class
                    WHERE segment_class.relkind IN ('r', 'm')
                ) AS measured
                GROUP BY relid
            ) AS segments
                ON segments.relid = coordinator.relid
            LEFT JOIN pg_catalog.gp_distribution_policy AS policy
                ON policy.localoid = coordinator.relid
        )"""


def table_stats_source(server):
    """Источник статистики таблиц для FROM: системное представление или сводка по сегментам Greenplum."""
    return _GREENPLUM_TABLE_STATS_SQL if server.is_greenplum else "pg_catalog.pg_stat_user_tables"


# Таблицы и индексы читают сегменты, поэтому счётчик обращений координатора почти всегда ноль. Один запрос
# увеличивает счётчик на каждом сегменте, где выполнялся, поэтому берётся максимум по сегментам, а не сумма.
_GREENPLUM_TABLE_SCANS_SQL = """(
            SELECT
                COALESCE(index_info.indrelid, measured.relid) AS relid,
                MAX(CASE WHEN index_info.indexrelid IS NULL THEN measured.scans END) AS seq_scan,
                SUM(CASE WHEN index_info.indexrelid IS NOT NULL THEN measured.scans END)::bigint AS idx_scan
            FROM (
                SELECT relid, MAX(scans) AS scans
                FROM (
                    SELECT segment_class.oid AS relid, pg_stat_get_numscans(segment_class.oid) AS scans, random() AS keep_on_segment
                    FROM gp_dist_random('pg_catalog.pg_class') AS segment_class
                    WHERE segment_class.relkind IN ('r', 'm', 'i')
                ) AS copies
                GROUP BY relid
            ) AS measured
            LEFT JOIN pg_catalog.pg_index AS index_info
                ON index_info.indexrelid = measured.relid
            GROUP BY 1
        )"""


def table_scans_source(server):
    """Число чтений таблиц целиком и по индексам для FROM: relid, seq_scan, idx_scan."""
    return _GREENPLUM_TABLE_SCANS_SQL if server.is_greenplum else "pg_catalog.pg_stat_user_tables"


# Данные читают и пишут сегменты: у координатора доля попаданий в кэш всегда почти 100 %, а вставленных строк почти нет.
# Транзакции считает координатор: на сегментах одна и та же транзакция учтена на каждом.
_GREENPLUM_DATABASE_COUNTERS = {
    "blks_fetched": "pg_stat_get_db_blocks_fetched",
    "blks_hit": "pg_stat_get_db_blocks_hit",
    "tup_returned": "pg_stat_get_db_tuples_returned",
    "tup_fetched": "pg_stat_get_db_tuples_fetched",
    "tup_inserted": "pg_stat_get_db_tuples_inserted",
    "tup_updated": "pg_stat_get_db_tuples_updated",
    "tup_deleted": "pg_stat_get_db_tuples_deleted",
    "temp_files": "pg_stat_get_db_temp_files",
    "temp_bytes": "pg_stat_get_db_temp_bytes",
    "deadlocks": "pg_stat_get_db_deadlocks",
    "blk_read_time": "pg_stat_get_db_blk_read_time",
    "blk_write_time": "pg_stat_get_db_blk_write_time",
}
_SUMMED_COUNTERS_SQL = ", ".join(f"SUM({column}) AS {column}" for column in _GREENPLUM_DATABASE_COUNTERS)
_MEASURED_COUNTERS_SQL = ", ".join(f"{function}(database.oid) AS {column}" for column, function in _GREENPLUM_DATABASE_COUNTERS.items())
_GREENPLUM_DATABASE_STATS_SQL = f"""(
            SELECT
                coordinator.datname, coordinator.numbackends, coordinator.xact_commit, coordinator.xact_rollback, coordinator.stats_reset,
                total.blks_hit, total.blks_fetched - total.blks_hit AS blks_read,
                {", ".join(f"total.{column}" for column in _GREENPLUM_DATABASE_COUNTERS if not column.startswith("blks_"))}
            FROM pg_catalog.pg_stat_database AS coordinator
            CROSS JOIN (
                SELECT {_SUMMED_COUNTERS_SQL}
                FROM (
                    SELECT {_MEASURED_COUNTERS_SQL}, random() AS keep_on_segment
                    FROM gp_dist_random('pg_catalog.pg_database') AS database
                    WHERE database.datname = current_database()
                    UNION ALL
                    SELECT {_MEASURED_COUNTERS_SQL}, 0 AS keep_on_segment
                    FROM pg_catalog.pg_database AS database
                    WHERE database.datname = current_database()
                ) AS measured
            ) AS total
            WHERE coordinator.datname = current_database()
        )"""


def database_stats_source(server):
    """Счётчики базы для FROM: pg_stat_database, а для Greenplum — вместе с сегментами (только текущая база)."""
    return _GREENPLUM_DATABASE_STATS_SQL if server.is_greenplum else "pg_catalog.pg_stat_database"


def client_connections_sql(server):
    """Число подключений клиентов: служебные процессы сервера не занимают места из max_connections."""
    if server.version_num < 100000:
        return "(SELECT COUNT(*) FROM pg_catalog.pg_stat_activity)"
    count = "COUNT(*)"
    if server.is_greenplum:
        # Служебный процесс «dtx recovery process» всегда один и подключён к базе. Обычной роли его тип не виден,
        # поэтому он узнаётся по остальным признакам и вычитается.
        count += " - MAX(CASE WHEN backend_type IS NULL AND usesysid = 10 AND application_name = '' THEN 1 ELSE 0 END)"
    return f"(SELECT {count} FROM pg_catalog.pg_stat_activity WHERE datid IS NOT NULL AND COALESCE(backend_type, 'client backend') = 'client backend')"


# Чужие сессии, запросы которых сервер скрывает от роли без pg_read_all_stats (pg_monitor) или суперпользователя.
HIDDEN_SESSIONS_SQL = """
        SELECT COUNT(*)
        FROM pg_catalog.pg_stat_activity
        WHERE datid IS NOT NULL AND pid <> pg_backend_pid() AND query = '<insufficient privilege>'
"""


def setting_sql(name):
    """Значение параметра сервера или NULL, если такого параметра нет.

    current_setting(name, true) работает только с PostgreSQL 9.6, а Greenplum/Greengage 6 построены на 9.4.
    """
    return f"(SELECT current_setting(name) FROM pg_catalog.pg_settings WHERE name = '{name}')"


# Блокировка индекса или TOAST-таблицы тоже мешает узнать размер, поэтому считается блокировкой самой таблицы.
LOCKED_RELATIONS_SQL = """
        SELECT DISTINCT COALESCE(owner.oid, index_info.indrelid, locks.relation)::bigint
        FROM pg_catalog.pg_locks AS locks
        LEFT JOIN pg_catalog.pg_index AS index_info
            ON index_info.indexrelid = locks.relation
        LEFT JOIN pg_catalog.pg_class AS owner
            ON owner.reltoastrelid = COALESCE(index_info.indrelid, locks.relation)
        WHERE locks.locktype = 'relation'
          AND locks.mode = 'AccessExclusiveLock'
          AND locks.database = (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database());
"""

# Размеры, которые каждый сегмент Greenplum считает для своей части таблиц. OID меньше 16384 — системные объекты.
# О вложенном запросе и random() см. _GREENPLUM_TABLE_STATS_SQL.
_SEGMENT_SIZES_SQL = """(
            SELECT
                relid,
                SUM(table_bytes)::bigint AS table_bytes,
                SUM(index_bytes)::bigint AS index_bytes,
                SUM(heap_bytes)::bigint AS heap_bytes,
                SUM(live)::bigint AS total_live,
                MAX(live) AS max_live
            FROM (
                SELECT
                    class.oid AS relid,
                    pg_table_size(class.oid) AS table_bytes,
                    pg_indexes_size(class.oid) AS index_bytes,
                    pg_relation_size(class.oid) AS heap_bytes,
                    pg_stat_get_live_tuples(class.oid) AS live,
                    random() AS keep_on_segment
                FROM gp_dist_random('pg_catalog.pg_class') AS class
                WHERE class.oid >= 16384 AND {condition}
            ) AS measured
            GROUP BY relid
        )"""

# Таблица, её TOAST-таблица и индексы по данным последнего VACUUM или ANALYZE.
_LOCKED_SIZES_SQL = """
        SELECT
            class.oid AS relid,
            CASE WHEN {is_external} THEN 0 ELSE (class.relpages + COALESCE(toast.relpages, 0) + COALESCE(indexes.pages, 0))::bigint * current_setting('block_size')::int END AS total_bytes,
            COALESCE(indexes.pages, 0)::bigint * current_setting('block_size')::int AS index_bytes,
            CASE WHEN class.reltuples > 0 AND NOT {is_external} THEN class.reltuples::bigint END AS row_count,
            TRUE AS is_locked
        FROM pg_catalog.pg_class AS class
        LEFT JOIN pg_catalog.pg_class AS toast
            ON toast.oid = class.reltoastrelid
        LEFT JOIN (
            SELECT index_info.indrelid, SUM(index_class.relpages) AS pages
            FROM pg_catalog.pg_index AS index_info
            JOIN pg_catalog.pg_class AS index_class
                ON index_class.oid = index_info.indexrelid
            GROUP BY index_info.indrelid
        ) AS indexes
            ON indexes.indrelid = class.oid
        WHERE class.oid IN ({relids})"""


def relation_sizes_sql(server, relations, *, condition="class.relkind IN ('r', 'm')"):
    """Размеры и число строк таблиц: relid, total_bytes, index_bytes, row_count, is_locked.

    relations — источник для FROM с колонкой relid; condition — какие отношения pg_class нужны (для Greenplum).

    На координаторе Greenplum каждая функция размера — отдельный запрос на все сегменты: на тысячах
    партиций список не укладывался в таймаут. Поэтому там размеры считают сами сегменты за одно обращение.

    row_count — оценка по ANALYZE, без него — по счётчикам статистики; NULL, если неизвестно и то и другое.

    Таблицу под ACCESS EXCLUSIVE (например, во время VACUUM FULL) функции размера ждали бы до таймаута,
    и не открылся бы весь список. Для неё берётся оценка из каталога, is_locked — признак такой строки.
    """
    locked = ", ".join(str(relid) for relid in server.locked_relations)
    # В Greenplum до версии 7 внешняя таблица — обычное отношение без файла, а в её reltuples и relpages стоят условные числа.
    is_external = "class.relstorage = 'x'" if server.is_greenplum and server.version_num < 100000 else "FALSE"
    if server.is_greenplum:
        if locked:
            condition += f" AND class.oid NOT IN ({locked})"
        measured = f"""
        SELECT
            class.oid AS relid,
            segments.table_bytes + segments.index_bytes AS total_bytes,
            segments.index_bytes,
            CASE
                WHEN {is_external} THEN NULL
                WHEN class.reltuples > 0 THEN class.reltuples::bigint
                WHEN segments.total_live > 0 THEN CASE WHEN policy.policytype = 'r' THEN segments.max_live ELSE segments.total_live END
                WHEN segments.heap_bytes = 0 OR (class.reltuples = 0 AND class.relpages > 0) THEN 0
            END AS row_count,
            FALSE AS is_locked
        FROM {_SEGMENT_SIZES_SQL.format(condition=condition)} AS segments
        JOIN pg_catalog.pg_class AS class
            ON class.oid = segments.relid
        LEFT JOIN pg_catalog.gp_distribution_policy AS policy
            ON policy.localoid = class.oid"""
    else:
        measured = f"""
        SELECT
            relid,
            table_bytes + index_bytes AS total_bytes,
            index_bytes,
            row_count,
            FALSE AS is_locked
        FROM (
            SELECT
                class.oid AS relid,
                pg_table_size(class.oid) AS table_bytes,
                pg_indexes_size(class.oid) AS index_bytes,
                CASE
                    WHEN class.reltuples > 0 THEN class.reltuples::bigint
                    WHEN pg_stat_get_live_tuples(class.oid) > 0 THEN pg_stat_get_live_tuples(class.oid)
                    WHEN class.relkind = 'f' THEN NULL
                    WHEN (class.reltuples = 0 AND class.relpages > 0) OR pg_relation_size(class.oid) = 0 THEN 0
                END AS row_count
            FROM {relations} AS wanted
            JOIN pg_catalog.pg_class AS class
                ON class.oid = wanted.relid
            {f"WHERE class.oid NOT IN ({locked})" if locked else ""}
        ) AS measured"""
    return f"{measured}\n        UNION ALL{_LOCKED_SIZES_SQL.format(relids=locked, is_external=is_external)}" if locked else measured


def partitions_sql(server):
    """Партиции любого уровня: relid, root_relid (сама партиционированная таблица), is_leaf (содержит данные)."""
    if server.version_num >= 100000:
        return """
            WITH RECURSIVE tree AS (
                SELECT oid AS relid, oid AS root_relid
                FROM pg_catalog.pg_class
                WHERE relkind = 'p' AND NOT relispartition
                UNION ALL
                SELECT inherits.inhrelid, tree.root_relid
                FROM tree
                JOIN pg_catalog.pg_inherits AS inherits
                    ON inherits.inhparent = tree.relid
            )
            SELECT tree.relid, tree.root_relid, class.relkind <> 'p' AS is_leaf
            FROM tree
            JOIN pg_catalog.pg_class AS class
                ON class.oid = tree.relid
            WHERE tree.relid <> tree.root_relid"""
    if server.is_greenplum:
        return """
            SELECT
                rule.parchildrelid AS relid,
                levels.parrelid AS root_relid,
                NOT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits AS inherits WHERE inherits.inhparent = rule.parchildrelid) AS is_leaf
            FROM pg_catalog.pg_partition_rule AS rule
            JOIN pg_catalog.pg_partition AS levels
                ON levels.oid = rule.paroid
            WHERE NOT levels.paristemplate"""
    # До PostgreSQL 10 партиций как объекта базы нет, только наследование.
    return "SELECT NULL::oid AS relid, NULL::oid AS root_relid, NULL::boolean AS is_leaf WHERE FALSE"


def relation_totals_ctes(server):
    """CTE relation_totals: одна строка с размерами индексов, временных таблиц и материализованных представлений.

    Размеры обычных таблиц здесь не нужны, а их подсчёт на тысячах партиций занимал бы почти всё время.
    """
    locked = ", ".join(str(relid) for relid in server.locked_relations) or "0"
    source = "gp_dist_random('pg_catalog.pg_class')" if server.is_greenplum else "pg_catalog.pg_class"
    return f"""
        WITH candidates AS (
            SELECT
                class.oid AS relid,
                class.relkind,
                class.relpersistence = 't' OR namespace.nspname LIKE 'pg_temp_%%' AS is_temporary,
                class.oid IN ({locked}) OR COALESCE(index_info.indrelid IN ({locked}), FALSE) AS is_locked,
                class.relpages
            FROM pg_catalog.pg_class AS class
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = class.relnamespace
            LEFT JOIN pg_catalog.pg_index AS index_info
                ON index_info.indexrelid = class.oid
            WHERE class.relkind IN ('r', 'm', 'i')
              AND (class.relkind <> 'r' OR class.relpersistence = 't')
              AND namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
              AND namespace.nspname NOT LIKE 'pg_toast%%'
              AND namespace.nspname <> 'pg_aoseg'
        ),
        measured AS (
            SELECT relid, SUM(size_bytes)::bigint AS size_bytes
            FROM (
                SELECT class.oid AS relid, pg_total_relation_size(class.oid) AS size_bytes, random() AS keep_on_segment
                FROM {source} AS class
                WHERE class.oid >= 16384
                  AND class.relkind IN ('r', 'm', 'i')
                  AND (class.relkind <> 'r' OR class.relpersistence = 't')
                  -- Индексы TOAST в сумму не входят, а у заблокированной таблицы они тоже заблокированы.
                  AND class.relnamespace NOT IN (SELECT oid FROM pg_catalog.pg_namespace WHERE nspname LIKE 'pg_toast%%')
                  AND class.oid NOT IN ({locked})
                  AND class.oid NOT IN (SELECT indexrelid FROM pg_catalog.pg_index WHERE indrelid IN ({locked}))
            ) AS sizes
            GROUP BY relid
        ),
        relation_totals AS (
            SELECT
                COALESCE(SUM(CASE WHEN candidates.relkind = 'i' THEN COALESCE(measured.size_bytes, 0) + locked_bytes END), 0)::bigint AS index_bytes,
                COALESCE(SUM(CASE WHEN candidates.is_temporary AND candidates.relkind <> 'i' THEN COALESCE(measured.size_bytes, 0) + locked_bytes END), 0)::bigint AS temp_bytes,
                COALESCE(SUM(CASE WHEN candidates.relkind = 'm' THEN COALESCE(measured.size_bytes, 0) + locked_bytes END), 0)::bigint AS materialized_bytes
            FROM (
                -- Размер заблокированной таблицы узнать нельзя, поэтому берётся оценка из каталога: сама таблица, TOAST и индексы.
                SELECT candidates.*, CASE WHEN is_locked THEN (relpages + CASE WHEN relkind = 'i' THEN 0 ELSE COALESCE(related_pages, 0) END)::bigint * current_setting('block_size')::int ELSE 0 END AS locked_bytes
                FROM candidates
                LEFT JOIN (
                    SELECT owner_relid, SUM(relpages) AS related_pages
                    FROM (
                        SELECT owner.oid AS owner_relid, toast.relpages
                        FROM pg_catalog.pg_class AS owner
                        JOIN pg_catalog.pg_class AS toast
                            ON toast.oid = owner.reltoastrelid
                        WHERE owner.oid IN ({locked})
                        UNION ALL
                        SELECT owner.oid, index_class.relpages
                        FROM pg_catalog.pg_class AS owner
                        JOIN pg_catalog.pg_index AS index_info
                            ON index_info.indrelid = owner.oid
                        JOIN pg_catalog.pg_class AS index_class
                            ON index_class.oid = index_info.indexrelid
                        WHERE owner.oid IN ({locked})
                    ) AS parts
                    GROUP BY owner_relid
                ) AS related
                    ON related.owner_relid = candidates.relid
            ) AS candidates
            LEFT JOIN measured
                ON measured.relid = candidates.relid
        )"""
