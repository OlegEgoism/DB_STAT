from datetime import timedelta
from importlib import import_module

from django.apps import apps
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from db_statistics.cleanup import cleanup_if_due, remove_outdated_records
from db_statistics.models import DBConnection, DBFavorite, DBUser, ReportJob

PASSWORD = "correct-horse-battery"


class CleanupTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = DBUser.objects.create_superuser("boss", "boss@example.com", PASSWORD)
        self.connection = DBConnection.objects.create(name="prod", host="h", database="d", username="u", password="p", created_user=self.user)

    def _report(self, status, days):
        job = ReportJob.objects.create(user=self.user, connection=self.connection, status=status, content=b"pdf")
        ReportJob.objects.filter(pk=job.pk).update(created=timezone.now() - timedelta(days=days))
        return job.pk

    def _session(self, key, days):
        Session.objects.create(session_key=key, session_data="", expire_date=timezone.now() + timedelta(days=days))

    @override_settings(REPORT_RETENTION_DAYS=30)
    def test_only_outdated_records_are_removed(self):
        kept = {self._report("completed", 29), self._report("running", 90)}
        self._report("completed", 31)
        self._report("failed", 31)
        self._session("old", -1)
        self._session("live", 1)

        remove_outdated_records()

        self.assertEqual(set(ReportJob.objects.values_list("pk", flat=True)), kept)
        self.assertEqual(list(Session.objects.values_list("session_key", flat=True)), ["live"])

    @override_settings(REPORT_RETENTION_DAYS=0)
    def test_zero_keeps_reports_forever(self):
        self._report("completed", 4000)
        remove_outdated_records()
        self.assertEqual(ReportJob.objects.count(), 1)

    @override_settings(REPORT_RETENTION_DAYS=10**9)
    def test_huge_retention_means_forever(self):
        self._report("completed", 4000)
        remove_outdated_records()
        self.assertEqual(ReportJob.objects.count(), 1)

    def test_runs_once_a_day_and_on_login(self):
        self._session("old", -1)
        self.client.post("/login/", {"identifier": "boss", "password": PASSWORD, "session_duration": "1"})
        self.assertFalse(Session.objects.filter(session_key="old").exists())

        self._session("old", -1)
        cleanup_if_due()
        self.assertTrue(Session.objects.filter(session_key="old").exists())

    def test_language_choice_does_not_create_a_session(self):
        self.client.post("/settings/language/", '{"language": "en"}', content_type="application/json")
        self.assertEqual(Session.objects.count(), 0)

    def test_migration_restores_favorites_of_functions_without_arguments(self):
        for key in ("public\x1ff", "public\x1fg\x1fa integer"):
            DBFavorite.objects.create(user=self.user, connection=self.connection, object_type="function", object_key=key)

        import_module("db_statistics.migrations.0003_function_favorites").restore_empty_arguments(apps, None)

        self.assertEqual(set(DBFavorite.objects.values_list("object_key", flat=True)), {"public\x1ff\x1f", "public\x1fg\x1fa integer"})
