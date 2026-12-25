from contextlib import closing
from unittest import mock

import psycopg2
from django.conf import settings

from db_statistics import metrics
from db_statistics.models import DBAudit, DBConnection, DBUser, HealthEvent, MetricSample
from db_statistics.tests.pg_base import PASSWORD, SCHEMA, PostgresTestCase
from db_statistics.views.pool import _close_connection_pools_for


class InsightsIntegrationTests(PostgresTestCase):
    def _execute(self, *statements):
        with closing(self._target_connection()) as connection, connection.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)

    def test_health_checks_and_collected_history(self):
        with mock.patch.object(metrics, "_notify"):
            metrics.collect(self.connection)
            metrics.collect(self.connection)

        data = self.post_json("/health/overview/").json()
        levels = {check["key"]: check["level"] for check in data["checks"]}
        self.assertEqual((levels["connections"], levels["xid"], levels["recovery"]), ("ok", "ok", "ok"))
        self.assertEqual("segments" in levels, self.connection.is_greenplum_compatible)
        self.assertNotIn("unknown", levels.values(), data["checks"])
        self.assertFalse(HealthEvent.objects.filter(key="availability").exists())

        points = self.post_json("/health/history/").json()["points"]
        self.assertEqual(len(points), 2)
        self.assertGreater(points[0]["connections"], 0)
        self.assertGreater(points[1]["size_bytes"], 0)
        self.assertTrue(all(MetricSample.objects.values_list("is_available", flat=True)))

    def test_indexes_are_marked(self):
        self._execute(
            f"CREATE TABLE {SCHEMA}.marked (id int, note text, day int)",
            f"INSERT INTO {SCHEMA}.marked SELECT g, 'n' || g, g % 7 FROM generate_series(1, 5000) g",
            f"CREATE UNIQUE INDEX marked_unique ON {SCHEMA}.marked (id)",
            f"CREATE INDEX marked_id_again ON {SCHEMA}.marked (id)",
            f"CREATE INDEX marked_note ON {SCHEMA}.marked (note)",
            f"CREATE INDEX marked_note_desc ON {SCHEMA}.marked (note DESC)",
            f"CREATE INDEX marked_note_partial ON {SCHEMA}.marked (note) WHERE day = 1",
            f"CREATE INDEX marked_note_lower ON {SCHEMA}.marked (lower(note))",
            f"CREATE INDEX marked_note_upper ON {SCHEMA}.marked (upper(note))",
        )

        def names(kind):
            data = self.post_json("/indexes/list/", {"search": "marked", "kind": kind, "page_size": 50}).json()
            return {index["index_name"]: index for index in data["indexes"]}

        self.assertEqual(len(names("")), 7)
        duplicates = names("duplicate")
        self.assertEqual(set(duplicates), {"marked_id_again"})
        self.assertEqual(duplicates["marked_id_again"]["duplicate_of"], "marked_unique")
        self.assertNotIn("marked_unique", names("unused"))
        self.assertIn("marked_note", names("unused"))
        self.assertEqual(names("invalid"), {})
        self.assertGreater(names("")["marked_note"]["size_bytes"], 0)
        # Поиск по одной копии тоже называет её повтором.
        found = self.post_json("/indexes/list/", {"search": "marked_id_again", "kind": "duplicate"}).json()["indexes"]
        self.assertEqual(len(found), 1)

    def test_working_index_is_not_a_copy_of_a_broken_one(self):
        if self.connection.is_greenplum_compatible:
            self.skipTest("Greenplum не строит индексы CONCURRENTLY")
        self._execute(f"CREATE TABLE {SCHEMA}.broken (id int)", f"INSERT INTO {SCHEMA}.broken VALUES (1), (1)")
        with self.assertRaises(psycopg2.Error):
            self._execute(f"CREATE UNIQUE INDEX CONCURRENTLY broken_bad ON {SCHEMA}.broken (id)")
        self._execute(f"CREATE INDEX broken_good ON {SCHEMA}.broken (id)")

        indexes = {index["index_name"]: index for index in self.post_json("/indexes/list/", {"search": "broken"}).json()["indexes"]}

        self.assertFalse(indexes["broken_bad"]["is_valid"])
        self.assertIsNone(indexes["broken_good"]["duplicate_of"])

    def test_role_without_rights_does_not_see_false_ok(self):
        role = "dbstat_it_plain"
        self._execute(f"DROP ROLE IF EXISTS {role}", f"CREATE ROLE {role} LOGIN PASSWORD 'plain-password'")
        self.addCleanup(self._execute, f"DROP ROLE {role}")
        plain = self._make_connection(name="plain", password="plain-password")
        DBConnection.objects.filter(pk=plain.pk).update(username=role)
        plain.refresh_from_db()
        self.user.connections.add(plain)
        self.addCleanup(_close_connection_pools_for, plain.pk)
        with closing(self._target_connection()) as other, other.cursor() as cursor:
            cursor.execute("SELECT 1")
            levels = {check["key"]: check["level"] for check in self.post_json("/health/overview/", connection=plain).json()["checks"]}
            metrics.collect(plain)

        self.assertEqual(levels["transactions"], "unknown")
        self.assertIsNone(MetricSample.objects.get(connection=plain).values["active"])

    def test_locked_table_does_not_break_the_index_list(self):
        self._execute(f"CREATE INDEX orders_id ON {SCHEMA}.orders (id)")
        with closing(self._target_connection()) as holder, holder.cursor() as cursor:
            cursor.execute(f"BEGIN; LOCK TABLE {SCHEMA}.orders IN ACCESS EXCLUSIVE MODE")
            response = self.post_json("/indexes/list/", {"search": "orders_id"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["indexes"]), 1)

    def test_statements_explain_how_to_enable_the_extension(self):
        data = self.post_json("/statements/list/").json()
        if not data["statements"]:
            self.assertIn("shared_preload_libraries", data["notice"])

    def test_resources_are_for_clusters_only(self):
        response = self.post_json("/resources/overview/")
        if self.target["db_type"] in DBConnection.GREENPLUM_COMPATIBLE_TYPES:
            self.assertEqual(response.json()["unavailable"], [])
        else:
            self.assertEqual(response.status_code, 400)


class ConnectionAccessTests(PostgresTestCase):
    def test_creator_grants_and_revokes_access(self):
        other = DBUser.objects.create_user("it_other", "other@example.com", PASSWORD)
        DBUser.objects.filter(pk=self.user.pk).update(role=settings.ADMIN_ROLE)
        self.assertEqual(self.post_json("/connections/access/", {"user_ids": [other.pk]}).status_code, 403)
        DBConnection.objects.filter(pk=self.connection.pk).update(created_user=self.user)

        # Себя создатель не исключает, даже если не отметил.
        users = {user["login"]: user["has_access"] for user in self.post_json("/connections/access/", {"user_ids": [other.pk]}).json()["users"]}
        self.assertEqual((users["it_other"], users[self.user.login]), (True, True))
        self.post_json("/connections/access/", {"user_ids": []})

        self.assertFalse(other.connections.exists())
        self.assertEqual(self.post_json("/connections/access/", {"user_ids": ["1"]}).status_code, 400)
        self.assertEqual(DBAudit.objects.filter(action_type="connection_access").count(), 2)
