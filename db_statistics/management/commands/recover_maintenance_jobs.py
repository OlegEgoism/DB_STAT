from django.core.management.base import BaseCommand

from db_statistics.job_recovery import recover_interrupted_jobs


class Command(BaseCommand):
    help = "Возвращает в очередь фоновые операции и отчёты, прерванные остановкой приложения. Выполняет их уже запущенный сервер (db_statistics/job_recovery.py)"

    def handle(self, *args, **options):
        # Команда только меняет статусы: если бы она выполняла задачи сама, старт контейнера ждал бы их завершения.
        recovered, recovered_reports = recover_interrupted_jobs()
        self.stdout.write(self.style.SUCCESS(f"Восстановлено операций: {recovered}, отчётов: {recovered_reports}"))
