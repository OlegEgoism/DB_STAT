import re
import time
from unittest import mock

import psycopg2
from django.test import override_settings

from db_statistics.models import MaintenanceJob
from db_statistics.queries import maintenance_sql
from db_statistics.tests.pg_base import SCHEMA, PostgresTestCase
from db_statistics.views import pool
from db_statistics.views.maintenance import _run_maintenance_operation


class ConnectionPoolerIntegrationTests(PostgresTestCase):
    """PgBouncer отвергает таймауты в параметрах подключения: приложение подключается без них и задаёт их в транзакции."""

    def setUp(self):
        super().setUp()
        connect = self.connect = psycopg2.connect
        self.attempts = []

        def connect_like_pgbouncer(*args, **kwargs):
            self.attempts.append("options" in kwargs)
            if "options" in kwargs:
                raise psycopg2.OperationalError("FATAL:  unsupported startup parameter in options: lock_timeout")
            return connect(*args, **kwargs)

        patcher = mock.patch("psycopg2.connect", connect_like_pgbouncer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _timeouts(self, **options):
        return pool._fetch_db_rows(self.connection, "SELECT current_setting('statement_timeout'), current_setting('lock_timeout')", **options)[0]

    def test_limits_apply_inside_the_transaction_and_do_not_stay_in_the_session(self):
        self.assertEqual(self._timeouts(), ("15s", "3s"))
        self.assertEqual(self._timeouts(background=True), ("10min", "30s"))
        self.assertEqual(self._timeouts(), ("15s", "3s"))

        with pool._open_database_connection(self.connection) as connection:
            connection.commit()
            with connection.cursor() as cursor:
                cursor.execute("SHOW statement_timeout")
                self.assertNotIn(cursor.fetchone()[0], ("15s", "10min"))
        self.assertEqual(self.attempts, [True, False])

    def test_tabs_and_connection_check_work(self):
        self.assertEqual(self.post_json("/tables/sizes/", {"search": f"{SCHEMA}."}).status_code, 200)
        self.assertEqual(self.post_json("/connections/test/").status_code, 200)

    def test_silently_dropped_limits_are_noticed(self):
        # ignore_startup_parameters = options: PgBouncer принимает соединение, но таймауты не передаёт.
        connect = self.connect
        with mock.patch("psycopg2.connect", lambda *args, **kwargs: connect(*args, **{name: value for name, value in kwargs.items() if name != "options"})):
            self.assertEqual(self._timeouts(), ("15s", "3s"))
            self.assertEqual(self._timeouts(background=True), ("10min", "30s"))

    @override_settings(DB_BACKGROUND_STATEMENT_TIMEOUT_MS=500, DB_CLIENT_TIMEOUT_MARGIN_SECONDS=0.5)
    def test_overdue_maintenance_is_stopped_and_does_not_pause_the_server(self):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name=SCHEMA, table_name="orders")
        with mock.patch.object(maintenance_sql, "operation_statement", return_value="SELECT pg_sleep(30)"):
            _run_maintenance_operation(str(job.pk))

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertEqual(self._timeouts(), ("15s", "3s"))
        query = "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s"
        deadline = time.monotonic() + 10
        while pool._fetch_db_rows(self.connection, query, [f"db-stat-job-{job.pk}"])[0][0] and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(pool._fetch_db_rows(self.connection, query, [f"db-stat-job-{job.pk}"]), [(0,)])

    def test_failed_check_of_a_new_connection_does_not_take_a_pool_slot(self):
        self._timeouts()
        target = pool._get_connection_pool(self.connection, True)
        with mock.patch("psycopg2.connect", self.connect), mock.patch.object(pool, "_are_startup_timeouts_set", side_effect=psycopg2.OperationalError("обрыв")):
            target._kwargs["options"] = "-c lock_timeout=1"
            with pool._open_database_connection(self.connection), self.assertRaisesRegex(psycopg2.OperationalError, "обрыв"):
                self._timeouts()
        self.assertEqual((target._used, target._rused), ({}, {}))

    def test_other_refusals_are_not_retried(self):
        with mock.patch("psycopg2.connect", side_effect=psycopg2.OperationalError("FATAL: password authentication failed")) as connect:
            with self.assertRaisesRegex(psycopg2.OperationalError, re.escape("password authentication failed")):
                self._timeouts()
        self.assertEqual(connect.call_count, 1)
