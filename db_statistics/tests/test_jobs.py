import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from db_statistics.job_locks import submit_job
from db_statistics.job_recovery import cancel_queued_jobs, resubmit_queued_jobs
from db_statistics.models import DBConnection, DBUser, MaintenanceJob, ReportJob
from db_statistics.views.maintenance import _run_maintenance_operation
from db_statistics.views.reports import _run_report_job


def _connection():
    return DBConnection.objects.create(name="target", host="db.internal", port=5432, database="app", username="reader", password="pw")


class StartupSweepTests(TestCase):
    def setUp(self):
        self.connection = _connection()

    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    @mock.patch("db_statistics.views.reports._submit_report_job")
    @mock.patch("db_statistics.job_recovery.job_owner_alive", return_value=True)
    def test_startup_sweep_keeps_running_jobs_with_live_owner(self, _alive, submit_report, submit_maintenance):
        running = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t", status="running")
        running_report = ReportJob.objects.create(connection=self.connection, status="running")

        resubmit_queued_jobs()

        running.refresh_from_db()
        running_report.refresh_from_db()
        self.assertEqual(running.status, "running")
        self.assertEqual(running_report.status, "running")
        submit_maintenance.assert_not_called()
        submit_report.assert_not_called()

    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    def test_interrupted_job_is_not_repeated_after_connection_was_edited(self, submit_maintenance):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t", status="running", started=timezone.now() - timedelta(seconds=1))
        self.connection.host = "new.internal"
        self.connection.save()

        resubmit_queued_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        submit_maintenance.assert_not_called()

    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    @mock.patch("db_statistics.views.reports._submit_report_job")
    def test_startup_sweep_submits_queued_jobs(self, submit_report, submit_maintenance):
        queued = MaintenanceJob.objects.create(connection=self.connection, operation="analyze", schema_name="s", table_name="t", status="queued")
        queued_report = ReportJob.objects.create(connection=self.connection, status="queued")

        resubmit_queued_jobs()

        submit_maintenance.assert_called_once_with(queued.pk)
        submit_report.assert_called_once_with(queued_report.pk)


class RecoverCommandTests(TestCase):
    def setUp(self):
        self.connection = _connection()

    @mock.patch("db_statistics.views.reports._submit_report_job")
    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    def test_command_only_requeues_interrupted_jobs_without_submitting(self, submit_maintenance, submit_report):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t", status="running")
        report = ReportJob.objects.create(connection=self.connection, status="running")

        call_command("recover_maintenance_jobs", stdout=mock.Mock())

        job.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual(job.status, "queued")
        self.assertEqual(report.status, "queued")
        submit_maintenance.assert_not_called()
        submit_report.assert_not_called()


class OrphanedJobSweepTests(TestCase):
    def setUp(self):
        self.connection = _connection()

    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    @mock.patch("db_statistics.views.reports._submit_report_job")
    @mock.patch("db_statistics.job_recovery.job_owner_alive", return_value=False)
    def test_running_job_without_live_owner_is_requeued_and_submitted(self, _alive, submit_report, submit_maintenance):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t", status="running")

        resubmit_queued_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, "queued")
        submit_maintenance.assert_called_once_with(job.pk)

    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    @mock.patch("db_statistics.views.reports._submit_report_job")
    @mock.patch("db_statistics.job_recovery.job_owner_alive", return_value=True)
    def test_running_job_with_live_owner_is_left_alone(self, _alive, submit_report, submit_maintenance):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t", status="running")

        resubmit_queued_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, "running")
        submit_maintenance.assert_not_called()

    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    @mock.patch("db_statistics.job_recovery.job_owner_alive", return_value=False)
    def test_interrupted_vacuum_full_is_not_repeated(self, _alive, submit_maintenance):
        job = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum_full", schema_name="s", table_name="t", status="running")

        resubmit_queued_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertIsNotNone(job.finished)
        submit_maintenance.assert_not_called()

    @mock.patch("db_statistics.views.maintenance._submit_maintenance_job")
    @mock.patch("db_statistics.job_recovery.job_owner_alive", return_value=False)
    def test_outdated_job_is_cancelled(self, _alive, submit_maintenance):
        jobs = [MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t", status=status) for status in ("queued", "running")]
        MaintenanceJob.objects.update(created=timezone.now() - timedelta(hours=2))

        resubmit_queued_jobs()

        submit_maintenance.assert_not_called()
        self.assertEqual([MaintenanceJob.objects.get(pk=job.pk).status for job in jobs], ["failed", "failed"])


class RefusedJobTests(TestCase):
    """Пока задача ждала, подключение могли удалить, а автора — отключить."""

    def setUp(self):
        self.connection = _connection()
        self.user = DBUser.objects.create_user("boss", "boss@example.com", "correct-horse-battery")

    @mock.patch("db_statistics.views.maintenance._open_database_connection")
    def test_operation_is_refused(self, open_connection):
        for model, reason in ((DBUser, "автор"), (DBConnection, "подключение удалено")):
            job = MaintenanceJob.objects.create(user=self.user, connection=self.connection, operation="vacuum_full", schema_name="s", table_name="t")
            model.objects.update(is_active=False)

            _run_maintenance_operation(str(job.pk))

            job.refresh_from_db()
            self.assertEqual(job.status, "failed")
            self.assertIn(reason, job.message)
        open_connection.assert_not_called()

    def test_report_is_refused(self):
        DBConnection.objects.update(is_active=False)
        job = ReportJob.objects.create(user=self.user, connection=self.connection)

        _run_report_job(str(job.pk))

        job.refresh_from_db()
        self.assertEqual(job.status, "failed")

    def test_deletion_cancels_queued_jobs(self):
        queued = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t")
        running = MaintenanceJob.objects.create(connection=self.connection, operation="vacuum", schema_name="s", table_name="t", status="running")

        cancel_queued_jobs(self.connection)

        self.assertEqual([MaintenanceJob.objects.get(pk=job.pk).status for job in (queued, running)], ["failed", "running"])


class SubmitTests(SimpleTestCase):
    def test_job_is_submitted_once_and_failure_is_logged(self):
        release = threading.Event()

        def failing(_job_id):
            release.wait(5)
            raise PermissionError("нет доступа к каталогу блокировок")

        with ThreadPoolExecutor(1) as executor, self.assertLogs("db_statistics.job_locks", "ERROR") as logs:
            submit_job(executor, failing, "one")
            submit_job(executor, failing, "one")
            release.set()
            executor.shutdown(wait=True)

        self.assertEqual(len(logs.records), 1)
