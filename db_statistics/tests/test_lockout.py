from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from db_statistics.auth_backends import LockoutAwareModelBackend, begin_login_attempt, clear_login_failures, client_address, confirm_failed_login
from db_statistics.models import DBAudit, DBLoginAttempt, DBUser

PASSWORD = "correct-horse-battery"
ADDRESS = "127.0.0.1"


@override_settings(LOGIN_MAX_FAILED_ATTEMPTS=3, LOGIN_LOCKOUT_SECONDS=600)
class LoginLockoutTests(TestCase):
    def setUp(self):
        self.user = DBUser.objects.create_user(login="analyst", email="analyst@example.com", password=PASSWORD)

    def _post_login(self, password, **headers):
        return self.client.post(reverse("login"), {"identifier": "analyst", "password": password, "session_duration": "1"}, **headers)

    def _lock_until(self, moment):
        DBLoginAttempt.objects.create(user=self.user, address=ADDRESS, failed=3, last_attempt=timezone.now(), lockout_until=moment)

    def _request(self):
        return RequestFactory().post("/admin/login/")

    def test_wrong_passwords_from_one_address_do_not_lock_others(self):
        for _ in range(settings.LOGIN_MAX_FAILED_ATTEMPTS + 2):
            self._post_login("wrong-password", REMOTE_ADDR="203.0.113.7")

        self.assertEqual(self._post_login(PASSWORD, REMOTE_ADDR="203.0.113.7").status_code, 200)
        self.assertEqual(self._post_login(PASSWORD, REMOTE_ADDR="198.51.100.2").status_code, 302)

    @override_settings(LOGIN_MAX_FAILED_ATTEMPTS_ALL_CLIENTS=6)
    def test_guessing_from_many_addresses_is_limited(self):
        for number in range(6):
            self._post_login("wrong-password", REMOTE_ADDR=f"203.0.113.{number}")

        self.assertEqual(self._post_login(PASSWORD).status_code, 200)

    def test_ipv6_network_counts_as_one_client(self):
        for number in range(3):
            self._post_login("wrong-password", REMOTE_ADDR=f"2001:db8::{number + 1}")

        self.assertEqual(self._post_login(PASSWORD, REMOTE_ADDR="2001:db8::ffff").status_code, 200)

    def test_proxy_header_is_trusted_only_when_configured(self):
        request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="1.1.1.1, 10.0.0.9")
        self.assertEqual(client_address(request), ADDRESS)
        with override_settings(CLIENT_ADDRESS_HEADER="HTTP_X_FORWARDED_FOR"):
            self.assertEqual(client_address(request), "10.0.0.9")

    def test_client_address_forms(self):
        for address, expected in (("::ffff:10.0.0.1", "10.0.0.1"), ("1.2.3.4:555", "1.2.3.4"), ("[2001:db8::1]:555", "2001:db8::1"), ("2001:db8::1", "2001:db8::1"), ("unknown", "—")):
            self.assertEqual(client_address(RequestFactory().get("/", REMOTE_ADDR=address)), expected)

    def test_old_failures_are_forgotten(self):
        DBLoginAttempt.objects.create(user=self.user, address=ADDRESS, failed=2, last_attempt=timezone.now() - timedelta(hours=1))

        self.assertEqual(begin_login_attempt(self.user, ADDRESS), (1, None))

    def test_attempts_lock_after_threshold(self):
        for expected_attempt in (1, 2):
            attempt, _lockout_until = begin_login_attempt(self.user, ADDRESS)
            self.assertEqual(attempt, expected_attempt)
            self.assertIsNone(confirm_failed_login(self.user, ADDRESS, attempt))

        attempt, _lockout_until = begin_login_attempt(self.user, ADDRESS)
        lockout_until = confirm_failed_login(self.user, ADDRESS, attempt)

        self.assertEqual(attempt, 3)
        self.assertIsNotNone(lockout_until)
        self.assertGreater(DBLoginAttempt.objects.get().lockout_until, timezone.now())

    def test_parallel_attempts_do_not_share_one_counter_value(self):
        # Параллельные запросы загрузили пользователя до того, как хоть один сохранил счётчик.
        copies = [DBUser.objects.get(pk=self.user.pk) for _ in range(5)]

        with mock.patch("db_statistics.auth_backends.CONCURRENT_ATTEMPTS_WAIT_SECONDS", 0.2):
            attempts = [begin_login_attempt(copy, ADDRESS)[0] for copy in copies]

        self.assertEqual(attempts, [1, 2, 3, 0, 0])

    def test_attempt_waits_for_correct_password_checked_in_parallel(self):
        copies = [DBUser.objects.get(pk=self.user.pk) for _ in range(4)]
        for copy in copies[:3]:
            begin_login_attempt(copy, ADDRESS)

        # Пока четвёртый запрос ждёт, один из первых трёх подтверждает верный пароль.
        with mock.patch("db_statistics.auth_backends.time.sleep", side_effect=lambda _seconds: clear_login_failures(copies[0], ADDRESS)):
            self.assertEqual(begin_login_attempt(copies[3], ADDRESS), (1, None))

    def test_django_admin_logins_are_audited(self):
        for password in ("wrong-password", PASSWORD):
            DBUser.objects.filter(pk=self.user.pk).update(is_staff=True, is_superuser=True)
            self.client.post("/admin/login/", {"username": "analyst", "password": password}, secure=True)

        events = list(DBAudit.objects.filter(action_type="login").order_by("pk").values_list("info", flat=True))
        self.assertEqual(len(events), 2, events)
        self.assertIn("Неудачная попытка входа в Django admin", events[0])
        self.assertIn("Вход в Django admin", events[1])

    def test_clear_login_failures_resets_counter_and_lockout(self):
        begin_login_attempt(self.user, ADDRESS)

        clear_login_failures(self.user, ADDRESS)

        self.assertFalse(DBLoginAttempt.objects.exists())

    def test_admin_backend_refuses_user_locked_by_login_form(self):
        for _ in range(settings.LOGIN_MAX_FAILED_ATTEMPTS):
            self._post_login("wrong-password")

        self.assertGreater(DBLoginAttempt.objects.get().lockout_until, timezone.now())
        # Даже верный пароль не пускает, пока блокировка действует — в том числе через Django admin.
        self.assertIsNone(LockoutAwareModelBackend().authenticate(self._request(), username="analyst", password=PASSWORD))

    def test_login_form_refuses_correct_password_during_lockout(self):
        self._lock_until(timezone.now() + timedelta(minutes=5))

        response = self._post_login(PASSWORD)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(self.client.session.get(settings.SESSION_USER_ID_KEY))

    def test_failed_login_form_attempt_is_audited_with_attempt_number(self):
        self._post_login("wrong-password")

        audit = DBAudit.objects.filter(action_type="login").latest("created")
        self.assertIn("попытка №1", audit.info)

    def test_successful_login_clears_previous_failures(self):
        begin_login_attempt(self.user, ADDRESS)

        response = self._post_login(PASSWORD)

        self.assertRedirects(response, reverse("home"), fetch_redirect_response=False)
        self.assertFalse(DBLoginAttempt.objects.exists())

    def test_backend_does_not_lock_when_lockout_window_already_passed(self):
        self._lock_until(timezone.now() - timedelta(seconds=1))

        with mock.patch("db_statistics.auth_backends.timezone.now", return_value=timezone.now()):
            user = LockoutAwareModelBackend().authenticate(self._request(), username="analyst", password=PASSWORD)

        self.assertEqual(user, self.user)
