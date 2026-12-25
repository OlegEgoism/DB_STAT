import psycopg2
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, F, Q, Value, When
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone, translation
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from db_statistics.auth_backends import begin_login_attempt, clear_login_failures, client_address, confirm_failed_login
from db_statistics.cleanup import cleanup_if_due
from db_statistics.job_recovery import cancel_queued_jobs
from db_statistics.models import DBAudit, DBConnection, DBFavorite, DBPaginationSettings, DBUser
from db_statistics.views.audit import AUDIT_ACTION_LABELS_EN, _audit_action_label, _audit_username, _connection_audit_info, _favorite_audit_info, _write_audit
from db_statistics.views.auth import (
    _available_connections,
    _can_manage_connections,
    _connection_delete_permission_error,
    _connection_edit_permission_error,
    _connection_permission_error,
    _current_db_user,
    _destructive_action_permission_error,
    _get_connection_for_request,
    _rate_limit_exceeded,
    _rate_limit_response,
    _recent_actions_exceeded,
    _session_duration_seconds,
)
from db_statistics.views.helpers import _connection_to_dict, _read_json_body
from db_statistics.views.pagination import MAX_PAGE, _pagination_page_sizes
from db_statistics.views.pool import _close_connection_pools_for, _safe_db_error_message, _test_connection_params
from db_statistics.views.sidebar import _available_sidebar_tabs_for_user, _normalize_sidebar_sections, _normalize_sidebar_tabs, _sidebar_settings_audit_info, _sidebar_settings_for_user, _sidebar_settings_values_for_user, _user_payload


def page_not_found(request, exception=None):
    """Показывает фирменную страницу для неизвестных адресов"""
    return render(request, "404.html", status=404)


@require_http_methods(["GET"])
def healthz(request):
    """Лёгкая проверка живости процесса для Docker HEALTHCHECK/оркестратора.

    Намеренно не обращается ни к служебной SQLite, ни к целевым БД — задача
    пробы только подтвердить, что WSGI-процесс жив и отвечает на HTTP.
    """
    return JsonResponse({"status": "ok"})


def _session_remaining_seconds(request):
    return max(int(request.session.get(settings.SESSION_EXPIRES_AT_KEY, 0) - timezone.now().timestamp()), 0)


@ensure_csrf_cookie
def home(request):
    """Главная страница мониторинга БД"""
    db_user = _current_db_user(request)
    if not db_user:
        return redirect("login")
    pagination_page_sizes = _pagination_page_sizes()
    pagination_default_page_size = settings.PAGINATION_DEFAULT_PAGE_SIZE if settings.PAGINATION_DEFAULT_PAGE_SIZE in pagination_page_sizes else pagination_page_sizes[0]
    return render(
        request,
        "home.html",
        {
            "db_user": db_user,
            "db_user_payload": _user_payload(db_user),
            "user_can_manage_connections": db_user.role == settings.ADMIN_ROLE,
            "pagination_config": {"default": pagination_default_page_size, "options": pagination_page_sizes},
            "session_remaining_seconds": _session_remaining_seconds(request),
        },
    )


def _lockout_message(lockout_until):
    """Формирует сообщение о временной блокировке входа"""
    remaining_seconds = int((lockout_until - timezone.now()).total_seconds())
    remaining_minutes = max(1, -(-remaining_seconds // 60))
    return _("Слишком много неверных попыток. Повторите через {minutes} мин.").format(minutes=remaining_minutes)


@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
def login(request):
    """Авторизует пользователя и создаёт ограниченную по времени сессию"""
    db_user = _current_db_user(request)
    if db_user:
        return redirect("home")

    error = ""
    identifier_value = ""
    session_duration_value = str(settings.DEFAULT_SESSION_DURATION_HOURS)
    if request.method == "POST":
        identifier_value = (request.POST.get("identifier") or "").strip()
        password_value = request.POST.get("password") or ""
        session_duration_value = (request.POST.get("session_duration") or str(settings.DEFAULT_SESSION_DURATION_HOURS)).strip()
        session_duration_seconds = _session_duration_seconds(session_duration_value)

        invalid_credentials_message = _("Неверный логин, почта или пароль")

        if session_duration_seconds is None:
            error = _("Время сессии должно быть от {min_minutes} минут до {max_hours} часов").format(min_minutes=settings.MIN_SESSION_DURATION_MINUTES, max_hours=settings.MAX_SESSION_DURATION_HOURS)
        else:
            candidate = DBUser.objects.filter(Q(login=identifier_value) | Q(email=identifier_value), is_active=True).first()
            attempt_number, lockout_until = begin_login_attempt(candidate, client_address(request)) if candidate else (0, None)
            if candidate and not attempt_number:
                error = _lockout_message(lockout_until)
            elif candidate and candidate.check_password(password_value):
                db_user = candidate
                clear_login_failures(db_user, client_address(request))
            else:
                error = invalid_credentials_message
                if not candidate:
                    # Та же работа, что и при проверке пароля: по времени ответа нельзя узнать, есть ли такой логин.
                    DBUser().set_password(password_value)
                else:
                    lockout_until = confirm_failed_login(candidate, client_address(request), attempt_number)
                    if lockout_until:
                        error = _lockout_message(lockout_until)
                    _write_audit("login", f"Неудачная попытка входа: login={candidate.login}; email={candidate.email}; попытка №{attempt_number}; клиент: {client_address(request)}", db_user=candidate)

        if not error and db_user:
            request.session.cycle_key()
            request.session[settings.SESSION_USER_ID_KEY] = db_user.pk
            request.session[settings.SESSION_AUTH_HASH_KEY] = db_user.get_session_auth_hash()
            request.session[settings.SESSION_EXPIRES_AT_KEY] = int(timezone.now().timestamp()) + session_duration_seconds
            request.session.set_expiry(session_duration_seconds)
            # В этом же запросе мог быть закэширован «нет пользователя» до входа.
            request.__dict__.pop("_db_stat_current_user", None)
            cleanup_if_due()
            _write_audit("login", f"Пользователь вошёл в приложение: login={db_user.login}; email={db_user.email}; role={db_user.role}; session_duration={session_duration_seconds}s; клиент: {client_address(request)}", db_user=db_user)
            return redirect("home")

    return render(
        request,
        "login.html",
        {
            "error": error,
            "session_expired": "expired" in request.GET and not error,
            "identifier_value": identifier_value,
            "session_duration_value": session_duration_value,
            "min_session_duration_hours": "0.1667",
            "min_session_duration_minutes": settings.MIN_SESSION_DURATION_MINUTES,
            "max_session_duration_hours": settings.MAX_SESSION_DURATION_HOURS,
        },
    )


@require_http_methods(["POST"])
def logout(request):
    """Завершает пользовательскую сессию и записывает событие аудита"""
    db_user = _current_db_user(request)
    username = _audit_username(db_user)
    if db_user:
        audit_info = f"Пользователь вышел из приложения: login={db_user.login}; email={db_user.email}; role={db_user.role}"
    else:
        audit_info = "Выход из приложения: активный пользователь не найден"
    _write_audit("logout", audit_info, db_user=db_user, username=username)
    request.session.flush()
    return redirect("login")


@require_http_methods(["GET", "POST"])
def sidebar_settings(request):
    """Получает или сохраняет персональные настройки бокового меню"""
    db_user = _current_db_user(request)
    if not db_user:
        return JsonResponse({"ok": False, "message": "Требуется вход в приложение"}, status=401)

    sidebar_prefs = _sidebar_settings_for_user(db_user)
    current_tabs, current_section_order = _sidebar_settings_values_for_user(sidebar_prefs, db_user)
    available_tabs = _available_sidebar_tabs_for_user(db_user)
    if request.method == "GET":
        return JsonResponse({"ok": True, "available_tabs": available_tabs, "visible_tabs": current_tabs, "section_order": current_section_order})

    payload = _read_json_body(request)
    previous_tabs = current_tabs
    visible_tabs = _normalize_sidebar_tabs(payload.get("visible_tabs"))
    visible_tabs = [tab_id for tab_id in visible_tabs if tab_id in available_tabs]
    section_order = _normalize_sidebar_sections(payload.get("section_order"))
    sidebar_prefs.visible_tabs = {"visible_tabs": visible_tabs, "section_order": section_order, "known_tabs": settings.SIDEBAR_TAB_IDS.copy()}
    sidebar_prefs.save(update_fields=["visible_tabs", "updated"])
    _write_audit("sidebar_settings", _sidebar_settings_audit_info(db_user, visible_tabs, previous_tabs), db_user=db_user)
    return JsonResponse({"ok": True, "available_tabs": available_tabs, "visible_tabs": visible_tabs, "section_order": section_order})


def _pagination_setting_or_404(setting_id):
    try:
        return get_object_or_404(DBPaginationSettings, pk=setting_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise Http404("Некорректный идентификатор размера страницы") from exc


@require_http_methods(["GET", "POST", "DELETE"])
def pagination_settings(request):
    """Управляет вариантами размера страниц для администратора приложения."""
    db_user = _current_db_user(request)
    if not db_user or db_user.role != settings.ADMIN_ROLE:
        return JsonResponse({"ok": False, "message": "Доступ разрешён только администратору"}, status=403)

    if request.method == "GET":
        return JsonResponse({"ok": True, "settings": list(DBPaginationSettings.objects.values("id", "size")), "max_records": DBPaginationSettings.MAX_RECORDS})

    payload = _read_json_body(request)
    setting_id = payload.get("id")
    if request.method == "DELETE":
        pagination_setting = _pagination_setting_or_404(setting_id)
        if DBPaginationSettings.objects.count() <= 1:
            return JsonResponse({"ok": False, "message": "Должен остаться хотя бы один размер страницы"}, status=400)
        pagination_setting.delete()
        return JsonResponse({"ok": True})

    try:
        size = int(payload.get("size"))
    except (TypeError, ValueError, OverflowError):
        return JsonResponse({"ok": False, "message": "Укажите корректный размер страницы"}, status=400)
    pagination_setting = _pagination_setting_or_404(setting_id) if setting_id else DBPaginationSettings()
    pagination_setting.size = size
    try:
        pagination_setting.save()
    except ValidationError as error:
        return JsonResponse({"ok": False, "message": "; ".join(error.messages)}, status=400)
    return JsonResponse({"ok": True, "setting": {"id": pagination_setting.pk, "size": size}}, status=200 if setting_id else 201)


@require_http_methods(["GET", "POST"])
def favorites(request):
    """Возвращает избранное пользователя или изменяет состояние одного объекта"""
    db_user = _current_db_user(request)
    if not db_user:
        return JsonResponse({"ok": False, "message": "Требуется вход в приложение"}, status=401)

    payload = request.GET if request.method == "GET" else _read_json_body(request)
    connection_id = payload.get("id")
    if not connection_id:
        return JsonResponse({"ok": False, "message": "Подключение не выбрано"}, status=400)
    connection = _get_connection_for_request(request, connection_id)
    queryset = DBFavorite.objects.filter(user=db_user, connection=connection)
    if request.method == "GET":
        return JsonResponse({"ok": True, "favorites": [{"object_type": item.object_type, "object_key": item.object_key} for item in queryset]})

    object_type = str(payload.get("object_type") or "").strip()
    # Не обрезается: у функции без аргументов ключ кончается разделителем, а имя таблицы может кончаться пробелом.
    object_key = str(payload.get("object_key") or "")
    valid_types = {value for value, _label in DBFavorite.OBJECT_TYPES}
    if object_type not in valid_types or not object_key.strip() or len(object_key) > 512:
        return JsonResponse({"ok": False, "message": "Некорректный объект избранного"}, status=400)
    item = {"user": db_user, "connection": connection, "object_type": object_type, "object_key": object_key}
    is_favorite = payload.get("is_favorite")
    if not isinstance(is_favorite, bool):
        is_favorite = not DBFavorite.objects.filter(**item).exists()
    is_changed = DBFavorite.objects.get_or_create(**item)[1] if is_favorite else bool(DBFavorite.objects.filter(**item).delete()[0])
    if is_changed:
        action_type, action = ("favorite_add", "Объект добавлен в избранные объекты") if is_favorite else ("favorite_remove", "Объект удалён из избранных объектов")
        _write_audit(action_type, _favorite_audit_info(action, connection, object_type, object_key), db_user=db_user)
    return JsonResponse({"ok": True, "is_favorite": is_favorite, "object_type": object_type, "object_key": object_key})


@require_http_methods(["POST"])
def language_settings(request):
    """Сохраняет выбранный язык интерфейса в стандартной cookie Django"""
    payload = _read_json_body(request)
    language = str(payload.get("language", "")).lower()
    if language not in settings.SUPPORTED_LANGUAGES:
        return JsonResponse({"ok": False, "message": _("Поддерживаются только языки RU и EN")}, status=400)

    translation.activate(language)
    response = JsonResponse({"ok": True, "language": language})
    response.set_cookie(settings.LANGUAGE_COOKIE_NAME, language, max_age=60 * 60 * 24 * 365, samesite="Lax")
    return response


@require_http_methods(["GET"])
def audit_events(request):
    """Возвращает отфильтрованные события журнала аудита"""
    permission_error = _destructive_action_permission_error(request)
    if permission_error:
        return permission_error

    action_type = (request.GET.get("action_type") or "").strip()
    username = (request.GET.get("username") or "").strip()
    created_from_value = (request.GET.get("created_from") or "").strip()
    created_to_value = (request.GET.get("created_to") or "").strip()
    sort = (request.GET.get("sort") or "created").strip()
    direction = (request.GET.get("direction") or "desc").strip().lower()
    available_actions = [{"value": value, "label": label} for value, label in DBAudit.ACTION_TYPES]
    available_sorts = {"created", "username", "action_type", "info"}
    if sort not in available_sorts or direction not in {"asc", "desc"}:
        return JsonResponse({"ok": False, "message": "Некорректные параметры сортировки"}, status=400)

    date_bounds = {}
    for parameter, value in (("created_from", created_from_value), ("created_to", created_to_value)):
        if not value:
            continue
        try:
            parsed_value = parse_datetime(value)
        except ValueError:
            parsed_value = None
        if parsed_value is None:
            return JsonResponse({"ok": False, "message": "Некорректная дата и время"}, status=400)
        if timezone.is_naive(parsed_value):
            parsed_value = timezone.make_aware(parsed_value, timezone.get_current_timezone())
        date_bounds[parameter] = parsed_value

    if date_bounds.get("created_from") and date_bounds.get("created_to"):
        if date_bounds["created_from"] > date_bounds["created_to"]:
            return JsonResponse({"ok": False, "message": "Дата «с» не может быть позже даты «по»"}, status=400)

    audit_queryset = DBAudit.objects.all()
    # Список пользователей для фильтра меняется редко (только когда кто-то
    # первый раз выполняет действие под новым логином), а полный DISTINCT по
    # постоянно растущему журналу аудита — не самый дешёвый запрос на каждую
    # загрузку страницы. Короткий TTL достаточен для этого небольшого
    # рассинхрона и не требует инвалидации кэша при записи аудита.
    available_users = cache.get_or_set("db_audit_available_users", lambda: list(DBAudit.objects.order_by("username").values_list("username", flat=True).distinct()), timeout=300)
    if username:
        audit_queryset = audit_queryset.filter(username=username)
    if action_type:
        valid_action_types = {value for value, _label in DBAudit.ACTION_TYPES}
        if action_type not in valid_action_types:
            return JsonResponse({"ok": False, "message": "Неизвестный тип действия"}, status=400)
        audit_queryset = audit_queryset.filter(action_type=action_type)
    if date_bounds.get("created_from"):
        audit_queryset = audit_queryset.filter(created__gte=date_bounds["created_from"])
    if date_bounds.get("created_to"):
        audit_queryset = audit_queryset.filter(created__lte=date_bounds["created_to"])

    try:
        requested_page_size = int(request.GET.get("page_size") or settings.PAGINATION_DEFAULT_PAGE_SIZE)
    except ValueError:
        requested_page_size = settings.PAGINATION_DEFAULT_PAGE_SIZE
    pagination_page_sizes = _pagination_page_sizes()
    default_page_size = settings.PAGINATION_DEFAULT_PAGE_SIZE if settings.PAGINATION_DEFAULT_PAGE_SIZE in pagination_page_sizes else pagination_page_sizes[0]
    page_size = requested_page_size if requested_page_size in pagination_page_sizes else default_page_size
    try:
        page = min(max(int(request.GET.get("page") or 1), 1), MAX_PAGE)
    except ValueError:
        page = 1
    offset = (page - 1) * page_size
    order_by = sort
    if sort == "action_type":
        labels = AUDIT_ACTION_LABELS_EN if translation.get_language() == "en" else dict(DBAudit.ACTION_TYPES)
        action_label_order = Case(*[When(action_type=value, then=Value(label)) for value, label in labels.items()], default=F("action_type"), output_field=CharField())
        audit_queryset = audit_queryset.annotate(action_label_order=action_label_order)
        order_by = "action_label_order"
    audit_queryset = audit_queryset.order_by(f"-{order_by}" if direction == "desc" else order_by, "-id")
    total_count = audit_queryset.count()
    events = [
        {"id": audit.pk, "username": audit.username, "action_type": audit.action_type, "action_label": _audit_action_label(audit.action_type), "info": audit.info, "created": timezone.localtime(audit.created).strftime("%Y-%m-%d %H:%M:%S")}
        for audit in audit_queryset[offset : offset + page_size]
    ]
    return JsonResponse({"ok": True, "events": events, "actions": available_actions, "users": available_users, "page": page, "page_size": page_size, "total_count": total_count, "sort": sort, "direction": direction})


def _is_filled(value):
    return bool(str(value or "").strip())


def _needs_new_password(connection, payload, port):
    """Сохранённый пароль не отправляется на другой сервер: иначе его можно узнать, указав свой адрес."""
    return not payload.get("password") and (str(payload["host"]).strip(), port) != (connection.host, connection.port)


def _new_password_required_response():
    return JsonResponse({"ok": False, "message": "Адрес сервера изменён: введите пароль заново"}, status=400)


@require_http_methods(["GET", "POST"])
def connections(request):
    """Возвращает список или сохраняет подключение к базе данных."""
    if request.method == "GET":
        items = _available_connections(request).order_by("name", "host")
        return JsonResponse({"connections": [_connection_to_dict(item) for item in items], "session_remaining_seconds": _session_remaining_seconds(request)})

    if not _can_manage_connections(request):
        return _connection_permission_error()

    payload = _read_json_body(request)
    required_fields = ["name", "host", "port", "database", "user"]
    if any(not _is_filled(payload.get(field)) for field in required_fields):
        return JsonResponse({"ok": False, "message": "Заполните все обязательные поля"}, status=400)
    try:
        port = int(payload["port"])
    except (TypeError, ValueError, OverflowError):
        port = 0
    if not 1 <= port <= 65535:
        return JsonResponse({"ok": False, "message": "Порт должен быть целым числом от 1 до 65535"}, status=400)

    defaults = {"username": str(payload["user"]).strip(), "db_type": payload.get("db_type") or "PostgreSQL", "is_active": True}
    if payload.get("password"):
        defaults["password"] = payload["password"]

    db_user = _current_db_user(request)

    if payload.get("id"):
        connection = _get_connection_for_request(request, payload["id"])
        if not db_user or connection.created_user_id != db_user.pk:
            return _connection_edit_permission_error()
        if _needs_new_password(connection, payload, port):
            return _new_password_required_response()
        old_address = (connection.host, connection.port, connection.database)
        connection.name = str(payload["name"]).strip()
        connection.host = str(payload["host"]).strip()
        connection.port = port
        connection.database = str(payload["database"]).strip()
        for field, value in defaults.items():
            setattr(connection, field, value)
        try:
            with transaction.atomic():
                connection.save()
                if old_address != (connection.host, connection.port, connection.database):
                    # Операции из очереди предназначались прежнему серверу, история и события — тоже о нём.
                    cancel_queued_jobs(connection, "Адрес подключения изменён до начала операции: запустите её снова")
                    connection.metric_samples.all().delete()
                    connection.health_events.filter(resolved__isnull=True).update(resolved=timezone.now())
        except IntegrityError:
            return JsonResponse({"ok": False, "message": "Такое подключение уже есть: измените название, адрес, базу данных или пользователя"}, status=400)
        _write_audit("connection_update", _connection_audit_info("Изменение подключения", connection), db_user=_current_db_user(request))
        return JsonResponse({"ok": True, "created": False, "connection": _connection_to_dict(connection)})

    lookup = {"name": str(payload["name"]).strip(), "host": str(payload["host"]).strip(), "port": port, "database": str(payload["database"]).strip(), "username": defaults["username"]}
    existing_connection = DBConnection.objects.filter(**lookup).first()
    # Удаление стирает пароль и доступы. Подключение, отключённое в Django admin, их сохраняет и остаётся за создателем.
    was_deleted = bool(existing_connection and not existing_connection.is_active and not existing_connection.password and not existing_connection.dbuser_set.exists())
    # Подключение без создателя (его учётную запись удалили) достаётся только тому, у кого уже есть доступ: пароль в нём сохранён.
    owner_id = existing_connection.created_user_id if existing_connection else None
    is_own = db_user and (owner_id == db_user.pk or (owner_id is None and existing_connection and existing_connection.is_active and existing_connection.dbuser_set.filter(pk=db_user.pk).exists()))
    if existing_connection and not was_deleted and not is_own:
        return _connection_edit_permission_error()

    if was_deleted:
        # Запись удалённого подключения занимает уникальное имя, поэтому используется она же, но без прежних пароля и доступов.
        defaults = {"password": "", **defaults, "created_user": db_user}
        existing_connection.dbuser_set.clear()
    connection, created = DBConnection.objects.update_or_create(defaults=defaults, **lookup)
    created = created or was_deleted
    if db_user:
        if created or connection.created_user_id is None:
            connection.created_user = db_user
            connection.save(update_fields=["created_user", "updated"])
        db_user.connections.add(connection)
    _write_audit("connection_create" if created else "connection_update", _connection_audit_info("Создание подключения" if created else "Изменение подключения", connection), db_user=db_user)
    return JsonResponse({"ok": True, "created": created, "connection": _connection_to_dict(connection)}, status=201 if created else 200)


@require_http_methods(["POST"])
def test_connection(request):
    """Проверяет доступность нового или сохранённого подключения."""
    db_user = _current_db_user(request)
    rate_limit_key = f"rl:test_connection:{db_user.pk if db_user else request.META.get('REMOTE_ADDR', 'unknown')}"
    limit = (settings.RATE_LIMIT_TEST_CONNECTION_MAX, settings.RATE_LIMIT_TEST_CONNECTION_WINDOW_SECONDS)
    recent_tests = DBAudit.objects.filter(username=_audit_username(db_user), action_type="connection_test")
    if _rate_limit_exceeded(rate_limit_key, *limit) or _recent_actions_exceeded(recent_tests, *limit):
        return _rate_limit_response("проверка подключения")

    payload = _read_json_body(request)
    connection_id = payload.get("id")
    has_inline_connection_data = all(_is_filled(payload.get(field)) for field in ["name", "host", "port", "database", "user"])
    if (not connection_id or has_inline_connection_data) and not _can_manage_connections(request):
        return _connection_permission_error()

    if not connection_id or has_inline_connection_data:
        try:
            port = int(payload.get("port"))
        except (TypeError, ValueError, OverflowError):
            port = 0
        if not 1 <= port <= 65535:
            return JsonResponse({"ok": False, "message": "Порт должен быть целым числом от 1 до 65535"}, status=400)

    if connection_id:
        connection = _get_connection_for_request(request, connection_id)
        if has_inline_connection_data:
            if _needs_new_password(connection, payload, port):
                return _new_password_required_response()
            params = {"host": str(payload["host"]).strip(), "port": port, "database": str(payload["database"]).strip(), "username": str(payload["user"]).strip(), "password": payload.get("password") or None, "ssl": payload.get("ssl", True)}
            name = str(payload["name"]).strip()
        else:
            params = {"host": connection.host, "port": connection.port, "database": connection.database, "username": connection.username, "password": None, "ssl": payload.get("ssl", True)}
            name = connection.name
    else:
        required_fields = ["name", "host", "port", "database", "user"]
        if any(not _is_filled(payload.get(field)) for field in required_fields):
            return JsonResponse({"ok": False, "message": "Заполните все обязательные поля"}, status=400)
        params = {"host": str(payload["host"]).strip(), "port": port, "database": str(payload["database"]).strip(), "username": str(payload["user"]).strip(), "password": payload.get("password") or "", "ssl": payload.get("ssl", True)}
        name = str(payload["name"]).strip()

    audit_user = db_user
    audit_connection = connection if connection_id else None
    try:
        if params["password"] is None:
            params["password"] = connection.get_password()
        _test_connection_params(**params)
    except psycopg2.Error as exc:
        safe_error = _safe_db_error_message(f"Не удалось подключиться к {name}", exc)
        if audit_connection:
            info = _connection_audit_info("Проверка подключения", audit_connection, result="Ошибка", error=safe_error)
        else:
            info = f"Действие: Проверка нового подключения; Подключение: {name}; Хост: {params['host']}; Порт: {params['port']}; База данных: {params['database']}; Пользователь БД: {params['username']}; Результат: Ошибка; Ошибка: {safe_error}"
        _write_audit("connection_test", info, db_user=audit_user)
        return JsonResponse({"ok": False, "message": safe_error}, status=400)

    if audit_connection:
        info = _connection_audit_info("Проверка подключения", audit_connection, result="Успешно")
    else:
        info = f"Действие: Проверка нового подключения; Подключение: {name}; Хост: {params['host']}; Порт: {params['port']}; База данных: {params['database']}; Пользователь БД: {params['username']}; Результат: Успешно"
    _write_audit("connection_test", info, db_user=audit_user)
    return JsonResponse({"ok": True, "message": f"Подключение к {name} успешно"})


@require_http_methods(["POST"])
def delete_connection(request):
    """Удаляет сохранённое подключение пользователя."""
    if not _can_manage_connections(request):
        return _connection_permission_error()

    payload = _read_json_body(request)
    connection_id = payload.get("id")
    if not connection_id:
        return JsonResponse({"ok": False, "message": "Подключение не выбрано"}, status=400)

    connection = _get_connection_for_request(request, connection_id)
    db_user = _current_db_user(request)
    if not db_user or connection.created_user_id != db_user.pk:
        return _connection_delete_permission_error()

    audit_info = _connection_audit_info("Удаление подключения", connection)
    connection.is_active = False
    connection.password = ""
    connection.save(update_fields=["is_active", "password", "updated"])
    connection.dbuser_set.clear()
    cancel_queued_jobs(connection)
    _close_connection_pools_for(connection.pk)
    _write_audit("connection_delete", audit_info, db_user=db_user)
    return JsonResponse({"ok": True, "message": f"Подключение {connection.name} удалено"})
