"""Восстановление фоновых задач: прерванных остановкой приложения и застрявших в очереди.

Проверка идёт при старте каждого серверного процесса и затем раз в минуту. Поэтому задача, которая не смогла
начаться из-за временного сбоя (нет места на диске, занята служебная база), запускается сама, без перезапуска.
"""

import logging
import time
from datetime import timedelta

from django.db import OperationalError, ProgrammingError, connections
from django.utils import timezone

from db_statistics.job_locks import job_owner_alive
from db_statistics.models import MaintenanceJob, ReportJob

logger = logging.getLogger(__name__)
SWEEP_INTERVAL_SECONDS = 60
# Обслуживание, которое не началось за это время, пользователь уже не ждёт: внезапный VACUUM заблокировал бы таблицу.
MAINTENANCE_START_LIMIT = timedelta(hours=1)
INTERRUPTED_MESSAGE = "Приложение остановилось во время операции. На сервере она могла завершиться: проверьте таблицу и при необходимости запустите её снова"
OUTDATED_MESSAGE = "Операция не началась за час и отменена: запустите её снова"


def _finish_as_failed(model, job_id, status, message):
    return model.objects.filter(pk=job_id, status=status).update(status="failed", message=message, finished=timezone.now())


def cancel_queued_jobs(connection, message="Подключение удалено до начала операции"):
    """Отменяет ещё не начатые операции и отчёты подключения, которое удалили или направили на другой сервер."""
    for model in (MaintenanceJob, ReportJob):
        model.objects.filter(connection=connection, status="queued").update(status="failed", message=message, finished=timezone.now())


def recover_interrupted_jobs():
    """Возвращает в очередь задачи погибших процессов.

    Не повторяются VACUUM FULL (он блокирует таблицу целиком) и операции, запущенные давно: пользователь их уже не ждёт.

    Живую задачу не трогаем: её lock-файл занят (см. job_locks.py). Возвращает число операций и отчётов.
    """
    recovered = [0, 0]
    for job in MaintenanceJob.objects.filter(status="running").select_related("connection"):
        if job_owner_alive(job.pk):
            continue
        # После правки подключение может вести на другой сервер, где таблица с тем же именем — чужая.
        is_connection_changed = job.connection.updated > (job.started or job.created)
        if job.operation == "vacuum_full" or is_connection_changed or job.created < timezone.now() - MAINTENANCE_START_LIMIT:
            _finish_as_failed(MaintenanceJob, job.pk, "running", INTERRUPTED_MESSAGE)
        else:
            recovered[0] += MaintenanceJob.objects.filter(pk=job.pk, status="running").update(status="queued", message="Операция восстановлена после перезапуска", started=None)
    for job_id in ReportJob.objects.filter(status="running").values_list("pk", flat=True):
        if not job_owner_alive(job_id):
            recovered[1] += ReportJob.objects.filter(pk=job_id, status="running").update(status="queued", message="Формирование отчёта восстановлено после перезапуска", started=None)
    return tuple(recovered)


def resubmit_queued_jobs():
    """Отменяет устаревшие операции и ставит на выполнение всё, что осталось в очереди.

    Вызывается в каждом процессе: дважды задача не выполнится, её захват в базе атомарный.
    """
    from db_statistics.views.maintenance import _submit_maintenance_job
    from db_statistics.views.reports import _ensure_report_job_table, _submit_report_job

    _ensure_report_job_table()
    for job_id in MaintenanceJob.objects.filter(status="queued", created__lt=timezone.now() - MAINTENANCE_START_LIMIT).values_list("pk", flat=True):
        _finish_as_failed(MaintenanceJob, job_id, "queued", OUTDATED_MESSAGE)
    recover_interrupted_jobs()
    for job_id in list(MaintenanceJob.objects.filter(status="queued").values_list("pk", flat=True)):
        _submit_maintenance_job(job_id)
    for job_id in list(ReportJob.objects.filter(status="queued").values_list("pk", flat=True)):
        _submit_report_job(job_id)


def sweep_forever(on_start):
    """Тело фонового потока: первая проверка после инициализации Django, дальше раз в минуту."""
    from db_statistics.cleanup import cleanup_if_due

    time.sleep(0.5)
    first_run = True
    while True:
        try:
            resubmit_queued_jobs()
            cleanup_if_due()
            if first_run:
                on_start()
        except (OperationalError, ProgrammingError) as exc:
            # Служебная база ещё не создана или занята: следующая проверка через минуту.
            logger.warning("Не удалось проверить очередь фоновых задач: %s", exc)
        except Exception:
            logger.exception("Не удалось проверить очередь фоновых задач")
        finally:
            first_run = False
            connections.close_all()
        time.sleep(SWEEP_INTERVAL_SECONDS)
