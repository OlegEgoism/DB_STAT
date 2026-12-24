import json
import socket
import threading
import time
from unittest import mock

import psycopg2
from django.test import SimpleTestCase, TestCase, override_settings

from db_statistics.models import DBConnection
from db_statistics.views import pool
from db_statistics.views.pool import NOT_RESPONDING_MESSAGE, _fetch_db_rows, _query_or_error


@override_settings(CONNECTION_TIMEOUT_SECONDS=0.5, DB_NOT_RESPONDING_PAUSE_SECONDS=1)
class NotRespondingServerTests(TestCase):
    """Сервер принимает соединение и молчит — так выглядит зависшая СУБД."""

    def setUp(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.listener.close)
        self.addCleanup(pool._not_responding.clear)
        self.connection = DBConnection.objects.create(name="hung", host="127.0.0.1", port=self.listener.getsockname()[1], database="app", username="reader", password="pw")

    def _request(self):
        started = time.monotonic()
        _rows, response = _query_or_error("Тест", lambda: _fetch_db_rows(self.connection, "SELECT 1"))
        return response, time.monotonic() - started

    def test_request_ends_by_client_timeout_and_next_one_fails_at_once(self):
        response, elapsed = self._request()
        self.assertEqual(response.status_code, 503)
        self.assertIn(NOT_RESPONDING_MESSAGE, json.loads(response.content)["message"])
        self.assertLess(elapsed, 2)

        response, elapsed = self._request()
        self.assertEqual(response.status_code, 503)
        self.assertLess(elapsed, 0.2)

        time.sleep(1.1)
        self.assertGreater(self._request()[1], 0.4, "после паузы приложение должно снова обратиться к серверу")

    @override_settings(CONNECTION_TIMEOUT_SECONDS=2)
    def test_other_connections_do_not_wait_for_hung_one(self):
        hung = threading.Thread(target=lambda: pool._query_or_error("Тест", lambda: pool._get_connection_pool(self.connection, True)))
        # Настройки и модель читаются в основном потоке, чтобы второй не трогал SQLite теста.
        self.connection.get_password()
        hung.start()
        self.addCleanup(hung.join)
        time.sleep(0.3)
        other = DBConnection(pk=999999, name="other", host="127.0.0.1", port=1, database="app", username="reader", password="pw")
        started = time.monotonic()
        with mock.patch.object(pool, "_TargetConnectionPool", return_value=mock.Mock()):
            pool._get_connection_pool(other, True)
        self.addCleanup(pool._close_connection_pools_for, other.pk)

        self.assertLess(time.monotonic() - started, 0.5)


class SeveralAddressesTests(SimpleTestCase):
    """Список хостов через запятую: зависший первый не мешает дойти до второго."""

    @override_settings(CONNECTION_TIMEOUT_SECONDS=0.3)
    def test_next_host_is_tried_when_first_is_silent(self):
        with socket.create_server(("127.0.0.1", 0)) as silent:
            tried = []

            def connect(address):
                tried.append(address["host"])
                if address["host"] == "127.0.0.1":
                    return psycopg2.connect(host="127.0.0.1", port=silent.getsockname()[1], dbname="app", user="reader")
                return "connected"

            self.assertEqual(pool._connect_to_any_address(connect, "127.0.0.1,127.0.0.2", 5432), "connected")
            self.assertEqual(tried, ["127.0.0.1", "127.0.0.2"])
            # Следующее подключение начинается с ответившего адреса, а зависший не ждёт повторно.
            self.assertEqual(pool._connect_to_any_address(connect, "127.0.0.1,127.0.0.2", 5432), "connected")
            self.assertEqual(tried[2:], ["127.0.0.2"])

    @override_settings(CONNECTION_TIMEOUT_SECONDS=0.3)
    def test_server_is_not_responding_if_one_address_hung_and_another_refused(self):
        def connect(address):
            raise pool.ServerNotRespondingError("завис") if address["host"] == "127.0.0.1" else psycopg2.OperationalError("отказ")

        with self.assertRaises(pool.ServerNotRespondingError):
            pool._connect_to_any_address(connect, "127.0.0.1,127.0.0.2", 5432)

    def setUp(self):
        self.addCleanup(pool._not_responding.clear)
        self.addCleanup(pool._working_addresses.clear)
