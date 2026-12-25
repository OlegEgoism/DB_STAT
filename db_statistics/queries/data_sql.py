"""SQL-запросы раздела «Данные» (таблицы, схемы, представления, функции, временные и TOAST-таблицы).

Вынесены из views/data.py, чтобы представление отвечало только за разбор запроса и
ответ. Значения пользователя в текст не подставляются: поиск и избранное передаются
через where_sql с параметрами psycopg2, сортировка — через белый список колонок.
"""

from psycopg2 import sql

from db_statistics.queries.common import EXCLUDED_SYSTEM_SCHEMAS_SQL, partitions_sql, relation_sizes_sql

# Сколько крупнейших объектов показывает кольцевая диаграмма; остальные она объединяет.
CHART_ITEMS = 8


def _page_and_chart_sql(source, *, columns, names, direction, sort_column):
    """Страница списка и крупнейшие объекты для диаграммы за один проход по CTE source.

    Размеры — самая дорогая часть, поэтому второй раз ради диаграммы их не считают. Первые колонки:
    номер в сортировке, место по размеру, всего строк, общий размер. Параметры в конце: offset, offset + размер страницы.
    """
    return f"""
        SELECT *
        FROM (
            SELECT
                row_number() OVER (ORDER BY {sort_column} {direction} NULLS LAST, {names}) AS position,
                row_number() OVER (ORDER BY size_bytes DESC, {names}) AS size_rank,
                COUNT(*) OVER () AS total_count,
                (SUM(size_bytes) OVER ())::bigint AS total_size_bytes,
                {columns}
            FROM {source}
        ) AS ranked
        WHERE (position > %s AND position <= %s) OR size_rank <= {CHART_ITEMS}
        ORDER BY position;
    """


def schemas_ctes(server, *, where_sql=""):
    """CTE schemas: схемы с таблицами. Партиции входят в размер, но отдельными таблицами не считаются."""
    return f"""
        WITH partitions AS ({partitions_sql(server)}
        ),
        relations AS (
            SELECT
                table_class.oid AS relid,
                namespace.nspname AS schema_name,
                COALESCE(owner.rolname, '-') AS schema_owner,
                partitions.relid IS NOT NULL AS is_partition
            FROM pg_catalog.pg_class AS table_class
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = table_class.relnamespace
            LEFT JOIN pg_catalog.pg_roles AS owner
                ON owner.oid = namespace.nspowner
            LEFT JOIN partitions
                ON partitions.relid = table_class.oid
            WHERE table_class.relkind IN ('r', 'p', 'm')
              AND namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
              AND namespace.nspname NOT LIKE 'pg_toast%%'
              {where_sql}
        ),
        sizes AS ({relation_sizes_sql(server, "relations")}
        ),
        schemas AS (
            SELECT
                relations.schema_name,
                relations.schema_owner,
                COUNT(CASE WHEN NOT relations.is_partition THEN 1 END)::bigint AS table_count,
                COALESCE(SUM(sizes.total_bytes), 0)::bigint AS size_bytes
            FROM relations
            LEFT JOIN sizes
                ON sizes.relid = relations.relid
            GROUP BY relations.schema_name, relations.schema_owner
        )"""


def schema_sizes_sql(server, *, direction, sort_column, where_sql):
    """Текст запроса для раздела «Данные»."""
    columns = "schema_name, schema_owner, table_count, size_bytes, pg_size_pretty(size_bytes) AS table_size"
    return schemas_ctes(server, where_sql=where_sql) + _page_and_chart_sql("schemas", columns=columns, names="schema_name", direction=direction, sort_column=sort_column)


def tables_ctes(server, *, where_sql="", merge_partitions=True):
    """CTE tables: таблицы с размерами. Партиционированная таблица — одна строка с суммой по всем партициям.

    merge_partitions=True: вместо партиции, подошедшей под where_sql, показывается вся её таблица.
    False: показываются ровно те отношения, которые подошли, в том числе отдельные партиции.
    """
    shown = "COALESCE(partitions.root_relid, table_class.oid)" if merge_partitions else "table_class.oid"
    return f"""
        WITH partitions AS ({partitions_sql(server)}
        ),
        shown AS (
            SELECT DISTINCT {shown} AS relid
            FROM pg_catalog.pg_class AS table_class
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = table_class.relnamespace
            LEFT JOIN partitions
                ON partitions.relid = table_class.oid
            WHERE (table_class.relkind IN ('r', 'p') OR (table_class.relkind = 'f' AND partitions.relid IS NOT NULL))
              AND namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
              AND namespace.nspname NOT LIKE 'pg_toast%%'
              {where_sql}
        ),
        relations AS (
            SELECT shown.relid AS shown_relid, shown.relid, FALSE AS is_partition
            FROM shown
            UNION ALL
            SELECT partitions.root_relid, partitions.relid, TRUE
            FROM shown
            JOIN partitions
                ON partitions.root_relid = shown.relid
            WHERE partitions.is_leaf
        ),
        sizes AS ({relation_sizes_sql(server, "(SELECT DISTINCT relid FROM relations)")}
        ),
        totals AS (
            SELECT
                relations.shown_relid AS relid,
                COUNT(CASE WHEN relations.is_partition THEN 1 END)::bigint AS partition_count,
                COALESCE(SUM(sizes.total_bytes), 0)::bigint AS size_bytes,
                COALESCE(SUM(sizes.index_bytes), 0)::bigint AS index_size_bytes,
                -- Своё число строк у партиционированной таблицы — та же сумма по партициям, второй раз она не нужна.
                (CASE WHEN bool_or(relations.is_partition) THEN SUM(CASE WHEN relations.is_partition THEN sizes.row_count END) ELSE SUM(sizes.row_count) END)::bigint AS row_count,
                bool_or(relations.is_partition AND sizes.row_count IS NULL) AS is_row_count_partial,
                COALESCE(bool_or(sizes.is_locked), FALSE) AS is_locked
            FROM relations
            LEFT JOIN sizes
                ON sizes.relid = relations.relid
            GROUP BY relations.shown_relid
        ),
        tables AS (
            SELECT
                namespace.nspname AS schema_name,
                table_class.relname AS table_name,
                COALESCE(owner.rolname, '-') AS table_owner,
                totals.size_bytes,
                totals.index_size_bytes,
                COALESCE(indexes.index_count, 0) AS index_count,
                totals.row_count,
                totals.is_row_count_partial,
                totals.partition_count,
                totals.is_locked
            FROM totals
            JOIN pg_catalog.pg_class AS table_class
                ON table_class.oid = totals.relid
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = table_class.relnamespace
            LEFT JOIN pg_catalog.pg_roles AS owner
                ON owner.oid = table_class.relowner
            LEFT JOIN (SELECT indrelid, COUNT(*) AS index_count FROM pg_catalog.pg_index GROUP BY indrelid) AS indexes
                ON indexes.indrelid = totals.relid
        )"""


# Партиции одной таблицы: условие для tables_ctes(merge_partitions=False), параметры — схема и имя таблицы.
PARTITIONS_OF_TABLE_SQL = """
              AND partitions.is_leaf
              AND partitions.root_relid = (
                  SELECT root.oid
                  FROM pg_catalog.pg_class AS root
                  JOIN pg_catalog.pg_namespace AS root_namespace
                      ON root_namespace.oid = root.relnamespace
                  WHERE root_namespace.nspname = %s AND root.relname = %s
              )"""


def table_sizes_sql(server, *, direction, sort_column, where_sql, merge_partitions):
    """Текст запроса для раздела «Данные»."""
    columns = "schema_name, table_name, table_owner, size_bytes, pg_size_pretty(size_bytes) AS table_size, index_size_bytes, pg_size_pretty(index_size_bytes) AS index_size, index_count, row_count, is_row_count_partial, partition_count, is_locked"
    return tables_ctes(server, where_sql=where_sql, merge_partitions=merge_partitions) + _page_and_chart_sql("tables", columns=columns, names="schema_name, table_name", direction=direction, sort_column=sort_column)


def views_sql(server, *, direction, sort_column, type_sql, where_sql):
    """Текст запроса для раздела «Данные»."""
    return f"""
        WITH selected_views AS (
            SELECT
                view_class.oid AS relid,
                view_class.relkind,
                namespace.nspname AS schema_name,
                view_class.relname AS view_name,
                COALESCE(owner.rolname, '-') AS view_owner,
                CASE view_class.relkind
                    WHEN 'm' THEN 'Материализованное'
                    ELSE 'Обычное'
                END AS view_type
            FROM pg_catalog.pg_class AS view_class
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = view_class.relnamespace
            LEFT JOIN pg_catalog.pg_roles AS owner
                ON owner.oid = view_class.relowner
            WHERE view_class.relkind IN ('v', 'm')
              AND namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
              AND namespace.nspname NOT LIKE 'pg_toast%%'
              {type_sql}
              {where_sql}
        ),
        relations AS (SELECT relid FROM selected_views WHERE relkind = 'm'),
        sizes AS ({relation_sizes_sql(server, "relations", condition="class.relkind = 'm'")}
        ),
        database_views AS (
            SELECT
                selected_views.schema_name,
                selected_views.view_name,
                selected_views.view_owner,
                selected_views.view_type,
                COALESCE(sizes.total_bytes, 0)::bigint AS size_bytes,
                COALESCE(sizes.index_bytes, 0)::bigint AS index_size_bytes,
                sizes.row_count,
                COALESCE(sizes.is_locked, FALSE) AS is_locked
            FROM selected_views
            LEFT JOIN sizes
                ON sizes.relid = selected_views.relid
        )
        SELECT
            schema_name,
            view_name,
            view_owner,
            view_type,
            size_bytes,
            pg_size_pretty(size_bytes) AS view_size,
            index_size_bytes,
            pg_size_pretty(index_size_bytes) AS index_size,
            row_count,
            COUNT(*) OVER() AS total_count,
            COUNT(*) FILTER (WHERE view_type = 'Материализованное') OVER() AS materialized_count,
            COUNT(*) FILTER (WHERE view_type = 'Обычное') OVER() AS ordinary_count,
            COALESCE(SUM(size_bytes) FILTER (WHERE view_type = 'Материализованное') OVER(), 0)::bigint AS materialized_size_bytes,
            is_locked
        FROM database_views
        ORDER BY {sort_column} {direction} NULLS LAST, schema_name ASC, view_name ASC
        LIMIT %s OFFSET %s;
    """


def functions_sql(*, direction, sort_column, where_sql):
    """Текст запроса для раздела «Данные»."""
    return f"""
        WITH database_functions AS (
            SELECT
                namespace.nspname AS schema_name,
                procedure.proname AS function_name,
                pg_catalog.pg_get_function_result(procedure.oid) AS return_type,
                pg_catalog.pg_get_function_arguments(procedure.oid) AS arguments
            FROM pg_catalog.pg_proc AS procedure
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = procedure.pronamespace
            WHERE namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
              AND namespace.nspname NOT LIKE 'pg_toast%%'
              {where_sql}
        )
        SELECT schema_name, function_name, return_type, arguments, COUNT(*) OVER() AS total_count
        FROM database_functions
        ORDER BY {sort_column} {direction}, schema_name ASC, function_name ASC, arguments ASC
        LIMIT %s OFFSET %s;
    """


def _not_external_sql(server):
    """Внешние таблицы и таблицы с внешними партициями в анализ распределения не попадают: подсчёт строк читал бы внешний источник."""
    if server.version_num >= 100000:
        # С версии 7 это отдельный вид отношения (relkind = 'f'), а pg_exttable обычной роли недоступна.
        external = "SELECT oid AS relid FROM pg_catalog.pg_class WHERE relkind = 'f'"
    else:
        external = "SELECT reloid AS relid FROM pg_catalog.pg_exttable"
    # Не pg_partition_tree(): она блокирует каждую партицию и ждала бы конца VACUUM FULL любой из них.
    return f"""table_class.oid NOT IN (
              WITH RECURSIVE external AS (
                  {external}
                  UNION
                  SELECT inherits.inhparent
                  FROM external
                  JOIN pg_catalog.pg_inherits AS inherits
                      ON inherits.inhrelid = external.relid
              )
              SELECT relid FROM external
          )"""


def distribution_tables_sql(server):
    """Таблицы Greenplum, для которых считается распределение строк; отдельные партиции — в конце списка."""
    return f"""
        WITH partitions AS ({partitions_sql(server)}
        )
        SELECT
            namespace.nspname AS schema_name,
            table_class.relname AS table_name,
            CASE
                WHEN partitions.relid IS NOT NULL THEN 'Партиция'
                WHEN table_class.oid IN (SELECT root_relid FROM partitions) THEN 'Партиционированная таблица'
                WHEN table_class.relkind = 'm' THEN 'Материализованное представление'
                ELSE 'Таблица'
            END AS object_type
        FROM pg_catalog.pg_class AS table_class
        JOIN pg_catalog.pg_namespace AS namespace
            ON namespace.oid = table_class.relnamespace
        LEFT JOIN partitions
            ON partitions.relid = table_class.oid
        WHERE table_class.relkind IN ('r', 'p', 'm')
          AND namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
          AND namespace.nspname NOT LIKE 'pg_toast%%'
          AND {_not_external_sql(server)}
        ORDER BY partitions.relid IS NOT NULL, namespace.nspname ASC, table_class.relname ASC;
    """


def temp_tables_ctes(server, *, where_sql=""):
    """CTE temp_tables: временные таблицы всех сессий с размерами."""
    return f"""
        WITH relations AS (
            SELECT
                table_class.oid AS relid,
                namespace.nspname AS schema_name,
                table_class.relname AS table_name,
                COALESCE(owner.rolname, '-') AS table_owner,
                CASE
                    WHEN namespace.nspname ~ '^pg_temp_[0-9]+$'
                    THEN 'backend ' || substring(namespace.nspname FROM '^pg_temp_([0-9]+)$')
                    ELSE '-'
                END AS session_label
            FROM pg_catalog.pg_class AS table_class
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = table_class.relnamespace
            LEFT JOIN pg_catalog.pg_roles AS owner
                ON owner.oid = table_class.relowner
            WHERE table_class.relkind IN ('r', 'p')
              AND (table_class.relpersistence = 't' OR namespace.nspname LIKE 'pg_temp_%%')
              AND namespace.nspname NOT LIKE 'pg_toast%%'
              {where_sql}
        ),
        sizes AS ({relation_sizes_sql(server, "relations", condition="class.relkind = 'r' AND class.relpersistence = 't'")}
        ),
        temp_tables AS (
            SELECT
                relations.schema_name,
                relations.table_name,
                relations.table_owner,
                COALESCE(sizes.total_bytes, 0)::bigint AS size_bytes,
                relations.session_label
            FROM relations
            LEFT JOIN sizes
                ON sizes.relid = relations.relid
        )"""


def temp_table_sizes_sql(server, *, direction, sort_column, where_sql):
    """Текст запроса для раздела «Данные»."""
    columns = "schema_name, table_name, table_owner, size_bytes, pg_size_pretty(size_bytes) AS table_size, session_label"
    return temp_tables_ctes(server, where_sql=where_sql) + _page_and_chart_sql("temp_tables", columns=columns, names="schema_name, table_name", direction=direction, sort_column=sort_column)


# Размеры TOAST считают сами сегменты: так верны и мёртвые версии, которых статистика координатора не знает.
_GREENPLUM_TOAST_SIZES_SQL = """
            SELECT
                segments.relid,
                segments.toast_bytes,
                segments.toast_index_bytes,
                segments.toast_total_bytes,
                segments.heap_bytes,
                segments.total_bytes,
                CASE WHEN policy.policytype = 'r' THEN segments.max_live ELSE segments.total_live END AS live_chunks,
                CASE WHEN policy.policytype = 'r' THEN segments.max_dead ELSE segments.total_dead END AS dead_chunks
            FROM (
                SELECT
                    relid,
                    SUM(toast_bytes)::bigint AS toast_bytes,
                    SUM(toast_index_bytes)::bigint AS toast_index_bytes,
                    SUM(toast_total_bytes)::bigint AS toast_total_bytes,
                    SUM(heap_bytes)::bigint AS heap_bytes,
                    SUM(total_bytes)::bigint AS total_bytes,
                    SUM(live) AS total_live,
                    SUM(dead) AS total_dead,
                    MAX(live) AS max_live,
                    MAX(dead) AS max_dead
                FROM (
                    -- О вложенном запросе и random() см. _GREENPLUM_TABLE_STATS_SQL.
                    SELECT
                        class.oid AS relid,
                        pg_relation_size(class.reltoastrelid) AS toast_bytes,
                        pg_indexes_size(class.reltoastrelid) AS toast_index_bytes,
                        pg_total_relation_size(class.reltoastrelid) AS toast_total_bytes,
                        pg_relation_size(class.oid) AS heap_bytes,
                        pg_total_relation_size(class.oid) AS total_bytes,
                        pg_stat_get_live_tuples(class.reltoastrelid) AS live,
                        pg_stat_get_dead_tuples(class.reltoastrelid) AS dead,
                        random() AS keep_on_segment
                    FROM gp_dist_random('pg_catalog.pg_class') AS class
                    WHERE class.oid >= 16384 AND class.relkind IN ('r', 'm') AND class.reltoastrelid <> 0{skip_locked}
                ) AS measured
                GROUP BY relid
            ) AS segments
            LEFT JOIN pg_catalog.gp_distribution_policy AS policy
                ON policy.localoid = segments.relid"""

_TOAST_SIZES_SQL = """
            SELECT
                relations.relid,
                pg_relation_size(relations.toast_relid) AS toast_bytes,
                pg_indexes_size(relations.toast_relid) AS toast_index_bytes,
                pg_total_relation_size(relations.toast_relid) AS toast_total_bytes,
                pg_relation_size(relations.relid) AS heap_bytes,
                pg_total_relation_size(relations.relid) AS total_bytes,
                pg_stat_get_live_tuples(relations.toast_relid) AS live_chunks,
                pg_stat_get_dead_tuples(relations.toast_relid) AS dead_chunks
            FROM relations"""


def toast_tables_sql(server, *, direction, sort_column, where_sql):
    """Текст запроса для раздела «Данные». Заблокированных таблиц в списке нет: размер их TOAST узнать нельзя."""
    locked = ", ".join(str(relid) for relid in server.locked_relations)
    sizes_sql = _GREENPLUM_TOAST_SIZES_SQL.format(skip_locked=f" AND class.oid NOT IN ({locked})" if locked else "") if server.is_greenplum else _TOAST_SIZES_SQL
    return f"""
        WITH relations AS (
            SELECT
                parent.oid AS relid,
                toast.oid AS toast_relid,
                parent_namespace.nspname AS schema_name,
                parent.relname AS table_name,
                toast.relname AS toast_table_name
            FROM pg_catalog.pg_class AS parent
            JOIN pg_catalog.pg_namespace AS parent_namespace
                ON parent_namespace.oid = parent.relnamespace
            JOIN pg_catalog.pg_class AS toast
                ON toast.oid = parent.reltoastrelid
            WHERE parent.relkind IN ('r', 'm')
              AND parent.reltoastrelid <> 0
              AND parent_namespace.nspname NOT IN {EXCLUDED_SYSTEM_SCHEMAS_SQL}
              AND parent_namespace.nspname NOT LIKE 'pg_toast%%'
              AND parent_namespace.nspname NOT LIKE 'pg_temp_%%'
              {f"AND parent.oid NOT IN ({locked})" if locked else ""}
              {where_sql}
        ),
        sizes AS ({sizes_sql}
        ),
        toast_tables AS (
            SELECT relations.schema_name, relations.table_name, relations.toast_table_name, sizes.*
            FROM relations
            JOIN sizes
                ON sizes.relid = relations.relid
            WHERE sizes.toast_bytes > 0
        )
        SELECT
            schema_name,
            table_name,
            toast_table_name,
            toast_bytes,
            toast_index_bytes,
            toast_total_bytes,
            pg_size_pretty(toast_total_bytes) AS toast_total_size,
            pg_size_pretty(heap_bytes) AS heap_size,
            heap_bytes,
            COALESCE(ROUND(100.0 * toast_total_bytes / NULLIF(total_bytes, 0), 1), 0)::float AS toast_share,
            live_chunks::bigint,
            dead_chunks::bigint,
            COUNT(*) OVER() AS total_count,
            SUM(toast_total_bytes) OVER()::bigint AS all_toast_bytes,
            pg_size_pretty(SUM(toast_total_bytes) OVER()::bigint) AS all_toast_size
        FROM toast_tables
        ORDER BY {sort_column} {direction}, schema_name ASC, table_name ASC
        LIMIT %s OFFSET %s;
    """


TEMP_TABLE_EXISTS_SQL = """
                    SELECT 1
                    FROM pg_catalog.pg_class AS table_class
                    JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = table_class.relnamespace
                    WHERE namespace.nspname = %s
                      AND table_class.relname = %s
                      AND table_class.relkind IN ('r', 'p')
                      AND (table_class.relpersistence = 't' OR namespace.nspname LIKE 'pg_temp_%%');
"""


def distribution_table_sql(server):
    """Проверка, что таблица есть и подходит для анализа; возвращает вид распределения."""
    return f"""
        SELECT policy.policytype
        FROM pg_catalog.pg_class AS table_class
        JOIN pg_catalog.pg_namespace AS namespace
            ON namespace.oid = table_class.relnamespace
        LEFT JOIN pg_catalog.gp_distribution_policy AS policy
            ON policy.localoid = table_class.oid
        WHERE namespace.nspname = %s
          AND table_class.relname = %s
          AND table_class.relkind IN ('r', 'p', 'm')
          AND {_not_external_sql(server)}
        LIMIT 1;
    """


# Сама таблица или все её партиции с данными (в том числе партиции партиции) и число строк в них по последнему ANALYZE.
DISTRIBUTION_LEAVES_SQL = """
        WITH RECURSIVE tree AS (
            SELECT table_class.oid AS relid
            FROM pg_catalog.pg_class AS table_class
            JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = table_class.relnamespace
            WHERE namespace.nspname = %s AND table_class.relname = %s
            UNION ALL
            SELECT inherits.inhrelid
            FROM tree
            JOIN pg_catalog.pg_inherits AS inherits
                ON inherits.inhparent = tree.relid
        )
        SELECT class.oid::bigint, class.reltuples::bigint
        FROM tree
        JOIN pg_catalog.pg_class AS class
            ON class.oid = tree.relid
        WHERE class.relkind IN ('r', 'm');
"""


# По каждому сегменту: размер, строки проанализированных партиций (делятся по размеру), размер непроанализированных.
# О вложенном запросе и random() см. queries/common.py.
SEGMENT_ESTIMATES_SQL = """
        WITH leaves AS (
            SELECT relid, row_count FROM unnest(%s::oid[], %s::bigint[]) AS leaf(relid, row_count)
        ),
        measured AS (
            SELECT segment_id, relid, SUM(size_bytes) AS size_bytes
            FROM (
                SELECT class.gp_segment_id AS segment_id, class.oid AS relid, pg_relation_size(class.oid) AS size_bytes, random() AS keep_on_segment
                FROM gp_dist_random('pg_catalog.pg_class') AS class
                WHERE class.oid = ANY(%s::oid[])
            ) AS copies
            GROUP BY segment_id, relid
        ),
        totals AS (SELECT relid, SUM(size_bytes) AS total_bytes FROM measured GROUP BY relid)
        SELECT
            measured.segment_id,
            SUM(measured.size_bytes)::bigint,
            COALESCE(SUM(CASE WHEN leaves.row_count > 0 AND totals.total_bytes > 0 THEN leaves.row_count * measured.size_bytes / totals.total_bytes END), 0)::float,
            COALESCE(SUM(CASE WHEN leaves.row_count <= 0 THEN measured.size_bytes END), 0)::bigint
        FROM measured
        JOIN leaves
            ON leaves.relid = measured.relid
        JOIN totals
            ON totals.relid = measured.relid
        GROUP BY measured.segment_id;
"""


PRIMARY_SEGMENTS_SQL = "SELECT content FROM pg_catalog.gp_segment_configuration WHERE role = 'p' AND content >= 0 ORDER BY content"


def table_row_count_sql(schema_name, table_name):
    """Число строк реплицированной таблицы: колонки gp_segment_id у неё нет."""
    return sql.SQL("SELECT COUNT(*)::bigint FROM {}.{}").format(sql.Identifier(schema_name), sql.Identifier(table_name))


def segment_distribution_sql(schema_name, table_name):
    """Количество строк таблицы по сегментам Greenplum (идентификаторы экранируются psycopg2.sql)."""
    return sql.SQL("""
        SELECT gp_segment_id::int AS segment_id, COUNT(*)::bigint AS row_count
        FROM {}.{}
        GROUP BY gp_segment_id
        ORDER BY gp_segment_id ASC;
    """).format(sql.Identifier(schema_name), sql.Identifier(table_name))


SCHEMA_SEARCH_COLUMNS = ("namespace.nspname",)
TABLE_SEARCH_COLUMNS = ("namespace.nspname", "table_class.relname", "(namespace.nspname || '.' || table_class.relname)")
VIEW_SEARCH_COLUMNS = ("namespace.nspname", "view_class.relname", "(namespace.nspname || '.' || view_class.relname)")
FUNCTION_SEARCH_COLUMNS = ("namespace.nspname", "procedure.proname", "pg_catalog.pg_get_function_result(procedure.oid)", "pg_catalog.pg_get_function_arguments(procedure.oid)")
TOAST_TABLE_SEARCH_COLUMNS = ("parent_namespace.nspname", "parent.relname", "toast.relname", "(parent_namespace.nspname || '.' || parent.relname)")
TEMP_TABLE_SEARCH_COLUMNS = ("namespace.nspname", "table_class.relname", "(namespace.nspname || '.' || table_class.relname)")
