"""Проверка живости, сжатие ответов и доступ к API только с действующей сессией приложения."""

from django.conf import settings
from django.http import JsonResponse
from django.middleware.gzip import GZipMiddleware

from db_statistics.views.auth import _current_db_user


class HealthCheckMiddleware:
    """Отвечает на /healthz/ раньше остальных middleware.

    Docker обращается к 127.0.0.1 по HTTP. Проверка ALLOWED_HOSTS и перенаправление на HTTPS отклонили бы
    такой запрос, и исправный контейнер считался бы неработающим.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return JsonResponse({"status": "ok"}) if request.path_info == "/healthz/" else self.get_response(request)


class CompressionMiddleware(GZipMiddleware):
    """Сжимает страницы и JSON. PDF уже сжат, а сжатие потока убрало бы его размер, и браузер не показал бы ход загрузки."""

    def process_response(self, request, response):
        return response if response.streaming else super().process_response(request, response)


class SessionRequiredMiddleware:
    """Без сессии API отвечает 401: по этому коду страница открывает вход, а не показывает ошибку запроса.

    Проверка общая, поэтому новый адрес закрыт сразу. Открытые адреса перечислены в PUBLIC_URL_NAMES.
    У Django admin (адреса с namespace) своя проверка входа.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        if match.namespaces or match.url_name is None or match.url_name in settings.PUBLIC_URL_NAMES or _current_db_user(request):
            return None
        return JsonResponse({"ok": False, "message": "Требуется вход в приложение"}, status=401)
