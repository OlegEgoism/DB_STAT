import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from unittest import mock

from django.utils import timezone

from db_statistics.tests.pg_base import ROLE_GROUP, SCHEMA, PostgresTestCase
from db_statistics.views import pool


class IdleConnectionsIntegrationTests(PostgresTestCase):
    def _run_in_parallel(self, count):
        with ThreadPoolExecutor(count) as executor:
            pids = list(executor.map(lambda _: pool._fetch_db_rows(self.connection, "SELECT pg_backend_pid(), pg_sleep(0.3)")[0][0], range(count)))
        return set(pids)

    def test_parallel_requests_reuse_connections(self):
        first = self._run_in_parallel(3)
        second = self._run_in_parallel(3)

        self.assertEqual((len(first), second), (3, first))

    def test_unused_connections_are_closed_and_the_pool_keeps_working(self):
        self._run_in_parallel(3)
        target = pool._get_connection_pool(self.connection, True)
        target.close_idle()
        self.assertEqual(len(target._pool), 3)

        with mock.patch.object(pool, "IDLE_SECONDS_BEFORE_CLOSE", 0):
            target.close_idle()

        self.assertEqual((target._pool, target._returned_at), ([], {}))
        self.assertEqual(pool._fetch_db_rows(self.connection, "SELECT 1"), [(1,)])


class FavoriteFunctionIntegrationTests(PostgresTestCase):
    def test_function_without_arguments_stays_in_favorites(self):
        key = f"{SCHEMA}\x1ff_orders_count\x1f"

        self.assertEqual(self.post_json("/favorites/", {"object_type": "function", "object_key": key}).json()["object_key"], key)

        functions = self.post_json("/functions/list/", {"favorites_only": True}).json()["functions"]
        self.assertEqual([item["function_name"] for item in functions], ["f_orders_count"])


class DatesIntegrationTests(PostgresTestCase):
    def test_maintenance_time_is_in_the_application_time_zone(self):
        def with_other_time_zone(*args):
            kwargs = original(*args)
            return {**kwargs, "options": f"{kwargs['options']} -c timezone=America/New_York"}

        original = pool._connection_kwargs
        deadline = time.monotonic() + 10
        with mock.patch.object(pool, "_connection_kwargs", with_other_time_zone):
            while True:
                tables = self.post_json("/maintenance/stats/", {"search": "orders"}).json()["tables"]
                shown = next(item["last_analyze"] for item in tables if (item["schema_name"], item["table_name"]) == (SCHEMA, "orders"))
                # Сервер обновляет статистику с задержкой.
                if shown != "Никогда" or time.monotonic() > deadline:
                    break
                time.sleep(0.5)

        analyzed_at = timezone.make_aware(datetime.fromisoformat(shown))
        self.assertLess(abs((timezone.now() - analyzed_at).total_seconds()), 600)

    def test_role_with_a_very_distant_expiry_date(self):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            cursor.execute(f"ALTER ROLE {ROLE_GROUP} VALID UNTIL '20000-01-01'")

        response = self.post_json("/groups/list/", {"search": ROLE_GROUP, "sort": "valid_until"})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["roles"][0]["valid_until"].startswith("20000-01-01"))

    def test_nul_character_in_search(self):
        self.assertEqual(self.post_json("/tables/sizes/", {"search": "orders\x00"}).status_code, 200)
