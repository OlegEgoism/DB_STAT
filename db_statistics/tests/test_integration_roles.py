from django.conf import settings

from db_statistics.models import DBConnection, DBUser
from db_statistics.tests.pg_base import ROLE_GROUP, SCHEMA, PostgresTestCase
from db_statistics.views.pool import _close_connection_pools_for


class RolesIntegrationTests(PostgresTestCase):
    def test_users_list_contains_superuser_and_summary(self):
        data = self.post_json("/users/list/").json()

        self.assertTrue(data["ok"])
        names = {role["name"] for role in data["roles"]}
        self.assertIn(self.target["user"], names)
        self.assertGreaterEqual(data["summary"]["superuser_count"], 1)
        self.assertEqual(set(data["roles"][0]), {"name", "superuser", "createdb", "createrole", "inherit", "replication", "connection_limit", "valid_until", "member_count"})

    def test_users_list_search_excludes_group_roles(self):
        data = self.post_json("/users/list/", {"search": ROLE_GROUP}).json()

        self.assertEqual(data["total_count"], 0)

    def test_groups_list_contains_nologin_role(self):
        data = self.post_json("/groups/list/", {"search": ROLE_GROUP}).json()

        self.assertTrue(data["ok"])
        self.assertEqual([role["name"] for role in data["roles"]], [ROLE_GROUP])
        self.assertEqual(data["roles"][0]["valid_until"], "Бессрочно")

    def test_roles_list_unknown_sort_is_ignored(self):
        response = self.post_json("/users/list/", {"sort": "name; DROP ROLE x"})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])


class OrdinaryRoleIntegrationTests(PostgresTestCase):
    """Подключение под ролью без прав администратора базы: вкладки открываются, а размеры те же."""

    ROLE = "dbstat_it_reader"

    @classmethod
    def _seed_target(cls):
        super()._seed_target()
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP ROLE IF EXISTS {cls.ROLE}")
            cursor.execute(f"CREATE ROLE {cls.ROLE} LOGIN PASSWORD 'reader-password'")

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        with cls._target_connection() as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP ROLE IF EXISTS {cls.ROLE}")

    def setUp(self):
        super().setUp()
        self.reader = self._make_connection(name="reader", password="reader-password")
        DBConnection.objects.filter(pk=self.reader.pk).update(username=self.ROLE)
        self.user.connections.add(self.reader)
        self.addCleanup(_close_connection_pools_for, self.reader.pk)

    def test_every_tab_opens(self):
        tabs = ["databases/overview", "databases/schemas", "tables/sizes", "views/list", "functions/list", "temp-tables/sizes", "toast-tables/sizes", "memory/overview", "maintenance/stats", "queries/active", "sessions/active", "transactions/idle", "locks/blocking"]
        if self.reader.is_greenplum_compatible:
            tabs += ["distribution/tables", "segments/info"]

        statuses = {tab: self.post_json(f"/{tab}/", connection=self.reader).status_code for tab in tabs}

        self.assertEqual(set(statuses.values()), {200}, statuses)

    def test_sizes_are_the_same_as_for_administrator(self):
        sizes = [self.post_json("/tables/sizes/", {"search": f"{SCHEMA}."}, connection=connection).json()["total_size_bytes"] for connection in (self.connection, self.reader)]

        self.assertEqual(sizes[0], sizes[1])

    def test_hidden_process_type_does_not_forbid_termination(self):
        DBUser.objects.filter(pk=self.user.pk).update(role=settings.ADMIN_ROLE)
        with self._target_connection() as other:
            session = next(item for item in self.post_json("/sessions/active/", connection=self.reader).json()["sessions"] if item["pid"] == other.info.backend_pid)

        # Есть ли право завершить чужую сессию, решает сама база.
        self.assertTrue(session["can_terminate"])
