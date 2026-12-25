import base64
import hashlib
import uuid
from functools import lru_cache

import psycopg2
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

ENCRYPTED_PASSWORD_PREFIX = "enc$"


class PasswordDecryptionError(psycopg2.OperationalError):
    """Сохранённый пароль зашифрован другим ключом.

    Это ошибка подключения к целевой БД, поэтому её обрабатывает тот же код, что и остальные ошибки psycopg2.
    """


def vn(name: str, help_text: str, **kwargs) -> dict:
    """Возвращает единые подпись и пояснение поля для интерфейса Django"""
    return {"verbose_name": name, "help_text": help_text, **kwargs}


_CONNECTION_PASSWORD_KDF_SALT = b"db-stat:connection-password:v1"
_CONNECTION_PASSWORD_KDF_ITERATIONS = 390_000


def _connection_encryption_secret():
    """Возвращает секрет, из которого выводится ключ шифрования паролей подключений"""
    return str(getattr(settings, "DB_CONNECTION_ENCRYPTION_KEY", "") or settings.SECRET_KEY)


def _connection_password_cipher():
    """Возвращает шифр на основе ключа, растянутого через PBKDF2"""
    return _pbkdf2_cipher_for_secret(_connection_encryption_secret())


@lru_cache(maxsize=4)
def _pbkdf2_cipher_for_secret(secret):
    """Растягивает секрет через PBKDF2 один раз на процесс.

    PBKDF2 с 390 000 итерациями занимает около 50 мс. Без кэша эта цена платилась
    при каждом обращении к подключению (пароль расшифровывается при каждом
    запросе к целевой БД), поэтому ключ выводится однажды на каждый секрет.
    Ключ передаётся аргументом, а не берётся из настроек внутри функции, чтобы
    кэш не переживал смену секрета (например, в тестах).
    """
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=_CONNECTION_PASSWORD_KDF_SALT, iterations=_CONNECTION_PASSWORD_KDF_ITERATIONS)
    key = base64.urlsafe_b64encode(kdf.derive(secret.encode("utf-8")))
    return Fernet(key)


def _legacy_connection_password_cipher():
    """Шифр на основе прежнего вывода ключа (sha256 без растяжения), только для чтения старых записей"""
    key = base64.urlsafe_b64encode(hashlib.sha256(_connection_encryption_secret().encode("utf-8")).digest())
    return Fernet(key)


def encrypt_connection_password(raw_password):
    """Шифрует пароль подключения"""
    if raw_password in (None, ""):
        return raw_password or ""
    text = str(raw_password)
    if text.startswith(ENCRYPTED_PASSWORD_PREFIX):
        return text
    token = _connection_password_cipher().encrypt(text.encode("utf-8")).decode("utf-8")
    return f"{ENCRYPTED_PASSWORD_PREFIX}{token}"


def decrypt_connection_password(stored_password):
    """Расшифровывает пароль подключения.

    Сначала пробует текущий (PBKDF2) ключ, а при неудаче — прежний sha256-ключ,
    чтобы подключения, зашифрованные до перехода на PBKDF2, не сломались.
    """
    if stored_password in (None, ""):
        return stored_password or ""
    text = str(stored_password)
    if not text.startswith(ENCRYPTED_PASSWORD_PREFIX):
        return text
    token = text[len(ENCRYPTED_PASSWORD_PREFIX) :].encode("utf-8")
    try:
        return _connection_password_cipher().decrypt(token).decode("utf-8")
    except InvalidToken:
        pass
    try:
        return _legacy_connection_password_cipher().decrypt(token).decode("utf-8")
    except InvalidToken as exc:
        raise PasswordDecryptionError("сохранённый пароль зашифрован другим ключом (DB_CONNECTION_ENCRYPTION_KEY или SECRET_KEY)") from exc


# ============================================================================
# АБСТРАКЦИИ
# ============================================================================
class DateStamp(models.Model):
    """Временные отметки"""

    created = models.DateTimeField(**vn("Дата создания", "Дата и время создания записи"), auto_now_add=True)
    updated = models.DateTimeField(**vn("Дата изменения", "Дата и время последнего изменения записи"), auto_now=True)

    class Meta:
        abstract = True


class Active(models.Model):
    """Статус активности"""

    is_active = models.BooleanField(**vn("Активность", "Определяет, доступна ли запись для использования в приложении"), default=True)

    class Meta:
        abstract = True


# ============================================================================
# МОДЕЛИ
# ============================================================================
class DBUserManager(BaseUserManager):
    """Менеджер единого пользователя DB STAT (приложение + Django admin)"""

    use_in_migrations = True

    def _create_user(self, login, email, password, **extra_fields):
        if not login:
            raise ValueError("Укажите логин пользователя")
        email = self.normalize_email(email)
        user = self.model(login=login, email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, login, email=None, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(login, email, password, **extra_fields)

    def create_superuser(self, login, email=None, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("role", "Администратор")
        if extra_fields.get("is_staff") is not True:
            raise ValueError("Суперпользователь обязан иметь is_staff=True")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Суперпользователь обязан иметь is_superuser=True")
        return self._create_user(login, email, password, **extra_fields)


class DBUser(AbstractBaseUser, PermissionsMixin, DateStamp, Active):
    """Пользователь"""

    USER_ROLE = [("Администратор", "Администратор"), ("Аналитик", "Аналитик")]

    login = models.CharField(**vn("Логин", "Уникальное имя пользователя для входа в DB STAT"), max_length=100, db_index=True, unique=True)
    email = models.EmailField(**vn("Почта", "Уникальный адрес электронной почты пользователя"), unique=True)
    role = models.CharField(**vn("Роль", "Роль определяет доступные пользователю действия в приложении"), max_length=20, choices=USER_ROLE, default="Аналитик")
    is_staff = models.BooleanField(**vn("Доступ к Django admin", "Позволяет входить в административный сайт Django (/admin/)"), default=False)
    connections = models.ManyToManyField(to="db_statistics.DBConnection", **vn("Подключения к базам данных", "Подключения, доступные этому пользователю"), blank=True)

    USERNAME_FIELD = "login"
    REQUIRED_FIELDS = ["email"]

    objects = DBUserManager()

    class Meta:
        db_table = "db_user"
        verbose_name = "Пользователь"
        verbose_name_plural = "Пользователи"
        ordering = ["login"]

    def __str__(self):
        return self.login


class DBLoginAttempt(models.Model):
    """Неудачные попытки входа пользователя с одного адреса (см. auth_backends.py)."""

    user = models.ForeignKey(DBUser, **vn("Пользователь", "Пользователь, в чей аккаунт пытались войти"), on_delete=models.CASCADE, related_name="login_attempts")
    address = models.CharField(**vn("Адрес клиента", "IPv4-адрес или сеть IPv6 /64"), max_length=64)
    failed = models.PositiveIntegerField(**vn("Неудачные попытки", "Число неверных паролей подряд"), default=0)
    last_attempt = models.DateTimeField(**vn("Последняя попытка", "Дата и время последней попытки"), db_index=True)
    lockout_until = models.DateTimeField(**vn("Заблокирован до", "Пока не истечёт это время, вход с этого адреса запрещён"), null=True, blank=True)

    class Meta:
        db_table = "db_login_attempt"
        verbose_name = "Неудачные попытки входа"
        verbose_name_plural = "Неудачные попытки входа"
        constraints = [models.UniqueConstraint(fields=("user", "address"), name="unique_login_attempt")]

    def __str__(self):
        return f"{self.user} — {self.address}: {self.failed}"


class DBUserSidebarSettings(DateStamp):
    """Настройки сайдбара"""

    user = models.OneToOneField(to="db_statistics.DBUser", **vn("Пользователь", "Пользователь, которому принадлежат настройки бокового меню"), related_name="user_db_user_sidebar_settings", on_delete=models.CASCADE)
    visible_tabs = models.JSONField(**vn("Видимые вкладки", "Сохранённый порядок и набор доступных вкладок бокового меню"), default=list, blank=True)

    class Meta:
        db_table = "db_user_sidebar_settings"
        verbose_name = "Настройки сайдбара"
        verbose_name_plural = "Настройки сайдбара"

    def __str__(self):
        return f"Настройки сайдбара: {self.user.login}"


class DBFavorite(DateStamp):
    """Избранные объекты"""

    OBJECT_TYPES = [(value, label) for value, label in [("schema", "Схема"), ("table", "Таблица"), ("view", "Представление"), ("function", "Функция"), ("user", "Пользователь"), ("group", "Группа")]]

    user = models.ForeignKey(to="db_statistics.DBUser", **vn("Пользователь", "Пользователь, добавивший объект в избранное"), related_name="user_db_favorite", on_delete=models.CASCADE)
    connection = models.ForeignKey(to="db_statistics.DBConnection", **vn("Подключение", "Подключение, в котором находится избранный объект"), related_name="connection_db_favorite", on_delete=models.CASCADE)
    object_type = models.CharField(**vn("Тип объекта", "Категория избранного объекта базы данных"), max_length=16, choices=OBJECT_TYPES)
    object_key = models.CharField(**vn("Идентификатор объекта", "Стабильный составной ключ объекта внутри подключения"), max_length=512)

    class Meta:
        db_table = "db_favorite"
        verbose_name = "Избранный объект"
        verbose_name_plural = "Избранные объекты"
        ordering = ("object_type", "object_key")
        constraints = [models.UniqueConstraint(fields=("user", "connection", "object_type", "object_key"), name="unique_user_connection_favorite")]

    def __str__(self):
        return f"{self.user}: {self.object_type} {self.object_key}"


class DBConnection(DateStamp, Active):
    """Подключение"""

    POSTGRESQL = "PostgreSQL"
    GREENPLUM = "Greenplum"
    GREENGAGE = "Greengage"
    DATABASE_TYPES = [(POSTGRESQL, POSTGRESQL), (GREENPLUM, GREENPLUM), (GREENGAGE, GREENGAGE)]
    GREENPLUM_COMPATIBLE_TYPES = frozenset((GREENPLUM, GREENGAGE))

    name = models.CharField(**vn("Название", "Понятное пользователю название подключения"), max_length=120)
    host = models.CharField(**vn("Хост", "Имя хоста или IP-адрес сервера базы данных"), max_length=255)
    port = models.PositiveIntegerField(**vn("Порт", "TCP-порт сервера базы данных"), default=5432)
    database = models.CharField(**vn("База данных", "Имя целевой базы данных для мониторинга"), max_length=120)
    username = models.CharField(**vn("Пользователь", "Имя пользователя целевой базы данных"), max_length=120)
    password = models.CharField(**vn("Пароль", "Зашифрованный пароль пользователя целевой базы данных."), max_length=255)
    db_type = models.CharField(**vn("Тип базы данных", "Тип подключаемой PostgreSQL-совместимой СУБД."), max_length=20, choices=DATABASE_TYPES, default=POSTGRESQL)
    metrics_collected = models.DateTimeField(**vn("Показатели собраны", "Дата и время последнего опроса для истории показателей."), null=True, blank=True, editable=False)
    created_user = models.ForeignKey(to="db_statistics.DBUser", **vn("Создатель подключения", "Пользователь DB STAT, создавший подключение."), related_name="created_user_db_connection", on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        db_table = "db_connection"
        verbose_name = "Подключение"
        verbose_name_plural = "Подключения"
        unique_together = ("name", "host", "port", "database", "username")

    def get_password(self):
        """Расшифровывает пароль подключения"""
        return decrypt_connection_password(self.password)

    @property
    def is_greenplum_compatible(self):
        """Поддерживает ли СУБД функции распределённого кластера Greenplum"""
        return self.db_type in self.GREENPLUM_COMPATIBLE_TYPES

    def save(self, *args, **kwargs):
        self.password = encrypt_connection_password(self.password)
        super().save(*args, **kwargs)

    def __str__(self):
        owner = self.created_user.login if self.created_user else "не назначен"
        return f"{self.name} - (Владелец: {owner})"


class MetricSample(models.Model):
    """Замер показателей сервера для истории (см. metrics.py)."""

    connection = models.ForeignKey(DBConnection, **vn("Подключение", "Подключение, которое опрашивалось."), on_delete=models.CASCADE, related_name="metric_samples")
    created = models.DateTimeField(**vn("Дата замера", "Дата и время опроса."))
    is_available = models.BooleanField(**vn("Сервер ответил", "Удалось ли подключиться и получить показатели."), default=True)
    values = models.JSONField(**vn("Показатели", "Значения счётчиков на момент опроса."), default=dict, blank=True)

    class Meta:
        db_table = "db_metric_sample"
        verbose_name = "Замер показателей"
        verbose_name_plural = "Замеры показателей"
        indexes = [models.Index(fields=["connection", "created"], name="db_metric_conn_created"), models.Index(fields=["created"], name="db_metric_created")]

    def __str__(self):
        return f"{self.connection.name} — {self.created}"


class HealthEvent(models.Model):
    """Событие: проверка состояния перешла в «внимание» или «критично»."""

    LEVELS = [("warning", "Внимание"), ("danger", "Критично")]

    connection = models.ForeignKey(DBConnection, **vn("Подключение", "Подключение, где возникла проблема."), on_delete=models.CASCADE, related_name="health_events")
    key = models.CharField(**vn("Проверка", "Код проверки."), max_length=32)
    label = models.CharField(**vn("Название", "Название проверки."), max_length=100)
    level = models.CharField(**vn("Уровень", "Насколько серьёзна проблема."), max_length=10, choices=LEVELS)
    message = models.TextField(**vn("Описание", "Что обнаружено."))
    notified = models.BooleanField(**vn("Сообщение отправлено", "Отправлено ли уведомление о критичном состоянии."), default=False)
    created = models.DateTimeField(**vn("Начало", "Дата и время обнаружения."), auto_now_add=True)
    resolved = models.DateTimeField(**vn("Окончание", "Дата и время возврата в норму."), null=True, blank=True)

    class Meta:
        db_table = "db_health_event"
        verbose_name = "Событие состояния"
        verbose_name_plural = "События состояния"
        ordering = ("-created",)
        indexes = [models.Index(fields=["connection", "created"], name="db_health_conn_created")]

    def __str__(self):
        return f"{self.connection.name} — {self.label}"


class DBAudit(models.Model):
    """Аудит"""

    ACTION_TYPES = [
        ("login", "Вход"),
        ("logout", "Выход"),
        ("connection_create", "Создание подключения"),
        ("connection_update", "Изменение подключения"),
        ("connection_delete", "Удаление подключения"),
        ("connection_test", "Проверка подключения"),
        ("connection_access", "Изменение доступа к подключению"),
        ("sidebar_settings", "Настройки сайдбара пользователя"),
        ("favorite_add", "Добавление в избранные объекты"),
        ("favorite_remove", "Удаление из избранных объектов"),
        ("query_cancel", "Отмена активного запроса"),
        ("query_terminate", "Завершение активного запроса"),
        ("session_terminate", "Завершение активной сессии"),
        ("lock_terminate", "Завершение процесса блокировки"),
        ("transaction_terminate", "Завершение простаивающей транзакции"),
        ("temp_table_delete", "Удаление временной таблицы"),
        ("database_report", "Формирование PDF-отчёта"),
        ("vacuum", "VACUUM таблицы"),
        ("vacuum_full", "VACUUM FULL таблицы"),
        ("analyze", "ANALYZE таблицы"),
        ("explain_analyze", "EXPLAIN ANALYZE таблицы"),
        ("row_distribution", "Подсчёт строк по сегментам"),
    ]

    username = models.CharField(**vn("Пользователь", "Логин пользователя, выполнившего действие."), max_length=200, db_index=True)
    action_type = models.CharField(**vn("Действие", "Тип события, сохранённого в журнале аудита."), max_length=32, choices=ACTION_TYPES, db_index=True)
    info = models.TextField(**vn("Информация", "Подробное безопасное описание выполненного действия."))
    created = models.DateTimeField(**vn("Дата действия", "Дата и время выполнения действия."), db_index=True)

    class Meta:
        db_table = "db_audit"
        verbose_name = "Аудит"
        verbose_name_plural = "Аудит"
        ordering = ("-created",)
        indexes = [
            # Фильтр журнала по пользователю с сортировкой по дате без временной сортировки.
            models.Index(fields=["username", "created"], name="db_audit_username_created"),
            # Фильтр журнала по типу действия с сортировкой по дате.
            models.Index(fields=["action_type", "created"], name="db_audit_action_created"),
        ]

    def __str__(self):
        return f"{self.username} - {self.action_type}"


class DBPaginationSettings(DateStamp):
    """Доступный размер страницы для таблиц с пагинацией."""

    MAX_RECORDS = 5

    size = models.PositiveIntegerField(**vn("Размер пагинации", "Количество записей на одной странице."), default=10, unique=True, validators=(MinValueValidator(1), MaxValueValidator(1000)))

    class Meta:
        db_table = "db_pagination_settings"
        verbose_name = "Настройки пагинации"
        verbose_name_plural = "Настройки пагинации"
        ordering = ("size",)

    def clean(self):
        super().clean()
        if self.pk is None and type(self).objects.count() >= self.MAX_RECORDS:
            raise ValidationError(f"Можно создать не более {self.MAX_RECORDS} настроек пагинации.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return str(self.size)


class MaintenanceJob(models.Model):
    """Фоновые операции обслуживания"""

    STATUS_CHOICES = [("queued", "В очереди"), ("running", "Выполняется"), ("completed", "Завершено"), ("failed", "Ошибка")]
    OPERATION_CHOICES = [("vacuum", "VACUUM"), ("vacuum_full", "VACUUM FULL"), ("analyze", "ANALYZE"), ("explain_analyze", "EXPLAIN ANALYZE"), ("row_distribution", "Подсчёт строк")]

    id = models.UUIDField(**vn("Идентификатор", "Уникальный идентификатор фоновой задачи."), primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(DBUser, **vn("Пользователь", "Пользователь, запустивший операцию обслуживания."), on_delete=models.SET_NULL, null=True, related_name="maintenance_jobs")
    connection = models.ForeignKey(DBConnection, **vn("Подключение", "Подключение к базе данных, где выполняется операция."), on_delete=models.CASCADE, related_name="maintenance_jobs")
    operation = models.CharField(**vn("Операция", "Команда обслуживания, помещённая в очередь."), max_length=32, choices=OPERATION_CHOICES)
    schema_name = models.CharField(**vn("Схема", "Имя схемы обслуживаемой таблицы."), max_length=255)
    table_name = models.CharField(**vn("Таблица", "Имя обслуживаемой таблицы."), max_length=255)
    status = models.CharField(**vn("Статус", "Текущее состояние задачи в устойчивой очереди."), max_length=16, choices=STATUS_CHOICES, default="queued", db_index=True)
    message = models.TextField(**vn("Сообщение", "Текущее или итоговое сообщение исполнителя."), default="Операция ожидает выполнения")
    details = models.JSONField(**vn("Подробности", "Дополнительные строки результата, включая план EXPLAIN."), default=list, blank=True)
    statistics = models.JSONField(**vn("Статистика", "Снимок статистики таблицы после выполнения операции."), null=True, blank=True)
    duration_seconds = models.FloatField(**vn("Длительность, с", "Продолжительность выполнения операции в секундах."), null=True, blank=True)
    created = models.DateTimeField(**vn("Дата создания", "Дата и время постановки задачи в очередь."), auto_now_add=True, db_index=True)
    started = models.DateTimeField(**vn("Дата запуска", "Дата и время начала выполнения задачи."), null=True, blank=True)
    finished = models.DateTimeField(**vn("Дата завершения", "Дата и время успешного или ошибочного завершения задачи."), null=True, blank=True)

    class Meta:
        db_table = "db_maintenance_job"
        verbose_name = "Фоновая операция обслуживания"
        verbose_name_plural = "Фоновые операции обслуживания"
        ordering = ("-created",)
        indexes = [
            # Список задач пользователя «последние сверху» без сортировки в памяти.
            models.Index(fields=["user", "created"], name="db_maint_user_created")
        ]

    def __str__(self):
        return f"{self.get_operation_display()} {self.schema_name}.{self.table_name} — {self.get_status_display()}"


class ReportJob(models.Model):
    """Фоновое формирование PDF-отчёта."""

    STATUS_CHOICES = MaintenanceJob.STATUS_CHOICES

    id = models.UUIDField(**vn("Идентификатор", "Уникальный идентификатор фоновой задачи."), primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(DBUser, **vn("Пользователь", "Пользователь, запросивший отчёт."), on_delete=models.SET_NULL, null=True, related_name="report_jobs")
    connection = models.ForeignKey(DBConnection, **vn("Подключение", "Подключение, по которому строится отчёт."), on_delete=models.CASCADE, related_name="report_jobs")
    language = models.CharField(**vn("Язык", "Язык содержимого отчёта."), max_length=2, choices=[("ru", "Русский"), ("en", "English")], default="ru")
    status = models.CharField(**vn("Статус", "Текущее состояние формирования отчёта."), max_length=16, choices=STATUS_CHOICES, default="queued", db_index=True)
    message = models.TextField(**vn("Сообщение", "Текущее или итоговое сообщение исполнителя."), default="Отчёт ожидает формирования")
    content = models.BinaryField(**vn("PDF", "Сформированный PDF-файл."), null=True, blank=True, editable=False)
    filename = models.CharField(**vn("Имя файла", "Имя сформированного PDF-файла."), max_length=255, blank=True)
    duration_seconds = models.FloatField(**vn("Длительность, с", "Продолжительность формирования отчёта."), null=True, blank=True)
    created = models.DateTimeField(**vn("Дата создания", "Дата постановки задачи в очередь."), auto_now_add=True, db_index=True)
    started = models.DateTimeField(**vn("Дата запуска", "Дата начала формирования."), null=True, blank=True)
    finished = models.DateTimeField(**vn("Дата завершения", "Дата завершения формирования."), null=True, blank=True)

    class Meta:
        db_table = "db_report_job"
        verbose_name = "Фоновое формирование отчёта"
        verbose_name_plural = "Фоновые формирования отчётов"
        ordering = ("-created",)
        indexes = [
            # Список отчётов пользователя «последние сверху» без сортировки в памяти.
            models.Index(fields=["user", "created"], name="db_report_user_created")
        ]

    def __str__(self):
        return f"PDF: {self.connection.name} — {self.get_status_display()}"
