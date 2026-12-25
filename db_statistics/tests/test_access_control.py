import io
import json
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from db_statistics.models import DBAudit, DBConnection, DBUser, HealthEvent, MaintenanceJob, MetricSample
from db_statistics.urls import urlpatterns

PASSWORD = "correct-horse-battery"


class AccessControlTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = DBUser.objects.create_superuser("boss", "boss@example.com", PASSWORD)
        self.other = DBUser.objects.create_superuser("other", "other@example.com", PASSWORD)
        self.connection = DBConnection.objects.create(name="prod", host="db.internal", port=5432, database="app", username="reader", password="stored-secret", created_user=self.admin)
        self.admin.connections.add(self.connection)
        self.other.connections.add(self.connection)

    def _login(self, login):
        response = self.client.post("/login/", {"identifier": login, "password": PASSWORD, "session_duration": "1"})
        self.assertEqual(response.status_code, 302)

    def _login_as_another(self, login):
        self.client.logout()
        self._login(login)

    def _post(self, path, **changes):
        payload = {"id": self.connection.pk, "name": "prod", "host": "db.internal", "port": 5432, "database": "app", "user": "reader", "password": "", **changes}
        return self.client.post(path, json.dumps(payload), content_type="application/json")

    def test_stored_password_is_not_sent_to_another_server(self):
        self._login("other")
        with mock.patch("db_statistics.views.additional._test_connection_params") as connect:
            for changes in ({"host": "evil.example"}, {"port": 6000}):
                self.assertEqual(self._post("/connections/test/", **changes).status_code, 400)
            connect.assert_not_called()

            self.assertEqual(self._post("/connections/test/").status_code, 200)
            self.assertEqual(connect.call_args.kwargs["password"], "stored-secret")

    def test_owner_must_enter_password_when_server_changes(self):
        self._login("boss")

        self.assertEqual(self._post("/connections/", host="new.internal").status_code, 400)
        self.assertEqual(self._post("/connections/", host="new.internal", password="new-secret").status_code, 200)

    def test_new_address_drops_queue_and_history_of_old_server(self):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum_full", schema_name="s", table_name="t")
        MetricSample.objects.create(connection=self.connection, created=timezone.now(), values={"replicas": 2})
        event = HealthEvent.objects.create(connection=self.connection, key="replicas", label="Реплики", level="warning", message="x")
        self._login("boss")

        self.assertEqual(self._post("/connections/", name="renamed").status_code, 200)
        self.assertEqual(MaintenanceJob.objects.get(pk=job.pk).status, "queued")

        self.assertEqual(self._post("/connections/", host="new.internal", password="new-secret").status_code, 200)
        self.assertEqual(MaintenanceJob.objects.get(pk=job.pk).status, "failed")
        self.assertFalse(self.connection.metric_samples.exists())
        self.assertIsNotNone(HealthEvent.objects.get(pk=event.pk).resolved)

    def test_connection_without_creator_is_not_given_to_a_stranger(self):
        DBConnection.objects.update(created_user=None)
        self.other.connections.clear()
        self._login("other")
        self.assertEqual(self._post("/connections/", id=None).status_code, 403)

        self._login_as_another("boss")
        self.assertEqual(self._post("/connections/", id=None).status_code, 200)
        self.connection.refresh_from_db()
        self.assertEqual((self.connection.created_user, self.connection.get_password()), (self.admin, "stored-secret"))

    def test_deleted_connection_forgets_password_and_access(self):
        self._login("boss")
        self.assertEqual(self._post("/connections/delete/").status_code, 200)

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.password, "")
        self.assertFalse(self.connection.dbuser_set.exists())

        # Другой администратор создаёт такое же подключение: доступ получает только он.
        self._login_as_another("other")
        response = self._post("/connections/", id="", password="new-secret")

        self.assertEqual(response.status_code, 201)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.get_password(), "new-secret")
        self.assertEqual(list(self.connection.dbuser_set.all()), [self.other])
        self.assertEqual(self.connection.created_user, self.other)

    def test_disabled_connection_stays_with_its_creator(self):
        DBConnection.objects.filter(pk=self.connection.pk).update(is_active=False)
        self._login("other")

        self.assertEqual(self._post("/connections/", id="", password="another").status_code, 403)
        self.assertTrue(self.connection.dbuser_set.filter(pk=self.admin.pk).exists())

    def test_django_admin_session_is_limited(self):
        self.client.force_login(self.admin)

        self.assertLessEqual(self.client.session.get_expiry_age(), 8 * 60 * 60)

    def test_password_change_ends_existing_sessions(self):
        self._login("boss")
        self.assertEqual(self.client.get("/settings/sidebar/").status_code, 200)

        self.admin.set_password("another-long-password")
        self.admin.save()

        self.assertEqual(self.client.get("/settings/sidebar/").status_code, 401)

    def test_audit_is_read_only_in_django_admin(self):
        event = DBAudit.objects.create(username="boss", action_type="login", info="x", created=timezone.now())
        self.client.force_login(self.admin)

        self.assertEqual(self.client.get("/admin/db_statistics/dbaudit/", secure=True).status_code, 200)
        self.assertEqual(self.client.post(f"/admin/db_statistics/dbaudit/{event.pk}/delete/", {"post": "yes"}, secure=True).status_code, 403)
        self.client.post("/admin/db_statistics/dbaudit/", {"action": "delete_selected", "_selected_action": [event.pk], "post": "yes"}, secure=True)
        self.assertTrue(DBAudit.objects.filter(pk=event.pk).exists())

    def test_records_of_the_application_cannot_be_added_in_django_admin(self):
        self.client.force_login(self.admin)
        for model in ("dbconnection", "maintenancejob", "dbfavorite", "dbusersidebarsettings"):
            self.assertEqual(self.client.post(f"/admin/db_statistics/{model}/add/", {}, secure=True).status_code, 403, model)

    def test_rate_limit_counts_actions_of_other_processes(self):
        self._login("boss")
        for _ in range(settings.RATE_LIMIT_TEST_CONNECTION_MAX):
            DBAudit.objects.create(username="boss", action_type="connection_test", info="другой процесс", created=timezone.now())

        self.assertEqual(self._post("/connections/test/").status_code, 429)


class SessionRequiredTests(TestCase):
    """Без сессии API отвечает 401: по нему страница открывает вход."""

    def test_every_api_address_requires_a_session(self):
        for pattern in urlpatterns:
            if pattern.name in settings.PUBLIC_URL_NAMES:
                continue
            with self.subTest(pattern.name):
                self.assertEqual(self.client.get(f"/{pattern.pattern}").status_code, 401)

    def test_public_pages_stay_open(self):
        self.assertEqual(self.client.get("/healthz/").status_code, 200)
        self.assertEqual(self.client.get("/login/").status_code, 200)
        self.assertRedirects(self.client.get("/"), "/login/")
        self.assertEqual(self.client.get("/no-such-page/").status_code, 404)
        self.assertEqual(self.client.get("/admin/login/", secure=True).status_code, 200)

    def test_pages_are_compressed(self):
        self.assertEqual(self.client.get("/login/", HTTP_ACCEPT_ENCODING="gzip").headers["Content-Encoding"], "gzip")

    @override_settings(ALLOWED_HOSTS=["10.0.0.5"], SECURE_SSL_REDIRECT=True)
    def test_health_check_ignores_allowed_hosts_and_https_redirect(self):
        self.assertEqual(self.client.get("/healthz/", HTTP_HOST="127.0.0.1:8000").status_code, 200)

    def test_login_page_explains_why_it_was_opened(self):
        self.assertContains(self.client.get("/login/?expired=1", HTTP_ACCEPT_LANGUAGE="ru"), "Сессия завершена")
        self.assertNotContains(self.client.get("/login/", HTTP_ACCEPT_LANGUAGE="ru"), "Сессия завершена")


class InitialAdministratorTests(TestCase):
    @override_settings(DEBUG=False)
    @mock.patch.dict("os.environ", clear=False)
    def test_default_password_is_not_admin_in_production(self):
        import os

        os.environ.pop("INITIAL_ADMIN_PASSWORD", None)
        output = io.StringIO()

        call_command("ensure_initial_admin", stdout=output)

        user = DBUser.objects.get()
        self.assertFalse(user.check_password("admin"))
        self.assertIn("Generated one-time initial password", output.getvalue())
