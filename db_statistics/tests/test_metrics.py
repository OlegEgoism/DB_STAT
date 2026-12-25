import json
import os
import sqlite3
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

import psycopg2
from django.core.management import CommandError, call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from psycopg2.pool import PoolError

from db_statistics import metrics
from db_statistics.cleanup import remove_outdated_records
from db_statistics.models import DBConnection, HealthEvent, MetricSample
from db_statistics.views.health import _check_recovery, _check_replicas, _check_slots, _check_xid, _history_points, compare_replicas


def _check(level, key="slots"):
    return {"key": key, "label": "Слоты репликации", "level": level, "value": "", "details": level}


class EventTests(TestCase):
    def setUp(self):
        self.connection = DBConnection.objects.create(name="prod", host="db.internal", port=5432, database="app", username="reader", password="pw")

    def test_event_is_opened_escalated_and_resolved(self):
        # Первая отправка не удалась: повторяется, пока не получится, и только один раз.
        with mock.patch.object(metrics, "_notify", side_effect=[False, True, True]) as notify:
            for level in ("ok", "warning", "warning", "danger", "danger", "danger", "unknown"):
                metrics.update_events(self.connection, [_check(level)])
            event = HealthEvent.objects.get()
            self.assertEqual((event.level, event.resolved, event.notified), ("danger", None, True))
            self.assertEqual(notify.call_count, 2)
            metrics.update_events(self.connection, [_check("warning")])

            metrics.update_events(self.connection, [_check("ok")])
            metrics.update_events(self.connection, [_check("ok")])

        event.refresh_from_db()
        self.assertIsNotNone(event.resolved)
        self.assertEqual(notify.call_count, 3)

    def test_unavailable_server_is_recorded_once(self):
        with mock.patch.object(metrics, "SectionReader", side_effect=psycopg2.OperationalError("нет связи")):
            metrics.collect(self.connection)
            self.assertFalse(HealthEvent.objects.exists(), "один обрыв — не тревога")
            metrics.collect(self.connection)
            metrics.collect(self.connection)

        self.assertEqual(MetricSample.objects.filter(is_available=False).count(), 3)
        self.assertEqual(HealthEvent.objects.get().key, "availability")

    def test_busy_application_is_not_an_unavailable_server(self):
        with mock.patch.object(metrics, "SectionReader", side_effect=PoolError("пул исчерпан")):
            metrics.collect(self.connection)

        self.assertFalse(MetricSample.objects.exists())

    def test_lost_replica_is_noticed(self):
        MetricSample.objects.create(connection=self.connection, created=timezone.now(), values={"replicas": 2})
        for count, level in (("2", "ok"), ("1", "warning"), ("0", "warning")):
            checks = [{**_check("ok", "replicas"), "value": count}]
            compare_replicas(self.connection, checks)
            self.assertEqual(checks[0]["level"], level)

    @override_settings(METRICS_INTERVAL_SECONDS=300)
    def test_connection_is_polled_by_one_process_per_interval(self):
        now = timezone.now()
        self.assertTrue(metrics._claim(self.connection.pk, now))
        self.assertFalse(metrics._claim(self.connection.pk, now + timedelta(seconds=299)))
        self.assertTrue(metrics._claim(self.connection.pk, now + timedelta(seconds=300)))

    @override_settings(ALERT_WEBHOOK_URL="https://chat.example/hook/secret")
    def test_webhook_receives_text_and_failure_is_not_fatal(self):
        with mock.patch.object(metrics.urllib.request, "urlopen", side_effect=OSError("нет сети")) as urlopen, self.assertLogs("db_statistics.metrics", "WARNING") as logs:
            metrics.update_events(self.connection, [_check("danger")])

        text = json.loads(urlopen.call_args.args[0].data)["text"]
        self.assertIn("prod", text)
        self.assertNotIn("db.internal", text)
        self.assertNotIn("secret", " ".join(logs.output))

    @override_settings(METRICS_RETENTION_DAYS=30)
    def test_old_history_is_removed_and_open_event_is_kept(self):
        old = timezone.now() - timedelta(days=40)
        MetricSample.objects.create(connection=self.connection, created=old)
        MetricSample.objects.create(connection=self.connection, created=timezone.now())
        HealthEvent.objects.create(connection=self.connection, key="a", label="a", level="danger", message="", resolved=old)
        HealthEvent.objects.create(connection=self.connection, key="b", label="b", level="danger", message="")

        remove_outdated_records()

        self.assertEqual(MetricSample.objects.count(), 1)
        self.assertEqual(HealthEvent.objects.get().key, "b")


class CheckTests(TestCase):
    def test_levels(self):
        gigabyte = 1024**3
        self.assertEqual(_check_xid([("сервер", "app", 200_000_000)])[0], "ok")
        self.assertEqual(_check_xid([("сегмент 1", "app", 1_700_000_000)])[0], "danger")
        self.assertEqual(_check_slots([("s1", True, 50 * gigabyte)])[0], "ok")
        self.assertEqual(_check_slots([("s1", False, 11 * gigabyte)])[0], "danger")
        self.assertEqual(_check_replicas([("r1", "10.0.0.2", "streaming", 100)])[0], "ok")
        self.assertEqual(_check_replicas([("r1", "10.0.0.2", "catchup", None)])[0], "warning")
        self.assertEqual(_check_replicas([("r1", None, None, None)])[0], "unknown")
        self.assertEqual(_check_replicas([("pg_basebackup", None, "backup", None)])[0], "ok")

    def test_standby(self):
        for row, level in (
            ((False, None, None, None, True), "ok"),
            ((True, 9000, True, True, False), "ok"),
            ((True, 9000, False, True, False), "danger"),
            ((True, 50, True, False, False), "warning"),
            ((True, 9000, True, False, False), "danger"),
            ((True, 9000, None, None, True), "ok"),
        ):
            self.assertEqual(_check_recovery([row])[0], level, row)

    def test_history_rates_survive_statistics_reset(self):
        start = timezone.now()
        counters = [(1000, 90, 10), (1600, 180, 20), (5, 1, 0)]
        samples = [MetricSample(created=start + timedelta(seconds=60 * index), values={"transactions": total, "blocks_hit": hit, "blocks_read": read}) for index, (total, hit, read) in enumerate(counters)]

        points = _history_points(samples)

        self.assertEqual([point["tps"] for point in points], [None, 10, None])
        self.assertEqual([point["cache_hit"] for point in points], [None, 90, None])


class BackupTests(TransactionTestCase):
    def test_copy_is_complete_and_private(self):
        DBConnection.objects.create(name="prod", host="db.internal", port=5432, database="app", username="reader", password="pw")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "copy.sqlite3"
            call_command("backup_db", str(target), stdout=StringIO())

            copy = sqlite3.connect(target)
            self.assertEqual(copy.execute("SELECT name FROM db_connection").fetchall(), [("prod",)])
            copy.close()
            if os.name != "nt":  # в Windows доступ определяют права каталога
                self.assertEqual(target.stat().st_mode & 0o077, 0)
            with self.assertRaises(CommandError):
                call_command("backup_db", str(target), stdout=StringIO())
