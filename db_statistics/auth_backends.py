"""Вход с защитой от подбора пароля: общая для формы входа приложения и Django admin.

Неудачные попытки считаются отдельно для каждой пары «пользователь — адрес клиента»: иначе любой, кто знает логин,
держал бы администратора заблокированным, присылая неверные пароли. Подбор с многих адресов ограничивает общий предел.
"""

import ipaddress
import time
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from db_statistics.models import DBLoginAttempt, DBUser

# Сколько ждать, пока закончатся параллельные проверки пароля того же пользователя.
CONCURRENT_ATTEMPTS_WAIT_SECONDS = 3


def client_address(request):
    """Адрес клиента. Заголовку прокси приложение верит, только если он назван в CLIENT_ADDRESS_HEADER: иначе его подделал бы клиент."""
    if request is None:
        return "—"
    address = request.META.get("REMOTE_ADDR", "")
    if settings.CLIENT_ADDRESS_HEADER:
        # Прокси дописывает адрес в конец, всё левее прислал сам клиент.
        address = request.META.get(settings.CLIENT_ADDRESS_HEADER, "").split(",")[-1].strip() or address
    if address.count(":") == 1 or address.startswith("["):
        # Некоторые прокси добавляют порт: 1.2.3.4:555 или [2001:db8::1]:555.
        address = address.rpartition(":")[0].strip("[]") if not address.endswith("]") else address.strip("[]")
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return "—"
    # Сервер, который слушает [::], видит клиентов IPv4 как ::ffff:1.2.3.4: все они попали бы в одну сеть /64.
    return str(getattr(parsed, "ipv4_mapped", None) or parsed)


def _attempt_key(address):
    """Одному клиенту IPv6 обычно выдают целую сеть /64, поэтому попытки считаются на сеть."""
    if ":" in address:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return address


def begin_login_attempt(user, address):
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
            now = timezone.now()
            window_start = now - timedelta(seconds=settings.LOGIN_LOCKOUT_SECONDS)
            attempt, _created = DBLoginAttempt.objects.get_or_create(user=user, address=_attempt_key(address), defaults={"last_attempt": now})
            if attempt.lockout_until and attempt.lockout_until > now:
                return 0, attempt.lockout_until
            if attempt.lockout_until or attempt.last_attempt < window_start:
                attempt.failed = 0
                attempt.lockout_until = None
            total = DBLoginAttempt.objects.filter(user=user, last_attempt__gte=window_start).exclude(pk=attempt.pk).aggregate(total=Sum("failed"))["total"] or 0
            if total >= settings.LOGIN_MAX_FAILED_ATTEMPTS_ALL_CLIENTS:
                return 0, now + timedelta(seconds=settings.LOGIN_LOCKOUT_SECONDS)
            if attempt.failed < settings.LOGIN_MAX_FAILED_ATTEMPTS:
                attempt.failed += 1
                attempt.last_attempt = now
                attempt.save()
                return attempt.failed, None
            if time.monotonic() > deadline:
                # Проверявший процесс, видимо, упал, не освободив попытку.
                return 0, _lock(attempt)
        time.sleep(0.1)


def _lock(attempt):
    attempt.lockout_until = timezone.now() + timedelta(seconds=settings.LOGIN_LOCKOUT_SECONDS)
    attempt.save(update_fields=["lockout_until"])
    return attempt.lockout_until


def confirm_failed_login(user, address, attempt_number):
    """Пароль неверный. После последней попытки блокирует вход с этого адреса и возвращает момент окончания блокировки.

    Попытки считают и view входа, и backend (Django admin) этими функциями, поэтому пороги не могут разойтись.
    """
    if attempt_number < settings.LOGIN_MAX_FAILED_ATTEMPTS:
        return None
    return _lock(DBLoginAttempt.objects.get_or_create(user=user, address=_attempt_key(address), defaults={"last_attempt": timezone.now()})[0])


def clear_login_failures(user, address):
    """Забывает неудачные попытки с этого адреса после успешного входа."""
    DBLoginAttempt.objects.filter(user=user, address=_attempt_key(address)).delete()


class LockoutAwareModelBackend(ModelBackend):
    """Обычная аутентификация Django с той же блокировкой, что и в views.additional.login.

    Без этого Django admin (`/admin/login/`) обходил бы блокировку по неудачным
    попыткам входа стороной: она реализована только в собственном login()
    приложения, а не на уровне authenticate(), которым пользуется admin.
    Счётчики (DBLoginAttempt) общие с обычным входом: заблокированный адрес не войдёт
    ни туда, ни туда.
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

        address = client_address(request)
        attempt_number, _lockout_until = begin_login_attempt(user, address)
        if not attempt_number:
            return None

        if user.check_password(password) and self.user_can_authenticate(user):
            clear_login_failures(user, address)
            return user

        confirm_failed_login(user, address, attempt_number)
        from db_statistics.views.audit import _write_audit

        # Отказы заблокированному сюда не доходят: иначе журнал можно было бы засорить без входа.
        _write_audit("login", f"Неудачная попытка входа в Django admin: login={user.login}; попытка №{attempt_number}; клиент: {address}", db_user=user)
        return None
