"""Запросы обслуживания: команды VACUUM/ANALYZE/EXPLAIN, завершение сессии, статистика таблицы."""

from psycopg2 import sql

from db_statistics.queries.common import partitions_sql, table_stats_source
from db_statistics.queries.performance_sql import backend_token_sql, blocking_pairs_sql, user_backend_sql, wait_columns_sql


def stop_backend_sql(server, *, kind, cancel_only=False):
    """Отмена запроса (cancel_only) или завершение всей сессии.

    kind — что пользователь видел в строке; если сессия с тех пор занялась другим, она не найдётся.
    """
    function = "pg_cancel_backend" if cancel_only else "pg_terminate_backend"
    lock_clause = ""
    if kind == "lock":
        # Сессия может держать блокировку и между транзакциями, поэтому проверяется не транзакция, а само ожидание.
        lock_clause = f"\n          AND activity.pid IN (SELECT unnest(ARRAY[pairs.blocked_pid, pairs.blocker_pid]) FROM ({blocking_pairs_sql(server)}) AS pairs)"
        kind = "session"
    return f"""
        SELECT
            pg_catalog.{function}(activity.pid),
            activity.pid,
            activity.usename,
            activity.datname,
            activity.application_name,
            activity.client_addr,
            activity.client_port,
            activity.state,
            activity.backend_start,
            activity.xact_start,
            activity.query_start,
            activity.state_change,
            {wait_columns_sql(server, "activity")},
            now() - activity.backend_start AS session_duration,
            CASE WHEN activity.query_start IS NULL THEN NULL ELSE now() - activity.query_start END AS query_duration,
            activity.query
        FROM pg_catalog.pg_stat_activity AS activity
        WHERE activity.pid = %s
          AND activity.pid <> pg_backend_pid()
          AND {backend_token_sql(kind, "activity")} = %s
          AND {user_backend_sql(server)}{lock_clause};
    """


def table_statistics_sql(server):
    """Текст запроса статистики одной таблицы."""
    return f"""
                    SELECT
                        COALESCE(n_live_tup, 0)::bigint,
                        COALESCE(n_dead_tup, 0)::bigint,
                        last_vacuum,
                        last_autovacuum,
                        last_analyze,
                        last_autoanalyze
                    FROM {table_stats_source(server)} AS table_stats
                    WHERE schemaname = %s AND relname = %s
                      -- Строк партиционированной таблицы сервер не считает: у неё в статистике всегда нули.
                      AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid = relid AND relkind = 'p')
"""


def can_maintain_sql(server):
    """Может ли роль выполнить VACUUM и ANALYZE таблицы и всех её партиций; NULL — нет такой таблицы.

    Без прав сервер не возвращает ошибку: он пропускает таблицу или партицию с предупреждением на своём языке.
    """
    maintain = " OR has_table_privilege(class.oid, 'MAINTAIN')" if server.version_num >= 170000 else ""
    return f"""
        WITH partitions AS ({partitions_sql(server)}
        ),
        target AS (
            SELECT table_class.oid
            FROM pg_catalog.pg_class AS table_class
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = table_class.relnamespace
            WHERE namespace.nspname = %s AND table_class.relname = %s
        )
        SELECT bool_and(pg_has_role(class.relowner, 'USAGE') OR (pg_has_role(database.datdba, 'USAGE') AND NOT class.relisshared){maintain})
        FROM pg_catalog.pg_class AS class
        JOIN pg_catalog.pg_database AS database
            ON database.datname = current_database()
        WHERE class.oid IN (SELECT oid FROM target)
           OR class.oid IN (SELECT partitions.relid FROM partitions JOIN target ON target.oid = partitions.root_relid WHERE partitions.is_leaf);
    """


# Прошлый запуск той же задачи: приложение упало, а сервер об этом не узнал и продолжает работу.
STOP_PREVIOUS_RUN_SQL = """
        SELECT pg_terminate_backend(pid)
        FROM pg_catalog.pg_stat_activity
        WHERE application_name = %s AND pid <> pg_backend_pid();
"""


# Операция задачи: её сессию узнают по имени приложения.
CANCEL_RUN_SQL = """
        SELECT pg_cancel_backend(pid)
        FROM pg_catalog.pg_stat_activity
        WHERE application_name = %s AND state = 'active' AND pid <> pg_backend_pid();
"""


def operation_statement(operation, table_identifier):
    """Команда обслуживания для таблицы. table_identifier — psycopg2.sql.Identifier, значения не подставляются."""
    if operation in {"vacuum", "vacuum_full"}:
        return sql.SQL("VACUUM {mode} {table}").format(mode=sql.SQL("FULL") if operation == "vacuum_full" else sql.SQL(""), table=table_identifier)
    if operation == "analyze":
        return sql.SQL("ANALYZE {table}").format(table=table_identifier)
    return sql.SQL("EXPLAIN (ANALYZE, BUFFERS, VERBOSE, FORMAT TEXT) SELECT * FROM {table}").format(table=table_identifier)
