import threading
import time

import psycopg2
from django.conf import settings

from db_statistics.models import DBUser
from db_statistics.tests.pg_base import SCHEMA, PostgresTestCase
from db_statistics.views.pool import _fetch_db_row


class BlockingLocksIntegrationTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self._sessions = []
        self._threads = []

    def tearDown(self):
        # Сначала снимаются блокировки, затем завершаются ожидающие запросы.
        for session in self._sessions:
            session.cancel()
        for thread in self._threads:
            thread.join(10)
        for session in self._sessions:
            session.close()
        super().tearDown()

    def _session(self):
        session = self._target_connection()
        self._sessions.append(session)
        return session

    def _hold(self, statement):
        """Выполняет запрос и оставляет транзакцию открытой вместе с её блокировками."""
        session = self._session()
        session.autocommit = False
        with session.cursor() as cursor:
            cursor.execute(statement)
        return session.get_backend_pid()

    def _wait(self, statement):
        """Запускает запрос, который встанет в ожидание блокировки, и дожидается этого ожидания."""
        session = self._session()

        def run():
            try:
                with session.cursor() as cursor:
                    cursor.execute(statement)
            except psycopg2.Error:
                pass

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self._threads.append(thread)
        pid = session.get_backend_pid()
        deadline = time.monotonic() + 5
        with self._session().cursor() as cursor:
            while time.monotonic() < deadline:
                cursor.execute("SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted", [pid])
                if cursor.fetchone():
                    return pid
                time.sleep(0.05)
        self.fail(f"запрос не встал в ожидание: {statement}")

    def _pairs(self, payload=None):
        data = self.post_json("/locks/blocking/", payload).json()
        self.assertTrue(data["ok"], data)
        return {(lock["blocked_pid"], lock["blocker_pid"]) for lock in data["locks"]}

    def test_reader_is_not_blamed_for_blocking_create_index(self):
        writer = self._hold(f"INSERT INTO {SCHEMA}.orders VALUES (-1, 'x')")
        self._hold(f"SELECT count(*) FROM {SCHEMA}.orders")
        indexer = self._wait(f"CREATE INDEX dbstat_it_idx ON {SCHEMA}.orders (id)")

        self.assertEqual(self._pairs(), {(indexer, writer)})

    def test_queue_shows_waiting_statement_as_blocker_of_the_next_one(self):
        reader = self._hold(f"SELECT count(*) FROM {SCHEMA}.orders")
        alter = self._wait(f"ALTER TABLE {SCHEMA}.orders ADD COLUMN extra int")
        select = self._wait(f"SELECT count(*) FROM {SCHEMA}.orders")

        self.assertEqual(self._pairs(), {(alter, reader), (select, alter)})

    def test_holder_that_keeps_working_can_be_terminated(self):
        DBUser.objects.filter(pk=self.user.pk).update(role=settings.ADMIN_ROLE)
        holder = self._session()
        with holder.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(777)")
            waiter = self._wait("SELECT pg_advisory_lock(777)")
            pair = self.post_json("/locks/blocking/").json()["locks"][0]
            self.assertEqual((pair["blocked_pid"], pair["blocker_pid"]), (waiter, holder.get_backend_pid()))
            cursor.execute("SELECT 1")

        stop = {"pid": pair["blocker_pid"], "token": pair["blocker_token"]}
        self.assertEqual(self.post_json("/locks/terminate/", stop).status_code, 200)
        # Ожидания больше нет, и ожидавшую сессию кнопка не тронет.
        self._threads[0].join(5)
        self.assertEqual(self.post_json("/locks/terminate/", {"pid": pair["blocked_pid"], "token": pair["blocked_token"]}).status_code, 404)

    def test_user_filter_is_applied_to_blocker(self):
        self._hold(f"LOCK TABLE {SCHEMA}.orders IN ACCESS EXCLUSIVE MODE")
        self._wait(f"SELECT count(*) FROM {SCHEMA}.orders")

        self.assertEqual(len(self._pairs({"blocker_username": self.target["user"]})), 1)
        self.assertEqual(self._pairs({"blocker_username": "no-such-user"}), set())


class RollbackStatisticsIntegrationTests(PostgresTestCase):
    def test_reading_does_not_leave_rollbacks(self):
        """Статистика откатов обновляется с задержкой, поэтому проверяется сама транзакция: xid фиксируется."""
        _fetch_db_row(self.connection, f"CREATE TABLE {SCHEMA}.commit_probe AS SELECT 1 AS id; SELECT 1")

        with self._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"SELECT count(*) FROM {SCHEMA}.commit_probe")
            self.assertEqual(cursor.fetchone()[0], 1)
