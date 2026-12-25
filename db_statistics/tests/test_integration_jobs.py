import json
import threading
import time
from contextlib import closing
from unittest import mock

import psycopg2
from django.conf import settings
from django.test import override_settings

from db_statistics.models import DBConnection, DBUser, MaintenanceJob
from db_statistics.tests.pg_base import PASSWORD, SCHEMA, PostgresTestCase
from db_statistics.views import pool
from db_statistics.views.maintenance import _run_maintenance_operation, _stop_previous_run
from db_statistics.views.pool import _close_connection_pools_for, _fetch_db_row, _get_connection_pool, _open_database_connection


class ForeignTableRightsTests(PostgresTestCase):
    """VACUUM чужой таблицы сервер молча пропускает — задача не должна считаться успешной."""

    ROLE = "dbstat_it_guest"

    @classmethod
    def _seed_target(cls):
        super()._seed_target()
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP ROLE IF EXISTS {cls.ROLE}")
            cursor.execute(f"CREATE ROLE {cls.ROLE} LOGIN PASSWORD 'guest-password'")
            cursor.execute(f"GRANT USAGE, CREATE ON SCHEMA {SCHEMA} TO {cls.ROLE}")
            cursor.execute(f"CREATE TABLE {SCHEMA}.guest_table (id int)")
            cursor.execute(f"ALTER TABLE {SCHEMA}.guest_table OWNER TO {cls.ROLE}")

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP ROLE IF EXISTS {cls.ROLE}")

    def setUp(self):
        super().setUp()
        self.guest = self._make_connection(name="guest", password="guest-password")
        DBConnection.objects.filter(pk=self.guest.pk).update(username=self.ROLE)
        self.user.connections.add(self.guest)
        self.addCleanup(_close_connection_pools_for, self.guest.pk)

    def _run(self, operation, table):
        job = MaintenanceJob.objects.create(connection=self.guest, operation=operation, schema_name=SCHEMA, table_name=table)
        _run_maintenance_operation(str(job.pk))
        job.refresh_from_db()
        return job

    def test_table_of_another_owner_is_reported_as_failure(self):
        for operation in ("vacuum", "vacuum_full", "analyze"):
            job = self._run(operation, "orders")
            self.assertEqual(job.status, "failed", operation)
            self.assertIn("Нет прав", job.message)

    def test_partition_of_another_owner_is_reported_as_failure(self):
        if self.target["db_type"] in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
            self.skipTest("правило то же, синтаксис партиций другой")
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            if connection.server_version < 100000:
                self.skipTest("партиции появились в PostgreSQL 10")
            cursor.execute(f"CREATE TABLE {SCHEMA}.shared (id int) PARTITION BY RANGE (id)")
            cursor.execute(f"CREATE TABLE {SCHEMA}.shared_1 PARTITION OF {SCHEMA}.shared FOR VALUES FROM (0) TO (10)")
            cursor.execute(f"ALTER TABLE ONLY {SCHEMA}.shared OWNER TO {self.ROLE}")

        self.assertEqual(self._run("vacuum", "shared").status, "failed")

    def test_own_table_is_maintained(self):
        self.assertEqual(self._run("vacuum", "guest_table").status, "completed")

    def test_hidden_queries_are_counted(self):
        with closing(self._target_connection()) as other, other.cursor() as cursor:
            cursor.execute("SELECT 1")
            for path in ("/queries/active/", "/sessions/active/", "/transactions/idle/", "/locks/blocking/"):
                self.assertGreater(self.post_json(path, connection=self.guest).json()["hidden_sessions"], 0, path)
                self.assertEqual(self.post_json(path).json()["hidden_sessions"], 0, path)


class JobAndPoolIntegrationTests(PostgresTestCase):
    def _run_vacuum(self, table):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name=SCHEMA, table_name=table)
        _run_maintenance_operation(str(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        return job.message

    def test_reason_of_failure_is_shown(self):
        self.assertIn("Такой таблицы больше нет", self._run_vacuum("no_such_table"))

        with closing(self._target_connection()) as holder, holder.cursor() as cursor:
            cursor.execute(f"BEGIN; LOCK TABLE {SCHEMA}.orders IN ACCESS EXCLUSIVE MODE")
            with override_settings(DB_BACKGROUND_LOCK_TIMEOUT_MS=300):
                self.assertIn("Таблица занята другой операцией", self._run_vacuum("orders"))
            with override_settings(DB_BACKGROUND_LOCK_TIMEOUT_MS=0, DB_BACKGROUND_STATEMENT_TIMEOUT_MS=600):
                self.assertIn("Превышен предел времени", self._run_vacuum("orders"))

    def test_overview_shows_timeouts_of_the_server(self):
        settings_by_key = {item["key"]: item["value"] for item in self.post_json("/databases/overview/").json()["basic_settings"]}

        self.assertEqual((settings_by_key["statement_timeout"], settings_by_key["lock_timeout"]), ("0", "0"))

    def test_result_shows_statistics_after_vacuum(self):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f"CREATE TABLE {SCHEMA}.bloated AS SELECT g AS id FROM generate_series(1, 5000) g")
            cursor.execute(f"DELETE FROM {SCHEMA}.bloated WHERE id <= 2000")
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name=SCHEMA, table_name="bloated")

        _run_maintenance_operation(str(job.pk))

        job.refresh_from_db()
        self.assertEqual(job.status, "completed", job.message)
        # None допустим: сервер не успел обновить счётчики. Недопустимы цифры до операции.
        if job.statistics:
            self.assertIsNotNone(job.statistics["last_analyze"])
            self.assertEqual(job.statistics["dead_rows"], 0)
            self.assertAlmostEqual(job.statistics["live_rows"], 3000, delta=150)

    def test_previous_run_of_the_job_is_terminated(self):
        previous = self._target_connection()
        self.addCleanup(previous.close)
        errors = []

        def run():
            try:
                with previous.cursor() as cursor:
                    cursor.execute("SET application_name = 'db-stat-job-abc'")
                    cursor.execute("SELECT pg_sleep(30)")
            except psycopg2.Error as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.7)
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            _stop_previous_run(cursor, "abc")
            cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = 'db-stat-job-abc'")
            self.assertEqual(cursor.fetchone()[0], 1)
        thread.join(5)
        self.assertEqual(len(errors), 1)

    def test_changing_or_deleting_connection_does_not_touch_running_query(self):
        for action in ("edit", "delete"):
            with self.subTest(action), _open_database_connection(self.connection) as busy:
                started = time.monotonic()
                if action == "edit":
                    self.connection.password = ""
                    with mock.patch.object(DBConnection, "get_password", return_value=self.target["password"]), mock.patch.object(pool, "_pool_key", side_effect=lambda connection, ssl: (connection.pk, "new")):
                        _get_connection_pool(self.connection, True)
                else:
                    _close_connection_pools_for(self.connection.pk)
                self.assertLess(time.monotonic() - started, 2)
                with busy.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    self.assertEqual(cursor.fetchone(), (1,))
            self.assertTrue(busy.closed)
            _close_connection_pools_for(self.connection.pk)
            self.connection.refresh_from_db()

    def test_session_closed_by_server_is_replaced(self):
        pid = _fetch_db_row(self.connection, "SELECT pg_backend_pid()")[0]
        with closing(self._target_connection()) as admin, admin.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s)", [pid])
        time.sleep(0.5)

        self.assertNotEqual(_fetch_db_row(self.connection, "SELECT pg_backend_pid()")[0], pid)

    def test_silent_idle_connection_is_replaced(self):
        pid = _fetch_db_row(self.connection, "SELECT pg_backend_pid()")[0]
        with mock.patch.object(pool, "IDLE_SECONDS_BEFORE_CHECK", 0):
            self.assertEqual(_fetch_db_row(self.connection, "SELECT pg_backend_pid()")[0], pid)
            with mock.patch.object(pool, "IDLE_CHECK_TIMEOUT_SECONDS", 0):
                # Быстрый сервер иногда успевает ответить и на нулевое ожидание, поэтому попыток несколько.
                pids = [_fetch_db_row(self.connection, "SELECT pg_backend_pid()")[0] for _ in range(20)]
                self.assertNotEqual(set(pids), {pid})


class SharedJobsTests(PostgresTestCase):
    """Администраторы видят операции друг друга, не запускают их дважды и могут отменить."""

    def setUp(self):
        super().setUp()
        self.colleague = DBUser.objects.create_user("it_colleague", "colleague@example.com", PASSWORD, role=settings.ADMIN_ROLE)
        self.colleague.connections.add(self.connection)
        DBUser.objects.filter(pk=self.user.pk).update(role=settings.ADMIN_ROLE)

    def _start(self, operation="vacuum"):
        with mock.patch("db_statistics.views.administration._submit_maintenance_job"):
            return self.post_json("/maintenance/operation/", {"schema_name": SCHEMA, "table_name": "orders", "operation": operation})

    def test_job_is_shared_and_not_started_twice(self):
        job_id = self._start().json()["job"]["id"]
        self.client.logout()
        self._login("it_colleague")

        repeated = self._start()
        self.assertEqual(repeated.status_code, 409)
        self.assertIn(self.user.login, repeated.json()["message"])
        self.assertEqual(self._start("analyze").status_code, 202)
        jobs = {job["id"]: job["is_own"] for job in self.post_json("/maintenance/jobs/").json()["jobs"]}
        self.assertIs(jobs[job_id], False)

        self.assertEqual(self.post_json("/maintenance/cancel/", {"job_id": job_id}).status_code, 200)
        self.assertEqual(MaintenanceJob.objects.get(pk=job_id).status, "failed")
        self.assertEqual(self.post_json("/maintenance/cancel/", {"job_id": job_id}).status_code, 409)

    def test_analyst_sees_and_cancels_only_own_jobs(self):
        job_id = self._start().json()["job"]["id"]
        DBUser.objects.filter(pk=self.colleague.pk).update(role="Аналитик")
        self.client.logout()
        self._login("it_colleague")

        self.assertEqual(self.post_json("/maintenance/jobs/").json()["jobs"], [])
        self.assertEqual(self.post_json("/maintenance/cancel/", {"job_id": job_id}).status_code, 404)

    def test_running_operation_is_cancelled_on_the_server(self):
        job_id = self._start("explain_analyze").json()["job"]["id"]
        MaintenanceJob.objects.filter(pk=job_id).update(status="running")
        session = self._target_connection()
        self.addCleanup(session.close)
        errors = []

        def run():
            try:
                with session.cursor() as cursor:
                    cursor.execute(f"SET application_name = 'db-stat-job-{job_id}'")
                    cursor.execute("SELECT pg_sleep(20)")
            except psycopg2.Error as exc:
                errors.append(exc.pgcode)

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5
        while self.post_json("/maintenance/cancel/", {"job_id": job_id}).status_code != 200:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        thread.join(5)
        self.assertEqual(errors, ["57014"])


class EncodingIntegrationTests(PostgresTestCase):
    """На одном сервере бывают базы в разных кодировках."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if cls.target["db_type"] in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
            super().tearDownClass()
            raise cls.skipTest(cls, "создание базы в Greenplum долгое, код общий с PostgreSQL")

    def _create_database(self, name, encoding):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE IF EXISTS {name}")
            cursor.execute(f"CREATE DATABASE {name} ENCODING '{encoding}' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0")
        self.addCleanup(self._drop_database, name)
        return psycopg2.connect(host=self.target["host"], port=self.target["port"], user=self.target["user"], password=self.target["password"], dbname=name)

    def _drop_database(self, name):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", [name])
            time.sleep(0.3)
            cursor.execute(f"DROP DATABASE IF EXISTS {name}")

    def test_query_in_another_encoding_does_not_break_activity_tabs(self):
        other = self._create_database("dbstat_it_win1251", "WIN1251")
        self.addCleanup(other.close)
        other.set_client_encoding("WIN1251")
        with other.cursor() as cursor:
            cursor.execute("SELECT 1 /* Привет, отчёт */")

        for path in ("/queries/active/", "/sessions/active/", "/transactions/idle/"):
            response = self.post_json(path)
            self.assertEqual(response.status_code, 200, path)
        self.assertIn("SELECT 1 /*", json.dumps(response.json(), ensure_ascii=False))

    def test_activity_opens_when_connected_database_is_not_utf8(self):
        with closing(self._target_connection()) as utf8, utf8.cursor() as cursor:
            cursor.execute("SELECT 1 /* Иван */")
            for name, encoding in (("dbstat_it_cp", "WIN1251"), ("dbstat_it_latin", "LATIN1")):
                other = self._create_database(name, encoding)
                self.addCleanup(other.close)
                other.set_client_encoding(encoding)
                if encoding == "WIN1251":
                    with other.cursor() as other_cursor:
                        other_cursor.execute('CREATE TABLE "Заказы" (id int)')
                    other.commit()
                connection = self._make_connection(name=name, password=self.target["password"])
                DBConnection.objects.filter(pk=connection.pk).update(database=name)
                self.user.connections.add(connection)
                self.addCleanup(_close_connection_pools_for, connection.pk)
                for path in ("/queries/active/", "/sessions/active/", "/transactions/idle/", "/databases/overview/", "/tables/sizes/", "/maintenance/stats/"):
                    self.assertEqual(self.post_json(path, connection=connection).status_code, 200, (encoding, path))
                # В LATIN1 допустим любой байт: сервер переводит чужой текст без ошибки, но с искажением.
                if encoding == "WIN1251":
                    self.assertIn("Иван", json.dumps(self.post_json("/sessions/active/", connection=connection).json(), ensure_ascii=False))
                    self.assertEqual([table["table_name"] for table in self.post_json("/tables/sizes/", connection=connection).json()["tables"]], ["Заказы"])

    def test_sql_ascii_database_opens(self):
        other = self._create_database("dbstat_it_ascii", "SQL_ASCII")
        self.addCleanup(other.close)
        other.set_client_encoding("UTF8")
        with other.cursor() as cursor:
            cursor.execute('CREATE TABLE "Заказы" (id int)')
        other.commit()
        connection = self._make_connection(name="ascii", password=self.target["password"])
        DBConnection.objects.filter(pk=connection.pk).update(database="dbstat_it_ascii")
        self.user.connections.add(connection)
        self.addCleanup(_close_connection_pools_for, connection.pk)

        for path in ("/databases/overview/", "/databases/schemas/", "/tables/sizes/", "/maintenance/stats/"):
            response = self.post_json(path, connection=connection)
            self.assertEqual(response.status_code, 200, path)
            if path == "/tables/sizes/":
                self.assertEqual([table["table_name"] for table in response.json()["tables"]], ["Заказы"])
