import time
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.db import transaction
from django.utils import timezone

from db_statistics.models import DBUser

# Сколько ждать, пока закончатся параллельные проверки пароля того же пользователя.
CONCURRENT_ATTEMPTS_WAIT_SECONDS = 3


def begin_login_attempt(user):
    """Занимает попытку входа ДО проверки пароля. Возвращает (номер попытки, момент окончания блокировки или None).

    Номер 0 — вход заблокирован, пароль проверять нельзя. Попытка занимается заранее и в одной транзакции:
    иначе параллельные запросы читали бы один и тот же счётчик, и вместо LOGIN_MAX_FAILED_ATTEMPTS паролей
    проверялись бы десятки. После проверки вызывается clear_login_failures или confirm_failed_login.

    Все попытки заняты, а блокировки нет — значит, пароли ещё проверяются в других запросах. Они могут быть
    и верными, поэтому запрос ждёт результата, а не объявляет блокировку.
    """
    deadline = time.monotonic() + CONCURRENT_ATTEMPTS_WAIT_SECONDS
    while True:
        with transaction.atomic():
            user.refresh_from_db(fields=["failed_login_attempts", "lockout_until"])
            if user.lockout_until and user.lockout_until > timezone.now():
                return 0, user.lockout_until
            if user.failed_login_attempts < settings.LOGIN_MAX_FAILED_ATTEMPTS:
                user.failed_login_attempts += 1
                user.lockout_until = None
                user.save(update_fields=["failed_login_attempts", "lockout_until"])
                return user.failed_login_attempts, None
            if time.monotonic() > deadline:
                # Проверявший процесс, видимо, упал, не освободив попытку.
                return 0, _lock(user)
        time.sleep(0.1)


def _lock(user):
    user.failed_login_attempts = 0
    user.lockout_until = timezone.now() + timedelta(seconds=settings.LOGIN_LOCKOUT_SECONDS)
    user.save(update_fields=["failed_login_attempts", "lockout_until"])
    return user.lockout_until


def confirm_failed_login(user, attempt_number):
    """Пароль неверный. После последней попытки блокирует вход и возвращает момент окончания блокировки.

    Попытки считают и view входа, и backend (Django admin) этими функциями, поэтому пороги не могут разойтись.
    """
    return _lock(user) if attempt_number >= settings.LOGIN_MAX_FAILED_ATTEMPTS else None


def clear_login_failures(user):
    """Сбрасывает счётчик неудачных попыток и блокировку после успешного входа."""
    if user.failed_login_attempts or user.lockout_until:
        user.failed_login_attempts = 0
        user.lockout_until = None
        user.save(update_fields=["failed_login_attempts", "lockout_until"])


class LockoutAwareModelBackend(ModelBackend):
    """Обычная аутентификация Django с той же блокировкой, что и в views.additional.login.

    Без этого Django admin (`/admin/login/`) обходил бы блокировку по неудачным
    попыткам входа стороной: она реализована только в собственном login()
    приложения, а не на уровне authenticate(), которым пользуется admin.
    Состояние (failed_login_attempts/lockout_until) общее с обычным входом —
    заблокированный пользователь не может войти ни туда, ни туда.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(DBUser.USERNAME_FIELD)
        if username is None or password is None:
            return None
        try:
            user = DBUser._default_manager.get_by_natural_key(username)
        except DBUser.DoesNotExist:
            # Матчит время выполнения с "пользователь найден", как и обычный ModelBackend.
            DBUser().set_password(password)
            return None

        attempt_number, _lockout_until = begin_login_attempt(user)
        if not attempt_number:
            return None

        if user.check_password(password) and self.user_can_authenticate(user):
            clear_login_failures(user)
            return user

        confirm_failed_login(user, attempt_number)
        from db_statistics.views.audit import _write_audit

        # Отказы заблокированному сюда не доходят: иначе журнал можно было бы засорить без входа.
        _write_audit("login", f"Неудачная попытка входа в Django admin: login={user.login}; попытка №{attempt_number}", db_user=user)
        return None
