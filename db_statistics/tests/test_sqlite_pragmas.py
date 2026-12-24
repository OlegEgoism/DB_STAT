import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from django.db import connection, connections
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.test import SimpleTestCase, TestCase

from db_statistics.apps import _sqlite_synchronous_mode


class SqlitePragmaTests(TestCase):
    def test_default_synchronous_mode_is_normal(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            self.assertEqual(_sqlite_synchronous_mode().upper(), "NORMAL")

    def test_invalid_synchronous_value_falls_back_to_normal(self):
        with mock.patch.dict("os.environ", {"SQLITE_SYNCHRONOUS": "DROP TABLE x"}):
            self.assertEqual(_sqlite_synchronous_mode(), "NORMAL")

    def test_connection_uses_wal_and_chosen_pragmas(self):
        if connection.vendor != "sqlite":
            self.skipTest("тест только для SQLite")
        with connection.cursor() as cursor:
            # Тестовая база Django в SQLite работает в памяти, там журнал WAL невозможен.
            # Проверяем WAL только для файловой базы, остальные PRAGMA — всегда.
            if not connection.is_in_memory_db():
                cursor.execute("PRAGMA journal_mode")
                self.assertEqual(cursor.fetchone()[0].lower(), "wal")
            cursor.execute("PRAGMA temp_store")
            self.assertEqual(cursor.fetchone()[0], 2)  # 2 = MEMORY


class ConcurrentWriteTests(SimpleTestCase):
    """Два процесса сохраняют одновременно: второй ждёт первого, а не получает «database is locked»."""

    def test_transaction_that_reads_first_waits_for_another_writer(self):
        if connection.vendor != "sqlite":
            self.skipTest("тест только для SQLite")
        with tempfile.TemporaryDirectory() as directory:
            settings_dict = {**connections.settings["default"], "NAME": str(Path(directory) / "concurrent.sqlite3")}
            with closing(DatabaseWrapper(settings_dict, "setup")) as database, database.cursor() as cursor:
                cursor.execute("CREATE TABLE counter (value int)")
                cursor.execute("INSERT INTO counter VALUES (0)")

            def increment(alias):
                with closing(DatabaseWrapper(settings_dict, alias)) as database:
                    for _ in range(20):
                        with database.cursor() as cursor:
                            database._start_transaction_under_autocommit()
                            cursor.execute("SELECT value FROM counter")
                            cursor.execute("UPDATE counter SET value = %s", [cursor.fetchone()[0] + 1])
                            cursor.execute("COMMIT")

            with ThreadPoolExecutor(2) as executor:
                list(executor.map(increment, ("first", "second")))

            with closing(DatabaseWrapper(settings_dict, "check")) as database, database.cursor() as cursor:
                cursor.execute("SELECT value FROM counter")
                self.assertEqual(cursor.fetchone()[0], 40)
