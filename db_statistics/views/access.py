"""Доступ пользователей к подключению: выдаёт создатель подключения или суперпользователь."""

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from db_statistics.models import DBUser
from db_statistics.views.audit import _connection_audit_info, _write_audit
from db_statistics.views.auth import _can_manage_connections, _current_db_user, _require_payload_connection
from db_statistics.views.helpers import _read_json_body


def _access_list(db_connection):
    allowed = set(db_connection.dbuser_set.values_list("pk", flat=True))
    return [{"id": user.pk, "login": user.login, "role": user.role, "has_access": user.pk in allowed} for user in DBUser.objects.filter(is_active=True).order_by("login")]


@require_http_methods(["POST"])
def connection_access(request):
    """Возвращает пользователей и их доступ к подключению; с user_ids — заменяет список допущенных."""
    payload = _read_json_body(request)
    db_connection, error_response = _require_payload_connection(request, payload)
    if error_response:
        return error_response
    db_user = _current_db_user(request)
    if not _can_manage_connections(request) or not (db_connection.created_user_id == db_user.pk or db_user.is_superuser):
        return JsonResponse({"ok": False, "message": "Управлять доступом может только создатель подключения или суперпользователь"}, status=403)

    if "user_ids" in payload:
        requested = payload["user_ids"]
        if not isinstance(requested, list) or not all(isinstance(user_id, int) for user_id in requested):
            return JsonResponse({"ok": False, "message": "Некорректный список пользователей"}, status=400)
        with transaction.atomic():
            active = dict(DBUser.objects.filter(is_active=True).values_list("pk", "login"))
            before = set(db_connection.dbuser_set.filter(is_active=True).values_list("pk", flat=True))
            # Себя исключить нельзя: подключение пропало бы у того, кто им управляет.
            after = (set(requested) & set(active)) | {db_user.pk}
            if not db_user.is_superuser:
                # Суперпользователь отвечает за все подключения, поэтому создатель не может закрыть ему доступ.
                after |= before & set(DBUser.objects.filter(is_superuser=True).values_list("pk", flat=True))
            db_connection.dbuser_set.add(*(after - before))
            db_connection.dbuser_set.remove(*(before - after))
            changes = [f"{title}: {', '.join(sorted(active[user_id] for user_id in changed))}" for title, changed in (("Доступ выдан", after - before), ("Доступ отозван", before - after)) if changed]
            if changes:
                _write_audit("connection_access", "; ".join([_connection_audit_info("Изменение доступа к подключению", db_connection), *changes]), db_user=db_user)
    return JsonResponse({"ok": True, "users": _access_list(db_connection)})
