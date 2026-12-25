import time
import unittest
from contextlib import closing
from unittest import mock

from django.test import override_settings

from db_statistics.models import DBConnection
from db_statistics.queries import report_sql
from db_statistics.tests.pg_base import SCHEMA, PostgresTestCase
from db_statistics.views.maintenance import _run_maintenance_operation
from db_statistics.views.pool import _fetch_db_rows


class GreenplumIntegrationTests(PostgresTestCase):
    """Проверки кластера: запускаются только при PG_TEST_DB_TYPE=Greenplum или Greengage."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if cls.target["db_type"] not in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
            super().tearDownClass()
            raise unittest.SkipTest("целевая БД — не Greenplum/Greengage")

    @classmethod
    def _seed_target(cls):
        super()._seed_target()
        if cls.target["db_type"] not in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
            return
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.skewed (k int, v int) DISTRIBUTED BY (k)")
            cursor.execute(f"INSERT INTO {SCHEMA}.skewed SELECT 1, g FROM generate_series(1, 3000) g")
            cursor.execute(f"CREATE TABLE {SCHEMA}.even (k int) DISTRIBUTED BY (k)")
            cursor.execute(f"INSERT INTO {SCHEMA}.even SELECT g FROM generate_series(1, 30000) g")
            cursor.execute(f"CREATE TABLE {SCHEMA}.copies (k int) DISTRIBUTED REPLICATED")
            cursor.execute(f"INSERT INTO {SCHEMA}.copies SELECT g FROM generate_series(1, 500) g")
            cursor.execute(f"CREATE EXTERNAL TABLE {SCHEMA}.outside (k int) LOCATION ('gpfdist://127.0.0.1:9/none.txt') FORMAT 'TEXT'")
            cursor.execute(f"DELETE FROM {SCHEMA}.even WHERE k <= 10000")
            cursor.execute(f"DELETE FROM {SCHEMA}.copies WHERE k <= 100")
            cursor.execute(f"DELETE FROM {SCHEMA}.documents WHERE id <= 10")

    def _execute(self, statement):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(statement)

    def _distribution(self, table):
        return self.post_json("/distribution/info/", {"schema_name": SCHEMA, "table_name": table})

    def test_all_rows_on_one_segment_is_high_skew(self):
        metrics = self._distribution("skewed").json()["metrics"]

        self.assertEqual((metrics["used_segments"], metrics["skew_ratio"], metrics["status"]), (1, None, "высокий"))
        self.assertGreater(metrics["total_segments"], 1)

    def test_even_table_is_normal(self):
        metrics = self._distribution("even").json()["metrics"]

        self.assertEqual((metrics["total_rows"], metrics["status"]), (20000, "норм."))

    def test_replicated_table_is_not_multiplied(self):
        data = self._distribution("copies").json()

        self.assertTrue(data["is_replicated"])
        self.assertEqual(data["metrics"]["total_rows"], 400)

    def test_external_table_is_not_offered_or_read(self):
        tables = {table["table_name"] for table in self.post_json("/distribution/tables/").json()["tables"] if table["schema_name"] == SCHEMA}

        self.assertIn("skewed", tables)
        self.assertNotIn("outside", tables)
        self.assertEqual(self._distribution("outside").status_code, 404)

    def test_maintenance_counts_dead_rows_on_segments(self):
        def rows(table):
            found = self.post_json("/maintenance/stats/", {"search": table}).json()["tables"]
            return next((item["live_rows"], item["dead_rows"]) for item in found if item["schema_name"] == SCHEMA and item["table_name"] == table)

        def is_close(table, live, dead):
            # Автоанализ на сегментах заменяет точные счётчики оценкой по выборке.
            found = rows(table)
            return abs(found[0] - live) <= live * 0.1 and abs(found[1] - dead) <= dead * 0.1

        for table, live, dead in (("even", 20000, 10000), ("copies", 400, 100)):
            # Сегменты обновляют счётчики с задержкой до нескольких секунд.
            deadline = time.monotonic() + 10
            while not is_close(table, live, dead):
                self.assertLess(time.monotonic(), deadline, f"статистика {table} не обновилась: {rows(table)}")
                time.sleep(0.5)

    def test_rows_loaded_into_append_only_table_after_analyze_are_counted(self):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.log (k int) WITH (appendonly=true) DISTRIBUTED BY (k)")
            cursor.execute(f"INSERT INTO {SCHEMA}.log SELECT g FROM generate_series(1, 100) g")
            cursor.execute(f"ANALYZE {SCHEMA}.log")
            cursor.execute(f"INSERT INTO {SCHEMA}.log SELECT g FROM generate_series(1, 9000) g")
        deadline = time.monotonic() + 10
        while True:
            found = self.post_json("/maintenance/stats/", {"search": "log"}).json()["tables"]
            live = next(item["live_rows"] for item in found if item["schema_name"] == SCHEMA and item["table_name"] == "log")
            if live > 8000 or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        self.assertGreater(live, 8000)

    def test_name_with_trailing_space(self):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f'CREATE TABLE {SCHEMA}."spaced " (k int) DISTRIBUTED BY (k)')
        self.assertEqual(self._distribution("spaced ").status_code, 200)

    def test_sizes_are_summed_over_all_segments(self):
        # Все строки каждой таблицы лежат на одном сегменте. Если функции размера вызываются не на своём сегменте,
        # часть таблиц получает утроенный размер, а часть — ноль. На равномерных таблицах такая ошибка не видна.
        names = [f"one_segment_{number}" for number in range(8)]
        # Соединение закрывается: последние счётчики строк сегмент отправляет при завершении сессии.
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            for name in names:
                cursor.execute(f"CREATE TABLE {SCHEMA}.{name} (k int, v text) DISTRIBUTED BY (k)")
                cursor.execute(f"ALTER TABLE {SCHEMA}.{name} ALTER COLUMN v SET STORAGE EXTERNAL")
                cursor.execute(f"INSERT INTO {SCHEMA}.{name} SELECT 1, repeat('x', 20000) FROM generate_series(1, 300) g")
            cursor.execute("SELECT relname, pg_table_size(oid) FROM pg_class WHERE relname LIKE 'one_segment_%'")
            expected = dict(cursor.fetchall())

        tables = {item["table_name"]: item for item in self.post_json("/tables/sizes/", {"search": "one_segment_", "page_size": 50}).json()["tables"]}
        toast = {item["table_name"]: item["toast_bytes"] for item in self.post_json("/toast-tables/sizes/", {"search": "one_segment_", "page_size": 50}).json()["toast_tables"]}

        self.assertEqual(set(tables), set(names))
        for name in names:
            # Функция координатора добавляет его собственные пустые файлы, не больше нескольких страниц.
            self.assertLess(abs(expected[name] - tables[name]["size_bytes"]), 200_000, name)
        self.assertEqual(len(set(toast.values())), 1, toast)
        self.assertEqual(set(toast), set(names))

        def live_rows():
            found = self.post_json("/maintenance/stats/", {"search": "one_segment_", "page_size": 50}).json()["tables"]
            return {item["table_name"]: item["live_rows"] for item in found}

        deadline = time.monotonic() + 10
        while live_rows() != dict.fromkeys(names, 300):
            self.assertLess(time.monotonic(), deadline, live_rows())
            time.sleep(0.5)

    def test_toast_dead_chunks_come_from_segments(self):
        # Координатор о мёртвых версиях TOAST ничего не знает и показывал бы ноль.
        deadline = time.monotonic() + 10
        while not (found := self.post_json("/toast-tables/sizes/", {"search": f"{SCHEMA}.documents"}).json()["toast_tables"]) or not found[0]["dead_chunks"]:
            self.assertLess(time.monotonic(), deadline, f"мёртвые версии TOAST не появились: {found}")
            time.sleep(0.5)

        self.assertGreater(found[0]["toast_share"], 50)

    def test_partitions_are_listed_after_tables_in_distribution(self):
        with self._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.by_day (id int, day int) DISTRIBUTED BY (id) PARTITION BY RANGE (day) (START (0) END (2) EVERY (1))")
        types = [table["object_type"] for table in self.post_json("/distribution/tables/").json()["tables"] if table["schema_name"] == SCHEMA]

        self.assertEqual(types.count("Партиционированная таблица"), 1)
        self.assertEqual(types[-2:], ["Партиция", "Партиция"])

    def test_locked_partition_does_not_break_the_distribution_list(self):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.locked_parts (k int, day int) DISTRIBUTED BY (k) PARTITION BY RANGE (day) (START (0) END (2) EVERY (1))")
            cursor.execute(f"BEGIN; LOCK TABLE {SCHEMA}.locked_parts_1_prt_1 IN ACCESS EXCLUSIVE MODE")
            response = self.post_json("/distribution/tables/")
            cursor.execute(f"COMMIT; DROP TABLE {SCHEMA}.locked_parts")

        self.assertEqual(response.status_code, 200)
        self.assertIn("locked_parts", {table["table_name"] for table in response.json()["tables"]})

    @override_settings(DISTRIBUTION_EXACT_COUNT_MAX_BYTES=0)
    def test_large_table_shows_estimate_and_is_counted_in_background(self):
        exact = {"skewed": None, "copies": None}
        with override_settings(DISTRIBUTION_EXACT_COUNT_MAX_BYTES=10**12):
            for table in exact:
                exact[table] = self._distribution(table).json()
        for table, expected in exact.items():
            with closing(self._target_connection()) as connection, connection.cursor() as cursor:
                cursor.execute(f"ANALYZE {SCHEMA}.{table}")
            estimate = self._distribution(table).json()
            self.assertTrue(estimate["is_estimate"])
            self.assertFalse(expected["is_estimate"])
            self.assertEqual(estimate["metrics"]["total_segments"], expected["metrics"]["total_segments"])
            self.assertAlmostEqual(estimate["metrics"]["total_rows"], expected["metrics"]["total_rows"], delta=expected["metrics"]["total_rows"] * 0.1)

        with mock.patch("db_statistics.views.administration._submit_maintenance_job", side_effect=lambda job_id: _run_maintenance_operation(str(job_id))):
            job = self.post_json("/distribution/count/", {"schema_name": SCHEMA, "table_name": "skewed"}).json()["job"]
        job = self.post_json("/distribution/count/", {"job_id": job["id"]}).json()["job"]

        self.assertEqual(job["status"], "completed", job["message"])
        self.assertEqual(job["statistics"]["segments"], exact["skewed"]["segments"])

    def test_estimate_of_partitioned_table(self):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.parted (id int, day int) DISTRIBUTED BY (id) PARTITION BY RANGE (day) (START (0) END (4) EVERY (1))")
            cursor.execute(f"INSERT INTO {SCHEMA}.parted SELECT g, g % 4 FROM generate_series(1, 40000) g")
        self.addCleanup(self._execute, f"DROP TABLE {SCHEMA}.parted")
        with override_settings(DISTRIBUTION_EXACT_COUNT_MAX_BYTES=0):
            data = self._distribution("parted").json()
            self.assertEqual((data.get("needs_count"), data["segments"]), (True, []))
            # Статистика есть только у одной партиции: остальные оцениваются по её плотности.
            self._execute(f"ANALYZE {SCHEMA}.parted_1_prt_1")
            for table, rows in (("parted", 40000), ("parted_1_prt_1", 10000)):
                data = self._distribution(table).json()
                self.assertTrue(data["is_estimate"])
                self.assertAlmostEqual(data["metrics"]["total_rows"], rows, delta=rows * 0.1)

    def test_reads_are_counted_on_segments(self):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.scanned (k int, v text) DISTRIBUTED BY (k)")
            cursor.execute(f"CREATE INDEX scanned_idx ON {SCHEMA}.scanned (k)")
            cursor.execute(f"INSERT INTO {SCHEMA}.scanned SELECT g, repeat('x', 100) FROM generate_series(1, 20000) g")
            cursor.execute(f"ANALYZE {SCHEMA}.scanned")
            for _ in range(7):
                cursor.execute(f"SELECT count(*) FROM {SCHEMA}.scanned")
            cursor.execute("SET enable_seqscan = off; SET optimizer = off")
            for key in range(30):
                cursor.execute(f"SELECT v FROM {SCHEMA}.scanned WHERE k = {key}")

        def report_row():
            rows = _fetch_db_rows(self.connection, report_sql.report_table_access_sql)
            return next(row for row in rows if row[1] == "scanned")

        # Сегменты обновляют счётчики с задержкой до нескольких секунд.
        deadline = time.monotonic() + 10
        while not (7 <= report_row()[2] <= 15 and report_row()[3] >= 5):
            self.assertLess(time.monotonic(), deadline, report_row())
            time.sleep(0.5)

    def test_database_counters_include_segments(self):
        summary = _fetch_db_rows(self.connection, report_sql.report_performance_summary_sql)[0]
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT SUM(blocks) FROM (SELECT pg_stat_get_db_blocks_fetched(oid) AS blocks, random() AS r FROM gp_dist_random('pg_database') WHERE datname = current_database()) AS segments")
            on_segments = cursor.fetchone()[0]

        self.assertGreater(summary[3] + summary[4], on_segments * 9 // 10)

    def test_segments_of_healthy_cluster(self):
        data = self.post_json("/segments/info/").json()

        self.assertEqual(data["health_level"], "ok", data["health"])
        self.assertTrue(all(item["is_synced"] is None for item in data["segments"] if item["segment"] < 0))
