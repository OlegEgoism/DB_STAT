import logging
import os
import sys
from threading import Thread

from django.apps import AppConfig
from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.db.backends.signals import connection_created

logger = logging.getLogger(__name__)


def _enable_sqlite_wal(sender, connection, **kwargs):
    """Включает WAL для SQLite на каждом новом соединении.

    Служебная БД приложения — единственный SQLite-файл, к которому пишут и
    поток запроса, и до 4 потоков MAINTENANCE_JOB_EXECUTOR (см. db/settings.py),
    а в многопроцессном WSGI-развёртывании — ещё и другие воркеры. WAL позволяет
    читателям не блокироваться на писателях и заметно снижает частоту ошибок
    "database is locked" по сравнению с журналом по умолчанию.
    """
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=20000;")
        # synchronous=NORMAL в режиме WAL: каждая фиксация уже не ждёт fsync на диск. Замер на
        # тестовой базе: одна запись аудита 0,60 мс при FULL против 0,14 мс при NORMAL. Цена —
        # при внезапном отключении питания последние зафиксированные транзакции могут откатиться,
        # но файл базы не повреждается. Значение задаётся переменной SQLITE_SYNCHRONOUS.
        cursor.execute(f"PRAGMA synchronous={_sqlite_synchronous_mode()};")
        # Временные таблицы сортировки и кэш страниц в памяти: список журнала с сортировкой
        # не пишет временные файлы на диск.
        cursor.execute("PRAGMA temp_store=MEMORY;")
        cursor.execute(f"PRAGMA cache_size=-{settings.SQLITE_CACHE_KIB};")


def _sqlite_synchronous_mode():
    """Режим synchronous для SQLite: FULL, NORMAL или EXTRA. По умолчанию NORMAL."""
    mode = os.getenv("SQLITE_SYNCHRONOUS", "NORMAL").strip().upper()
    return mode if mode in {"FULL", "NORMAL", "EXTRA"} else "NORMAL"


def _audit_admin_login(sender, request, user, **kwargs):
    """Записывает вход в Django admin: у него своя форма, и view входа приложения его не видит."""
    from db_statistics.views.audit import _write_audit

    _write_audit("login", f"Вход в Django admin: login={user.login}; email={user.email}; role={user.role}", db_user=user)


class DbStatisticsConfig(AppConfig):
    name = "db_statistics"
    verbose_name = "DB STAT"

    def ready(self):
        """Запускает сохранённые задачи после полной инициализации Django"""
        from db_statistics import checks  # noqa: F401 — регистрирует проверки через @register()

        connection_created.connect(_enable_sqlite_wal)
        user_logged_in.connect(_audit_admin_login)

        if _runs_background_sweep():
            from db_statistics.job_recovery import sweep_forever

            Thread(target=sweep_forever, args=(_warn_about_unreadable_passwords,), name="db-stat-job-sweep", daemon=True).start()
            if settings.METRICS_INTERVAL_SECONDS > 0:
                from db_statistics.metrics import collect_forever

                Thread(target=collect_forever, name="db-stat-metrics", daemon=True).start()


def _runs_background_sweep():
    """Запускать ли стартовый sweep очереди в этом процессе.

    Sweep ставит задачи на выполнение, поэтому он нужен только серверным процессам: gunicorn
    и `manage.py runserver`. Одноразовые команды (`shell`, `createsuperuser`, `check` и другие)
    не должны запускать очередь: их процесс завершится, и задачи оборвутся на полпути.
    Тесты тоже не запускают очередь.
    """
    if _running_tests():
        return False
    argv = sys.argv
    if argv and os.path.basename(argv[0]) == "manage.py":
        return len(argv) > 1 and argv[1] == "runserver"
    return True


def _running_tests():
    """Истина, когда приложение запущено командой `manage.py test`.

    Фоновый запуск очереди при импорте приложения обращается к файлу БД из
    настроек, поэтому в тестах он не нужен и может задеть реальную базу.
    """
    return len(sys.argv) > 1 and sys.argv[1] == "test"


def _warn_about_unreadable_passwords():
    """Сообщает в журнале о паролях, которые не читаются текущим ключом: иначе о смене ключа узнают по отказам подключений."""
    from db_statistics.models import DBConnection, PasswordDecryptionError

    unreadable = []
    for connection in DBConnection.objects.filter(is_active=True):
        try:
            connection.get_password()
        except PasswordDecryptionError:
            unreadable.append(connection.name)
    if unreadable:
        logger.warning("Ключ шифрования изменился, пароли подключений нужно ввести заново: %s", ", ".join(unreadable))
