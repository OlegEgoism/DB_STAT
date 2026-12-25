import threading
import time

import psycopg2
from django.conf import settings
from psycopg2.extras import LogicalReplicationConnection

from db_statistics.models import DBAudit, DBUser
from db_statistics.tests.pg_base import SCHEMA, PostgresTestCase


class BackendControlIntegrationTests(PostgresTestCase):
    """Отмена запроса, завершение сессии и список простаивающих транзакций."""

    def setUp(self):
        super().setUp()
        DBUser.objects.filter(pk=self.user.pk).update(role=settings.ADMIN_ROLE)
        self.victim = self._target_connection()
        self.addCleanup(self.victim.close)

    def _pids(self, path, key):
        return {item["pid"]: item for item in self.post_json(path).json()[key]}

    def _stop(self, path, pid, token="устаревший"):
        return self.post_json(path, {"pid": pid, "token": token})

    def _run_in_background(self, query):
        """Запускает запрос в сессии victim и ждёт, пока он появится в «Активных запросах»."""
        errors = []

        def run():
            try:
                with self.victim.cursor() as cursor:
                    cursor.execute(query)
            except psycopg2.Error as exc:
                errors.append(exc.pgcode)

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 5
        while self.victim.info.backend_pid not in self._pids("/queries/active/", "queries"):
            self.assertLess(time.monotonic(), deadline, "запрос не появился в списке активных")
            time.sleep(0.05)
        return thread, errors

    def test_cancel_stops_the_query_and_keeps_the_session(self):
        thread, errors = self._run_in_background("SELECT pg_sleep(20)")

        response = self._stop("/queries/cancel/", self.victim.info.backend_pid, self._pids("/queries/active/", "queries")[self.victim.info.backend_pid]["token"])
        thread.join(5)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(errors, ["57014"])
        with self.victim.cursor() as cursor:
            cursor.execute("SELECT 1")
            self.assertEqual(cursor.fetchone(), (1,))
        self.assertTrue(DBAudit.objects.filter(action_type="query_cancel", username=self.user.login).exists())

    def test_cancel_of_idle_session_is_not_found(self):
        self.assertEqual(self._stop("/queries/cancel/", self.victim.info.backend_pid).status_code, 404)

    def test_cancel_is_for_administrators_only(self):
        DBUser.objects.filter(pk=self.user.pk).update(role="Аналитик")

        self.assertEqual(self._stop("/queries/cancel/", self.victim.info.backend_pid).status_code, 403)

    def test_button_of_an_outdated_row_does_not_touch_new_work(self):
        pid = self.victim.info.backend_pid
        self.victim.autocommit = False
        with self.victim.cursor() as cursor:
            cursor.execute("SELECT 1")
        old_transaction = self._pids("/transactions/idle/", "transactions")[pid]["token"]
        self.victim.commit()
        self.assertEqual(self._stop("/transactions/terminate/", pid, old_transaction).status_code, 404)

        self.victim.autocommit = True
        thread, _errors = self._run_in_background("SELECT pg_sleep(0.7)")
        old_query = self._pids("/queries/active/", "queries")[pid]["token"]
        thread.join(5)
        thread, errors = self._run_in_background("SELECT pg_sleep(1.5)")
        for path in ("/queries/cancel/", "/queries/terminate/"):
            self.assertEqual(self._stop(path, pid, old_query).status_code, 404)
        thread.join(5)
        self.assertEqual(errors, [])

    def test_request_without_token_is_rejected(self):
        self.assertEqual(self.post_json("/sessions/terminate/", {"pid": self.victim.info.backend_pid}).status_code, 400)

    def test_session_is_terminated_by_its_row(self):
        pid = self.victim.info.backend_pid
        token = self._pids("/sessions/active/", "sessions")[pid]["token"]
        with self.victim.cursor() as cursor:
            cursor.execute("SELECT 2")

        self.assertEqual(self._stop("/sessions/terminate/", pid, token).status_code, 200)

    def test_service_processes_are_not_counted_as_users(self):
        with self.victim.cursor() as cursor:
            cursor.execute("SELECT count(DISTINCT usename), count(DISTINCT COALESCE(client_addr::text, 'local')) FROM pg_stat_activity WHERE datname IS NOT NULL")
            expected = cursor.fetchone()

        summary = self.post_json("/sessions/active/").json()["summary"]

        self.assertEqual((summary["users"], summary["clients"]), expected)

    def test_transaction_aborted_by_error_is_listed(self):
        self.victim.autocommit = False
        with self.victim.cursor() as cursor, self.assertRaises(psycopg2.Error):
            cursor.execute(f"SELECT no_such_column FROM {SCHEMA}.orders")

        transactions = self._pids("/transactions/idle/", "transactions")
        summary = self.post_json("/sessions/active/").json()["summary"]

        self.assertEqual(transactions[self.victim.info.backend_pid]["state"], "idle in transaction (aborted)")
        self.assertGreaterEqual(summary["idle_in_transaction"], 1)

    def test_server_processes_cannot_be_terminated(self):
        with self.victim.cursor() as cursor:
            cursor.execute("SELECT pid FROM pg_stat_activity WHERE datid IS NULL UNION SELECT pid FROM pg_stat_replication")
            service_pids = [row[0] for row in cursor.fetchall()]
        if not service_pids:
            self.skipTest("сервер не показывает служебные процессы")

        sessions = self._pids("/sessions/active/", "sessions")

        self.assertTrue(sessions[self.victim.info.backend_pid]["can_terminate"])
        for pid in service_pids:
            self.assertFalse(sessions.get(pid, {"can_terminate": False})["can_terminate"])
            self.assertEqual(self._stop("/sessions/terminate/", pid, sessions.get(pid, {}).get("token", "нет")).status_code, 404)

    def test_replication_is_not_an_active_query(self):
        if self.victim.server_version < 100000:
            self.skipTest("до PostgreSQL 10 соединение репликации не выполняет SQL")
        try:
            walsender = psycopg2.connect(host=self.target["host"], port=self.target["port"], user=self.target["user"], password=self.target["password"], dbname=self.target["database"], connect_timeout=10, connection_factory=LogicalReplicationConnection)
        except psycopg2.OperationalError as exc:
            self.skipTest(f"сервер не принимает соединения репликации: {exc}")
        self.addCleanup(walsender.close)
        pid = walsender.info.backend_pid
        cursor = walsender.cursor()

        def sleep():
            try:
                cursor.execute("SELECT pg_sleep(3)")
            except psycopg2.Error:
                pass  # соединение закрывает сам тест

        thread = threading.Thread(target=sleep, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while self._pids("/sessions/active/", "sessions").get(pid, {}).get("state") != "active":
            self.assertLess(time.monotonic(), deadline, "процесс репликации не стал активным")
            time.sleep(0.05)

        self.assertNotIn(pid, self._pids("/queries/active/", "queries"))
        self.assertEqual(self._stop("/queries/terminate/", pid).status_code, 404)
        thread.join(5)
