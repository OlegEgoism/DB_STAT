from contextlib import closing

from db_statistics.models import DBConnection, DBFavorite
from db_statistics.tests.pg_base import SCHEMA, PostgresTestCase
from db_statistics.views.pool import _fetch_db_row


class RowEstimateIntegrationTests(PostgresTestCase):
    """Число строк — оценка сервера: без статистики это «неизвестно», а не ноль."""

    @classmethod
    def _seed_target(cls):
        super()._seed_target()
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.never_analyzed (id int)")
            if cls.target["db_type"] in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
                cursor.execute("SET gp_autostats_mode = none")
            cursor.execute(f"INSERT INTO {SCHEMA}.never_analyzed SELECT g FROM generate_series(1, 700) g")
            cursor.execute(f"CREATE TABLE {SCHEMA}.never_filled (id int)")

    def _row_count(self, table):
        return self.post_json("/tables/sizes/", {"search": f"{SCHEMA}.{table}"}).json()["tables"][0]["row_count"]

    def test_filled_table_without_analyze_is_not_reported_as_empty(self):
        # Счётчики статистики сервер обновляет с задержкой: до этого число строк неизвестно, но не 0.
        # Автоанализ на сегментах Greengage заменяет точный счётчик оценкой по выборке.
        row_count = self._row_count("never_analyzed")
        self.assertTrue(row_count is None or 630 <= row_count <= 770, row_count)

    def test_empty_and_analyzed_tables_have_exact_count(self):
        self.assertEqual(self._row_count("never_filled"), 0)
        self.assertEqual(self._row_count("orders"), 25)

    def test_ordinary_view_has_no_row_count(self):
        views = {view["view_name"]: view for view in self.post_json("/views/list/", {"search": f"{SCHEMA}."}).json()["views"]}

        self.assertIsNone(views["v_orders"]["row_count"])


class SizeChartIntegrationTests(PostgresTestCase):
    """Страница и диаграмма приходят одним запросом: итоги не зависят от номера страницы."""

    def test_totals_match_the_whole_list(self):
        first = self.post_json("/tables/sizes/", {"search": f"{SCHEMA}.", "sort": "table_name", "direction": "asc"}).json()
        far = self.post_json("/tables/sizes/", {"search": f"{SCHEMA}.", "page": 50}).json()

        self.assertEqual([table["table_name"] for table in first["tables"]], ["documents", "orders", "small"])
        self.assertEqual(first["total_size_bytes"], sum(table["size_bytes"] for table in first["tables"]))
        self.assertEqual(first["chart"][0]["name"], f"{SCHEMA}.documents")
        self.assertEqual(far["tables"], [])
        for key in ("total_count", "total_size_bytes", "chart"):
            self.assertEqual(far[key], first[key])

    def test_empty_result_has_zero_totals(self):
        data = self.post_json("/tables/sizes/", {"search": "нет-такой-таблицы"}).json()

        self.assertEqual((data["tables"], data["chart"], data["total_count"], data["total_size_bytes"]), ([], [], 0, 0))


class PartitionedTableIntegrationTests(PostgresTestCase):
    """Партиционированная таблица — одна строка с суммой по партициям всех уровней."""

    @classmethod
    def _seed_target(cls):
        super()._seed_target()
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cls.version_num = connection.server_version
            if cls.target["db_type"] in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
                cursor.execute(f"""
                    CREATE TABLE {SCHEMA}.sales (id int, day int, region text) DISTRIBUTED BY (id)
                    PARTITION BY RANGE (day) SUBPARTITION BY LIST (region) SUBPARTITION TEMPLATE (SUBPARTITION eu VALUES ('eu'), SUBPARTITION us VALUES ('us'))
                    (START (0) END (3) EVERY (1))
                """)
            elif cls.version_num >= 100000:
                cursor.execute(f"CREATE TABLE {SCHEMA}.sales (id int, day int, region text) PARTITION BY RANGE (day)")
                for day in range(3):
                    cursor.execute(f"CREATE TABLE {SCHEMA}.sales_{day} PARTITION OF {SCHEMA}.sales FOR VALUES FROM ({day}) TO ({day + 1}) PARTITION BY LIST (region)")
                    for region in ("eu", "us"):
                        cursor.execute(f"CREATE TABLE {SCHEMA}.sales_{day}_{region} PARTITION OF {SCHEMA}.sales_{day} FOR VALUES IN ('{region}')")
            else:
                return
            cursor.execute(f"INSERT INTO {SCHEMA}.sales SELECT g, g % 3, CASE WHEN g % 2 = 0 THEN 'eu' ELSE 'us' END FROM generate_series(1, 6000) g")
            cursor.execute(f"ANALYZE {SCHEMA}.sales")

    def setUp(self):
        super().setUp()
        if self.target["db_type"] == DBConnection.POSTGRESQL and self.version_num < 100000:
            self.skipTest("партиции появились в PostgreSQL 10")

    def _tables(self, **payload):
        return self.post_json("/tables/sizes/", {"page_size": 50, **payload}).json()

    def _partitions(self):
        return self._tables(partitions_schema=SCHEMA, partitions_table="sales")["tables"]

    def test_partitioned_table_is_one_row_with_total_size(self):
        found = self._tables(search=f"{SCHEMA}.")
        rows = {table["table_name"]: table for table in found["tables"]}
        partitions = self._partitions()

        self.assertEqual(set(rows), {"orders", "documents", "small", "sales"})
        self.assertEqual((rows["sales"]["partition_count"], rows["sales"]["row_count"]), (6, 6000))
        self.assertEqual(rows["orders"]["partition_count"], 0)
        self.assertEqual(len(partitions), 6)
        # В Greenplum 6 у самой партиционированной таблицы есть свои пустые файлы.
        self.assertLessEqual(0, rows["sales"]["size_bytes"] - sum(item["size_bytes"] for item in partitions))
        self.assertLess(rows["sales"]["size_bytes"], 1.2 * sum(item["size_bytes"] for item in partitions))
        self.assertEqual(sum(item["row_count"] for item in partitions), 6000)

    def test_search_by_partition_name_finds_its_table(self):
        partition = self._partitions()[0]["table_name"]

        self.assertEqual([table["table_name"] for table in self._tables(search=partition)["tables"]], ["sales"])

    def test_favorites_show_exactly_what_was_starred(self):
        partition = self._partitions()[0]["table_name"]
        for table in ("sales", partition):
            DBFavorite.objects.create(user=self.user, connection=self.connection, object_type="table", object_key=f"{SCHEMA}\x1f{table}")

        rows = {table["table_name"]: table["row_count"] for table in self._tables(favorites_only=True)["tables"]}

        self.assertEqual(rows, {"sales": 6000, partition: 1000})

    def test_schema_counts_partitioned_table_once(self):
        schema = self.post_json("/databases/schemas/", {"search": SCHEMA}).json()["schemas"][0]

        # orders, documents, small, sales и материализованное представление.
        self.assertEqual(schema["table_count"], 5)
        self.assertGreaterEqual(schema["size_bytes"], self._tables(search=f"{SCHEMA}.")["total_size_bytes"])

    def test_total_size_matches_the_server(self):
        if self.target["db_type"] != DBConnection.POSTGRESQL:
            self.skipTest("в Greenplum сумма берётся с сегментов, функция координатора добавляет его пустые файлы")
        expected = _fetch_db_row(self.connection, "SELECT SUM(pg_total_relation_size(oid)) FROM pg_class WHERE relname LIKE 'sales%%' AND relkind = 'r'")[0]

        self.assertEqual(self._tables(search=f"{SCHEMA}.sales")["tables"][0]["size_bytes"], expected)


class ForeignPartitionIntegrationTests(PostgresTestCase):
    """Строки внешней партиции неизвестны: они не считаются нулём, а сама она есть в списке партиций."""

    @classmethod
    def _seed_target(cls):
        super()._seed_target()
        cls.is_supported = True
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cls.version_num = connection.server_version
            if connection.server_version >= 100000:
                cursor.execute("DROP FOREIGN DATA WRAPPER IF EXISTS dbstat_it_fdw CASCADE")
                cursor.execute("CREATE FOREIGN DATA WRAPPER dbstat_it_fdw")
                cursor.execute("CREATE SERVER dbstat_it_server FOREIGN DATA WRAPPER dbstat_it_fdw")
                cursor.execute(f"CREATE TABLE {SCHEMA}.mixed (id int, day int) PARTITION BY RANGE (day)")
                cursor.execute(f"CREATE TABLE {SCHEMA}.mixed_local PARTITION OF {SCHEMA}.mixed FOR VALUES FROM (0) TO (1)")
                cursor.execute(f"CREATE FOREIGN TABLE {SCHEMA}.mixed_remote PARTITION OF {SCHEMA}.mixed FOR VALUES FROM (1) TO (2) SERVER dbstat_it_server")
            elif cls.target["db_type"] in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
                cursor.execute(f"CREATE TABLE {SCHEMA}.mixed (id int, day int) DISTRIBUTED BY (id) PARTITION BY RANGE (day) (PARTITION local START (0) END (1), PARTITION remote START (1) END (2))")
                cursor.execute(f"CREATE EXTERNAL TABLE {SCHEMA}.mixed_source (id int, day int) LOCATION ('gpfdist://127.0.0.1:9/none.txt') FORMAT 'TEXT'")
                cursor.execute(f"ALTER TABLE {SCHEMA}.mixed EXCHANGE PARTITION remote WITH TABLE {SCHEMA}.mixed_source WITHOUT VALIDATION")
            else:
                cls.is_supported = False
                return
            local = "mixed_local" if connection.server_version >= 100000 else "mixed_1_prt_local"
            cursor.execute(f"INSERT INTO {SCHEMA}.{local} SELECT g, 0 FROM generate_series(1, 500) g")
            cursor.execute(f"ANALYZE {SCHEMA}.{local}")

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        if cls.target is not None:
            with cls._target_connection() as connection, connection.cursor() as cursor:
                cursor.execute("DROP FOREIGN DATA WRAPPER IF EXISTS dbstat_it_fdw CASCADE")

    def setUp(self):
        super().setUp()
        if not self.is_supported:
            self.skipTest("партиции появились в PostgreSQL 10")

    def test_unknown_rows_are_marked_and_the_partition_is_listed(self):
        table = next(item for item in self.post_json("/tables/sizes/", {"search": f"{SCHEMA}.mixed"}).json()["tables"] if item["table_name"] == "mixed")
        partitions = self.post_json("/tables/sizes/", {"partitions_schema": SCHEMA, "partitions_table": "mixed"}).json()["tables"]

        self.assertEqual((table["partition_count"], table["row_count"], table["is_row_count_partial"]), (2, 500, True))
        self.assertEqual(sorted((item["row_count"] for item in partitions), key=str), [500, None])

    def test_locked_external_partition_has_no_invented_size(self):
        remote = "mixed_remote" if self.version_num >= 100000 else "mixed_1_prt_remote"
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute("BEGIN")
            # LOCK TABLE принимает внешние таблицы не во всех версиях, а блокировка родителя распространяется на партиции.
            cursor.execute(f"LOCK TABLE {SCHEMA}.mixed IN ACCESS EXCLUSIVE MODE")
            tables = self.post_json("/tables/sizes/", {"partitions_schema": SCHEMA, "partitions_table": "mixed"}).json()["tables"]

        found = next(item for item in tables if item["table_name"] == remote)
        self.assertEqual((found["row_count"], found["size_bytes"], found["is_locked"]), (None, 0, True))

    def test_distribution_is_not_offered(self):
        if self.target["db_type"] not in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
            self.skipTest("распределение есть только у Greenplum/Greengage")
        tables = {table["table_name"] for table in self.post_json("/distribution/tables/").json()["tables"] if table["schema_name"] == SCHEMA}

        self.assertIn("orders", tables)
        self.assertNotIn("mixed", tables)
        self.assertEqual(self.post_json("/distribution/info/", {"schema_name": SCHEMA, "table_name": "mixed"}).status_code, 404)
