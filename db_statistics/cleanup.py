"""Удаление того, что приложение больше не использует: старых PDF-отчётов и истёкших сессий.

Отдельного планировщика нет: очистка запускается при старте сервера и при входе пользователя, не чаще раза в сутки
в каждом процессе. Журнал аудита сюда не входит, его чистит только команда purge_audit.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.utils import timezone

from db_statistics.models import ReportJob

logger = logging.getLogger(__name__)
_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60


def remove_outdated_records():
    """Удаляет готовые отчёты старше REPORT_RETENTION_DAYS (0 — хранить всегда) и истёкшие сессии."""
    now = timezone.now()
    sessions, _details = Session.objects.filter(expire_date__lt=now).delete()
    reports = 0
    if settings.REPORT_RETENTION_DAYS > 0:
        days = min(settings.REPORT_RETENTION_DAYS, 36500)
        outdated = ReportJob.objects.filter(status__in=("completed", "failed"), created__lt=now - timedelta(days=days))
        reports, _details = outdated.delete()
    if sessions or reports:
        logger.info("Очистка: удалено истёкших сессий — %s, старых PDF-отчётов — %s", sessions, reports)


def cleanup_if_due():
    """Очистка раз в сутки; её ошибка не должна мешать входу или запуску."""
    if not cache.add("cleanup_done", True, timeout=_CLEANUP_INTERVAL_SECONDS):
        return
    try:
        remove_outdated_records()
    except Exception:
        logger.exception("Не удалось удалить старые отчёты и сессии")
