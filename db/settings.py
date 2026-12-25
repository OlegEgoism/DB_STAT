import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_list(name, default=""):
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


def _default_csrf_trusted_origins(hosts):
    origins = []
    for host in hosts:
        if host in {"*", "testserver"}:
            continue
        normalized_host = host[1:] if host.startswith(".") else host
        if not normalized_host:
            continue
        wildcard_host = f"*.{normalized_host}" if host.startswith(".") else normalized_host
        origins.extend([f"http://{wildcard_host}", f"https://{wildcard_host}"])
    return origins


SECRET_KEY = os.getenv("SECRET_KEY", "django-insecure-dev-only-change-me")
# Небезопасно по умолчанию для продакшена: DEBUG включает подробные страницы
# ошибок со стектрейсами и настройками. Явно задавайте DEBUG=True в .env только
# для локальной разработки.
DEBUG = _env_bool("DEBUG", False)
ALLOWED_HOSTS = _env_list("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
CSRF_TRUSTED_ORIGINS = _env_list("CSRF_TRUSTED_ORIGINS") or _default_csrf_trusted_origins(ALLOWED_HOSTS)
CSRF_COOKIE_SECURE = _env_bool("CSRF_COOKIE_SECURE", False)
SESSION_COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", False)
# Не включены по умолчанию, чтобы не ломать инсталляции без TLS-терминации
# (например, доступ по http внутри локальной сети). За обратным прокси с TLS
# задайте эти переменные окружения в .env.
SECURE_SSL_REDIRECT = _env_bool("SECURE_SSL_REDIRECT", False)
SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "0"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", False)
SECURE_HSTS_PRELOAD = _env_bool("SECURE_HSTS_PRELOAD", False)
if _env_bool("SECURE_PROXY_SSL_HEADER", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# db_statistics стоит перед staticfiles: Django выбирает команду с тем же именем из первого приложения
# в этом списке, а db_statistics переопределяет runserver (восстановление задач при старте, см.
# db_statistics/management/commands/runserver.py). Наследник сохраняет раздачу статики staticfiles.
INSTALLED_APPS = ["django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes", "django.contrib.sessions", "django.contrib.messages", "db_statistics.apps.DbStatisticsConfig", "django.contrib.staticfiles"]
# Схема db_statistics ведётся миграциями (db_statistics/migrations). Установки, созданные до
# появления миграций, переносятся на них командой migrate: см. db_statistics/management/commands/migrate.py.

# DBUser — единый пользователь и для входа в само приложение (см. собственную
# сессионную аутентификацию в views.auth._current_db_user), и для входа в
# Django admin (через стандартный django.contrib.auth). Обычный auth.User
# больше не используется.
AUTH_USER_MODEL = "db_statistics.DBUser"

# Применяет ту же блокировку по неудачным попыткам (LOGIN_MAX_FAILED_ATTEMPTS/
# LOGIN_LOCKOUT_SECONDS) к Django admin, которая иначе есть только в
# собственном views.additional.login — иначе /admin/login/ обходил бы её.
AUTHENTICATION_BACKENDS = ["db_statistics.auth_backends.LockoutAwareModelBackend"]

MIDDLEWARE = [
    "db_statistics.middleware.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "db_statistics.middleware.CompressionMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "db_statistics.middleware.SessionRequiredMiddleware",
]

# Адреса, которые открываются без входа. «home» сама перенаправляет на вход, выбор языка есть на странице входа.
PUBLIC_URL_NAMES = {"healthz", "home", "login", "logout", "language_settings", "page_not_found"}

ROOT_URLCONF = "db.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": ["django.template.context_processors.request", "django.contrib.auth.context_processors.auth", "django.contrib.messages.context_processors.messages"]},
    }
]

WSGI_APPLICATION = "db.wsgi.application"

# Размер кэша страниц SQLite в КиБ: 16 МБ покрывают частые списки и индексы приложения.
SQLITE_CACHE_KIB = int(os.getenv("SQLITE_CACHE_KIB", "16384"))
# IMMEDIATE: транзакция сразу занимает право на запись. Иначе она начинается как чтение, и если в этот
# момент пишет другой процесс, SQLite отвечает «database is locked», не дожидаясь timeout.
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": os.getenv("SQLITE_NAME", BASE_DIR / "db.sqlite3"), "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"}}}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = os.getenv("LANGUAGE_CODE", "ru")
LANGUAGES = [("ru", "Русский"), ("en", "English")]
TIME_ZONE = os.getenv("TIME_ZONE", "Europe/Minsk")
USE_I18N = True
USE_TZ = True

# Пустое значение, как в .env.example, означает «не задан».
DB_CONNECTION_ENCRYPTION_KEY = os.getenv("DB_CONNECTION_ENCRYPTION_KEY") or SECRET_KEY

STATIC_URL = os.getenv("STATIC_URL", "static/")
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

# Compressed + hashed filenames only once `collectstatic` has produced a
# manifest (production/Docker image build). Plain storage locally so
# `runserver` keeps serving static files straight from STATICFILES_DIRS
# without requiring a collectstatic step on every change.
STORAGES = {"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"}, "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage" if not DEBUG else "django.contrib.staticfiles.storage.StaticFilesStorage"}}

CONNECTION_TIMEOUT_SECONDS = 5

# Пул psycopg2-соединений на каждое сохранённое подключение (см.
# db_statistics.views.pool._get_connection_pool), а не новое TCP-соединение
# и SSL/auth-рукопожатие на каждый запрос — особенно важно для частого поллинга
# (активные запросы/сессии/блокировки) и для Greenplum, где установка
# соединения заметно дороже, чем на обычном PostgreSQL. Пул создаётся лениво
# при первом обращении к конкретному подключению и живёт в памяти воркер-
# процесса — при нескольких воркерах gunicorn у каждого будет свой пул.
DB_CONNECTION_POOL_MIN_CONN = int(os.getenv("DB_CONNECTION_POOL_MIN_CONN", "1"))
DB_CONNECTION_POOL_MAX_CONN = int(os.getenv("DB_CONNECTION_POOL_MAX_CONN", "10"))

# Таймауты на сессии к целевой БД. Без них запрос, который ждёт блокировку или
# выполняется бесконечно, держит поток приложения, и при нескольких таких
# запросах приложение перестаёт отвечать всем пользователям. lock_timeout короткий:
# ожидание освобождения таблицы не должно длиться дольше нескольких секунд.
# statement_timeout меньше таймаута браузера (см. CONNECTION_REQUEST_TIMEOUT_MS
# в home.js), чтобы сервер успел сообщить о причине раньше, чем клиент сдастся.
DB_LOCK_TIMEOUT_MS = int(os.getenv("DB_LOCK_TIMEOUT_MS", "3000"))
DB_STATEMENT_TIMEOUT_MS = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "15000"))
# Фоновые задачи (VACUUM/ANALYZE, PDF-отчёты) идут долго по своей природе, поэтому
# им даётся отдельный, более длинный лимит на выполнение запроса.
# Запас сверх statement_timeout, после которого приложение само прекращает ждать молчащий сервер,
# и пауза, во время которой к такому серверу не обращаются (см. views/pool.py).
DB_CLIENT_TIMEOUT_MARGIN_SECONDS = 3
DB_NOT_RESPONDING_PAUSE_SECONDS = 15
DB_BACKGROUND_LOCK_TIMEOUT_MS = int(os.getenv("DB_BACKGROUND_LOCK_TIMEOUT_MS", "30000"))
DB_BACKGROUND_STATEMENT_TIMEOUT_MS = int(os.getenv("DB_BACKGROUND_STATEMENT_TIMEOUT_MS", "600000"))

# Таблицу больше этого размера «Распределение» не читает целиком, а показывает оценку; точный подсчёт идёт в фоне.
DISTRIBUTION_EXACT_COUNT_MAX_BYTES = 512 * 1024 * 1024

# Сколько дней хранить готовые PDF-отчёты; 0 — не удалять (см. db_statistics/cleanup.py).
REPORT_RETENTION_DAYS = int(os.getenv("REPORT_RETENTION_DAYS", "90"))

# История показателей и уведомления (db_statistics/metrics.py). Интервал 0 выключает сбор.
METRICS_INTERVAL_SECONDS = max(int(os.getenv("METRICS_INTERVAL_SECONDS", "300")), 0)
METRICS_RETENTION_DAYS = min(max(int(os.getenv("METRICS_RETENTION_DAYS", "30")), 1), 3650)
# Сюда отправляются сообщения о критических событиях: {"text": "..."}. Пусто — не отправлять.
ALERT_WEBHOOK_URL = os.getenv("ALERT_WEBHOOK_URL", "").strip()
if ALERT_WEBHOOK_URL and (not ALERT_WEBHOOK_URL.startswith(("https://", "http://")) or any(char.isspace() for char in ALERT_WEBHOOK_URL)):
    raise ImproperlyConfigured("ALERT_WEBHOOK_URL должен начинаться с https:// или http:// и не содержать пробелов")

ADMIN_ROLE = "Администратор"

SESSION_USER_ID_KEY = "db_user_id"
# Отпечаток пароля в сессии: после смены пароля прежние сессии перестают действовать.
SESSION_AUTH_HASH_KEY = "db_user_auth_hash"
DEFAULT_SESSION_DURATION_HOURS = 8
MIN_SESSION_DURATION_MINUTES = 10
MAX_SESSION_DURATION_HOURS = 24
MIN_SESSION_DURATION_SECONDS = MIN_SESSION_DURATION_MINUTES * 60
MAX_SESSION_DURATION_SECONDS = MAX_SESSION_DURATION_HOURS * 60 * 60
SESSION_EXPIRES_AT_KEY = "session_expires_at"

# Вход в Django admin не выбирает длительность сессии, поэтому для него действует это значение, а не 14 дней Django.
SESSION_COOKIE_AGE = DEFAULT_SESSION_DURATION_HOURS * 60 * 60

# После этого числа подряд неверных попыток ввода пароля вход пользователя с этого адреса
# блокируется на LOGIN_LOCKOUT_SECONDS. Второй предел общий для всех адресов: от распределённого подбора.
LOGIN_MAX_FAILED_ATTEMPTS = 5
LOGIN_MAX_FAILED_ATTEMPTS_ALL_CLIENTS = 50
# Заголовок с адресом клиента, если приложение стоит за обратным прокси, например X-Forwarded-For.
# Прокси обязан дописывать или заменять этот заголовок сам, иначе клиент подставит в него любой адрес.
CLIENT_ADDRESS_HEADER = os.getenv("CLIENT_ADDRESS_HEADER", "").strip().upper().replace("-", "_")
if CLIENT_ADDRESS_HEADER:
    CLIENT_ADDRESS_HEADER = "HTTP_" + CLIENT_ADDRESS_HEADER
LOGIN_LOCKOUT_SECONDS = 5 * 60

# Ограничение частоты (см. views.auth._rate_limit_exceeded) для действий,
# которые не защищены блокировкой логина, но всё равно не должны выполняться
# без ограничений: проверка подключения (потенциальный скан внутренней сети)
# и запуск обслуживания (VACUUM FULL блокирует таблицу на целевой БД).
RATE_LIMIT_TEST_CONNECTION_MAX = 10
RATE_LIMIT_TEST_CONNECTION_WINDOW_SECONDS = 60
RATE_LIMIT_MAINTENANCE_OPERATION_MAX = 10
RATE_LIMIT_MAINTENANCE_OPERATION_WINDOW_SECONDS = 60

LOCALHOST_NAMES = {"localhost", "::1"}
LOCALHOST_DB_HOST = os.getenv("LOCALHOST_DB_HOST", "127.0.0.1").strip() or "127.0.0.1"

SIDEBAR_TAB_IDS = [
    "database-overview",
    "health",
    "segments",
    "resources",
    "databases",
    "tables",
    "indexes",
    "views",
    "functions",
    "temp-tables",
    "toast-tables",
    "distribution",
    "queries",
    "statements",
    "sessions",
    "locks",
    "transactions",
    "memory",
    "users",
    "groups",
    "maintenance",
    "favorites",
    "audit",
    "settings",
]
SIDEBAR_SECTION_IDS = ["infrastructure", "data", "performance", "administration", "additional"]
FIXED_SIDEBAR_TAB_IDS = {"settings"}
# Вкладки, добавленные позже других: у пользователей с уже сохранёнными настройками они
# показываются один раз автоматически (см. known_tabs в views/sidebar.py).
SIDEBAR_TABS_ADDED_LATER = {"toast-tables", "health", "resources", "indexes", "statements"}
SIDEBAR_TAB_LABELS = {
    "database-overview": "База данных",
    "health": "Состояние сервера",
    "segments": "Сегменты",
    "resources": "Ресурсы",
    "databases": "Схемы",
    "tables": "Таблицы",
    "indexes": "Индексы",
    "views": "Представления",
    "functions": "Функции",
    "temp-tables": "Временные таблицы",
    "toast-tables": "TOAST-таблицы",
    "distribution": "Распределение",
    "queries": "Активные запросы",
    "statements": "Тяжёлые запросы",
    "sessions": "Сессии",
    "locks": "Блокировки",
    "transactions": "Транзакции",
    "memory": "Память",
    "users": "Пользователи",
    "groups": "Группы",
    "maintenance": "Обслуживание",
    "favorites": "Избранное",
    "audit": "Аудит",
    "settings": "Настройки",
}
SUPPORTED_LANGUAGES = {"ru", "en"}

# Единые размеры страниц для всех списков с пагинацией.
PAGINATION_DEFAULT_PAGE_SIZE = 10
PAGINATION_PAGE_SIZE_OPTIONS = (10, 20, 50)

# Каждый процесс приложения (в том числе каждый воркер WSGI-сервера при
# многопроцессном запуске) держит свой собственный пул из 4 потоков и на
# старте (см. db_statistics/apps.py) пытается забрать задачи со статусом
# "queued"/"running". Безопасность обеспечивает не сам пул, а атомарный захват
# задачи в _run_maintenance_operation (UPDATE ... WHERE status = 'queued'):
# только один процесс/поток успешно переводит задачу в "running", остальные
# получают 0 обновлённых строк и выходят. WAL-режим SQLite (см. apps.py)
# снижает вероятность "database is locked" при таких конкурентных обновлениях.
MAINTENANCE_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="db-stat-vacuum")
DISTRIBUTION_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="db-stat-count")
# Формирование PDF-отчётов — отдельный пул: длинный отчёт не должен задерживать
# VACUUM/ANALYZE в очереди обслуживания, и наоборот.
REPORT_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="db-stat-report")

# Без явной настройки необработанные исключения в проде (DEBUG=False) не
# попадают никуда: консольный вывод по умолчанию отфильтрован, а
# AdminEmailHandler молча ничего не делает, потому что ADMINS/EMAIL_BACKEND
# нигде не заданы. Здесь — простой консольный обработчик: gunicorn перехватывает
# stdout/stderr, так что трейсбеки становятся видны через `docker logs`.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"verbose": {"format": "{asctime} {levelname} {name}: {message}", "style": "{"}},
    "filters": {"service_unavailable_as_warning": {"()": "db_statistics.logging_filters.ServiceUnavailableWarningFilter"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "verbose"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    # 503 — намеренный ответ (блокировка, таймаут, исчерпанный пул), а не сбой: журналируем как WARNING.
    # Уровень django.request остаётся ERROR, поэтому 4xx по-прежнему не попадают в журнал.
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False, "filters": ["service_unavailable_as_warning"]},
        "db_statistics": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
