import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def forget_deleted_connections(apps, schema_editor):
    """Раньше удалённое подключение сохраняло пароль и список пользователей.

    Отключённые в Django admin подключения выглядят так же, поэтому удалённые узнаются по записи аудита.
    """
    events = apps.get_model("db_statistics", "DBAudit").objects.filter(action_type="connection_delete")
    for connection in apps.get_model("db_statistics", "DBConnection").objects.filter(is_active=False):
        description = f"Подключение: {connection.name}; Тип БД: {connection.db_type}; Хост: {connection.host}; Порт: {connection.port}; База данных: {connection.database}; Пользователь БД: {connection.username}"
        if events.filter(info__endswith=description).exists():
            connection.password = ""
            connection.save(update_fields=["password"])
            connection.dbuser_set.clear()


class Migration(migrations.Migration):

    dependencies = [
        ("db_statistics", "0003_function_favorites"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="dbuser",
            name="failed_login_attempts",
        ),
        migrations.RemoveField(
            model_name="dbuser",
            name="lockout_until",
        ),
        migrations.CreateModel(
            name="DBLoginAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("address", models.CharField(help_text="IPv4-адрес или сеть IPv6 /64", max_length=64, verbose_name="Адрес клиента")),
                ("failed", models.PositiveIntegerField(default=0, help_text="Число неверных паролей подряд", verbose_name="Неудачные попытки")),
                ("last_attempt", models.DateTimeField(db_index=True, help_text="Дата и время последней попытки", verbose_name="Последняя попытка")),
                ("lockout_until", models.DateTimeField(blank=True, help_text="Пока не истечёт это время, вход с этого адреса запрещён", null=True, verbose_name="Заблокирован до")),
                ("user", models.ForeignKey(help_text="Пользователь, в чей аккаунт пытались войти", on_delete=django.db.models.deletion.CASCADE, related_name="login_attempts", to=settings.AUTH_USER_MODEL, verbose_name="Пользователь")),
            ],
            options={
                "verbose_name": "Неудачные попытки входа",
                "verbose_name_plural": "Неудачные попытки входа",
                "db_table": "db_login_attempt",
                "constraints": [models.UniqueConstraint(fields=("user", "address"), name="unique_login_attempt")],
            },
        ),
        migrations.RunPython(forget_deleted_connections, migrations.RunPython.noop),
    ]
