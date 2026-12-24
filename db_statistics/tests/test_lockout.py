from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from db_statistics.auth_backends import LockoutAwareModelBackend, begin_login_attempt, clear_login_failures, confirm_failed_login
from db_statistics.models import DBAudit, DBUser

PASSWORD = "correct-horse-battery"


@override_settings(LOGIN_MAX_FAILED_ATTEMPTS=3, LOGIN_LOCKOUT_SECONDS=600)
class LoginLockoutTests(TestCase):
    def setUp(self):
        self.user = DBUser.objects.create_user(login="analyst", email="analyst@example.com", password=PASSWORD)

    def _post_login(self, password):
        return self.client.post(reverse("login"), {"identifier": "analyst", "password": password, "session_duration": "1"})

    def test_attempts_lock_after_threshold(self):
        for expected_attempt in (1, 2):
            attempt, _lockout_until = begin_login_attempt(self.user)
            self.assertEqual(attempt, expected_attempt)
            self.assertIsNone(confirm_failed_login(self.user, attempt))

        attempt, _lockout_until = begin_login_attempt(self.user)
        lockout_until = confirm_failed_login(self.user, attempt)

        self.assertEqual(attempt, 3)
        self.assertIsNotNone(lockout_until)
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 0)
        self.assertGreater(self.user.lockout_until, timezone.now())

    def test_parallel_attempts_do_not_share_one_counter_value(self):
        # Параллельные запросы загрузили пользователя до того, как хоть один сохранил счётчик.
        copies = [DBUser.objects.get(pk=self.user.pk) for _ in range(5)]

        with mock.patch("db_statistics.auth_backends.CONCURRENT_ATTEMPTS_WAIT_SECONDS", 0.2):
            attempts = [begin_login_attempt(copy)[0] for copy in copies]

        self.assertEqual(attempts, [1, 2, 3, 0, 0])

    def test_attempt_waits_for_correct_password_checked_in_parallel(self):
        copies = [DBUser.objects.get(pk=self.user.pk) for _ in range(4)]
        for copy in copies[:3]:
            begin_login_attempt(copy)

        # Пока четвёртый запрос ждёт, один из первых трёх подтверждает верный пароль.
        with mock.patch("db_statistics.auth_backends.time.sleep", side_effect=lambda _seconds: clear_login_failures(copies[0])):
            self.assertEqual(begin_login_attempt(copies[3]), (1, None))

    def test_django_admin_logins_are_audited(self):
        for password in ("wrong-password", PASSWORD):
            DBUser.objects.filter(pk=self.user.pk).update(is_staff=True, is_superuser=True)
            self.client.post("/admin/login/", {"username": "analyst", "password": password}, secure=True)

        events = list(DBAudit.objects.filter(action_type="login").order_by("pk").values_list("info", flat=True))
        self.assertEqual(len(events), 2, events)
        self.assertIn("Неудачная попытка входа в Django admin", events[0])
        self.assertIn("Вход в Django admin", events[1])

    def test_clear_login_failures_resets_counter_and_lockout(self):
        begin_login_attempt(self.user)

        clear_login_failures(self.user)

        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 0)
        self.assertIsNone(self.user.lockout_until)

    def test_admin_backend_refuses_user_locked_by_login_form(self):
        for _ in range(settings.LOGIN_MAX_FAILED_ATTEMPTS):
            self._post_login("wrong-password")

        self.user.refresh_from_db()
        self.assertGreater(self.user.lockout_until, timezone.now())
        # Даже верный пароль не пускает, пока блокировка действует — в том числе через Django admin.
        self.assertIsNone(LockoutAwareModelBackend().authenticate(None, username="analyst", password=PASSWORD))

    def test_login_form_refuses_correct_password_during_lockout(self):
        DBUser.objects.filter(pk=self.user.pk).update(lockout_until=timezone.now() + timedelta(minutes=5))

        response = self._post_login(PASSWORD)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(self.client.session.get(settings.SESSION_USER_ID_KEY))

    def test_failed_login_form_attempt_is_audited_with_attempt_number(self):
        self._post_login("wrong-password")

        audit = DBAudit.objects.filter(action_type="login").latest("created")
        self.assertIn("попытка №1", audit.info)

    def test_successful_login_clears_previous_failures(self):
        begin_login_attempt(self.user)

        response = self._post_login(PASSWORD)

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 0)

    def test_backend_does_not_lock_when_lockout_window_already_passed(self):
        DBUser.objects.filter(pk=self.user.pk).update(lockout_until=timezone.now() - timedelta(seconds=1))

        with mock.patch("db_statistics.auth_backends.timezone.now", return_value=timezone.now()):
            user = LockoutAwareModelBackend().authenticate(None, username="analyst", password=PASSWORD)

        self.assertEqual(user, self.user)
