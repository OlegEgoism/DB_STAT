from types import SimpleNamespace

from django.test import SimpleTestCase

from db_statistics.queries import performance_sql
from db_statistics.views.distribution import _distribution_metrics
from db_statistics.views.infrastructure import _segments_health, _segments_metrics


def _segment(content, role="p", preferred_role=None, mode="s", status="u"):
    return {"segment": content, "role": role, "preferred_role": preferred_role or role, "mode": mode, "status": status}


def _cluster():
    return [_segment(-1, mode="n"), *(_segment(content, role) for content in range(3) for role in "pm")]


class SegmentsHealthTests(SimpleTestCase):
    def test_healthy_cluster(self):
        self.assertEqual(_segments_health(_cluster()), ("ok", "Все сегменты подняты и синхронизированы"))

    def test_cluster_without_mirrors_is_healthy(self):
        self.assertEqual(_segments_health([_segment(content, mode="n") for content in range(-1, 3)])[0], "ok")

    def test_swapped_roles_need_rebalance(self):
        segments = _cluster()
        segments[1].update(role="m")
        segments[2].update(role="p")

        level, text = _segments_health(segments)

        self.assertEqual(level, "warning")
        self.assertIn("gprecoverseg -r", text)

    def test_down_and_unsynced_segments(self):
        segments = _cluster()
        segments[2].update(mode="n")
        self.assertEqual(_segments_health(segments)[0], "warning")
        segments[2].update(status="d")
        self.assertEqual(_segments_health(segments), ("danger", "Есть проблемы: 1 сегментов не подняты"))

    def test_standby_coordinator_down(self):
        self.assertEqual(_segments_health([*_cluster(), _segment(-1, "m", status="d")])[0], "warning")

    def test_health_percent_is_not_rounded_up_to_100(self):
        segments = [_segment(content) for content in range(400)]
        segments[0]["status"] = "d"

        self.assertEqual(_segments_metrics(segments)[-1], {"name": "Процент здоровья", "value": 99})


class DistributionMetricsTests(SimpleTestCase):
    def test_statuses(self):
        for counts, ratio, status in (([1000, 1000, 1000], 1.0, "норм."), ([1300, 1000, 1000], 1.3, "средний"), ([3000, 1000, 1000], 3.0, "высокий"), ([3000, 0, 0], None, "высокий"), ([1, 0, 0], None, "мало строк"), ([0, 0, 0], 0, "нет строк"), ([], 0, "нет строк")):
            with self.subTest(counts=counts):
                metrics = _distribution_metrics(counts)
                self.assertEqual((metrics["skew_ratio"], metrics["status"]), (ratio, status))


class ServerVersionQueriesTests(SimpleTestCase):
    def test_old_servers_do_not_get_new_columns(self):
        old = SimpleNamespace(version_num=90426, is_greenplum=True)

        self.assertNotIn("activity.wait_event_type", performance_sql.sessions_sql(old))
        self.assertNotIn("pg_blocking_pids", performance_sql.blocking_locks_sql(old))

    def test_modern_postgres_uses_server_side_blockers(self):
        self.assertIn("pg_blocking_pids", performance_sql.blocking_locks_sql(SimpleNamespace(version_num=170000, is_greenplum=False)))
