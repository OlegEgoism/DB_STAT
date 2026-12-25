import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection


class Command(BaseCommand):
    help = "Копирует служебную базу SQLite без остановки приложения и проверяет копию. Ключ DB_CONNECTION_ENCRYPTION_KEY сохраните отдельно: без него пароли подключений из копии не прочитать."

    def add_arguments(self, parser):
        parser.add_argument("target", help="Файл копии или существующий каталог: в нём имя создаётся по дате")

    def handle(self, *args, **options):
        target = Path(options["target"])
        if target.is_dir():
            target = target / f"db-stat-{datetime.now():%Y%m%d-%H%M%S}.sqlite3"
        if target.exists():
            raise CommandError(f"Файл уже существует: {target}")
        if not target.parent.is_dir():
            raise CommandError(f"Нет каталога {target.parent}")
        connection.ensure_connection()
        # В копии хеши паролей пользователей и зашифрованные пароли подключений: читать её должен только владелец.
        target.touch(mode=0o600)
        try:
            with closing(sqlite3.connect(target)) as copy:
                connection.connection.backup(copy)
                result = copy.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.Error as exc:
            target.unlink(missing_ok=True)
            raise CommandError(f"Копия не создана: {exc}") from exc
        if result != "ok":
            target.unlink(missing_ok=True)
            raise CommandError(f"Копия повреждена и удалена: {result}")
        self.stdout.write(self.style.SUCCESS(f"Копия создана и проверена: {target} ({target.stat().st_size / 1024 / 1024:.1f} МБ)"))
