import json
from unittest import mock

import psycopg2
from django.core.cache import cache
from django.test import TestCase

from db_statistics.models import DBConnection, DBPaginationSettings, DBUser
from db_statistics.urls import urlpatterns

PASSWORD = "correct-horse-battery"
STRANGE_VALUES = ["abc", "\ud800", "\x00", "2026-13-45T00:00", 10**30, float("inf"), [1], {"a": 1}]
FIELDS = ("pid", "page", "page_size", "search", "sort", "direction", "size", "username", "state", "view_type", "schema_name", "table_name", "operation", "object_type", "object_key", "visible_tabs", "section_order", "favorites_only", "job_id")
GET_FIELDS = ("id", "job_id", "page", "page_size", "created_from", "created_to", "sort", "direction", "username", "action_type")


class MalformedRequestTests(TestCase):
    """Неправильные параметры — это ответ 4xx, а не ошибка 500 (тестовый клиент сам поднимает исключение из view)."""

    def setUp(self):
        cache.clear()
        self.admin = DBUser.objects.create_superuser("boss", "boss@example.com", PASSWORD)
        self.connection = DBConnection.objects.create(name="prod", host="db.internal", port=5432, database="app", username="reader", password="stored-secret", created_user=self.admin)
        self.admin.connections.add(self.connection)
        DBPaginationSettings.objects.get_or_create(size=10)
        self.client.post("/login/", {"identifier": "boss", "password": PASSWORD, "session_duration": "1"})

        def refuse(*_args, **_kwargs):
            # Новое исключение каждый раз: у общего след вызовов рос бы с каждым запросом, и журнал занимал сотни тысяч строк.
            raise psycopg2.OperationalError("соединение отклонено")

        views = "db_statistics.views"
        replacements = {
            f"{views}.pool._connect_to_any_address": {"side_effect": refuse},
            f"{views}.administration._rate_limit_exceeded": {"return_value": False},
            f"{views}.additional._rate_limit_exceeded": {"return_value": False},
            # Настоящая фоновая задача работала бы с базой одновременно со следующими тестами.
            f"{views}.reports._submit_report_job": {},
            f"{views}.administration._submit_maintenance_job": {},
        }
        for target, options in replacements.items():
            patcher = mock.patch(target, **options)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, path, payload):
        return self.client.post(path, json.dumps(payload), content_type="application/json")

    def test_every_address_survives_strange_values(self):
        skipped = {"page_not_found", "logout", "delete_connection", "login"}
        for pattern in urlpatterns:
            if pattern.name in skipped:
                continue
            path = f"/{pattern.pattern}"
            for value in STRANGE_VALUES:
                with self.subTest(path=path, value=value):
                    self.assertNotEqual(self._post(path, {"id": self.connection.pk, **dict.fromkeys(FIELDS, value)}).status_code, 500)
                    self.assertNotEqual(self._post(path, {"id": value}).status_code, 500)

    def test_every_query_parameter_survives_strange_values(self):
        for path in ("/audit/events/", "/favorites/", "/reports/database.pdf"):
            for field in GET_FIELDS:
                for value in STRANGE_VALUES:
                    if value == "\ud800":
                        continue  # такого символа не бывает в адресе
                    with self.subTest(path=path, field=field, value=value):
                        self.assertNotEqual(self.client.get(path, {field: str(value)}).status_code, 500)

    def test_connection_fields_of_wrong_type(self):
        fields = {"name": "new", "host": "db.internal", "port": 5432, "database": "app", "user": "reader", "password": "x"}
        for path in ("/connections/", "/connections/test/"):
            for field in fields:
                for value in STRANGE_VALUES:
                    with self.subTest(path=path, field=field, value=value):
                        self.assertNotEqual(self._post(path, {**fields, field: value}).status_code, 500)

    def test_editing_into_a_duplicate_is_explained(self):
        fields = {"host": "db.internal", "port": 5432, "database": "app", "user": "reader", "password": "x"}
        second = self._post("/connections/", {"name": "second", **fields}).json()["connection"]

        response = self._post("/connections/", {"id": second["id"], "name": "prod", **fields})

        self.assertEqual(response.status_code, 400)
        self.assertIn("уже есть", response.json()["message"])

    def test_blank_required_fields_are_rejected(self):
        fields = {"name": "new", "host": "db.internal", "port": 5432, "database": "app", "user": "reader", "password": "x"}
        for path in ("/connections/", "/connections/test/"):
            for field in ("name", "host", "database", "user"):
                self.assertEqual(self._post(path, {**fields, field: "  "}).status_code, 400, (path, field))

    def test_login_with_impossible_session_duration(self):
        self.client.post("/logout/")
        for value in ("Infinity", "-Infinity", "NaN", "1e999999"):
            self.assertEqual(self.client.post("/login/", {"identifier": "boss", "password": PASSWORD, "session_duration": value}).status_code, 200, value)

    def test_pagination_setting_id_must_exist(self):
        for value in ("abc", 10**30, [1]):
            self.assertEqual(self._post("/settings/pagination/", {"id": value, "size": 20}).status_code, 404)
