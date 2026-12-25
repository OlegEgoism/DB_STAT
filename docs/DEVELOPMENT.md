# Установка, запуск и разработка DB STAT

Краткое описание — в [README](../README.md), как пользоваться — в [руководстве](USER_GUIDE.md), изменения по версиям — в [CHANGELOG](../CHANGELOG.md).

## Запуск в Docker

Образ на Docker Hub: [olegegoism/db-stat](https://hub.docker.com/r/olegegoism/db-stat).

```bash
docker run -d --name db-stat --restart unless-stopped -p 8000:8000 \
  -v db-stat-data:/app/data \
  -e SECRET_KEY='<случайная строка>' \
  -e DB_CONNECTION_ENCRYPTION_KEY='<другая случайная строка>' \
  -e INITIAL_ADMIN_PASSWORD='<пароль администратора>' \
  -e TIME_ZONE=Europe/Minsk \
  olegegoism/db-stat:latest
```

- Замените `Europe/Minsk` на свой часовой пояс.
- Случайные строки: `openssl rand -hex 32`. Сохраните их: без того же `DB_CONNECTION_ENCRYPTION_KEY` сохранённые пароли подключений не расшифруются.
- Без `INITIAL_ADMIN_PASSWORD` приложение придумает пароль администратора и один раз покажет его в `docker logs`.
- Данные хранятся в томе `db-stat-data`. Без `-v` они лежат в анонимном томе, который при `--rm` удаляется вместе с контейнером.
- Откройте http://localhost:8000 и войдите под логином `admin` (или значением `INITIAL_ADMIN_LOGIN`).
- Миграции и недостающие индексы контейнер применяет сам при каждом старте.
- Собрать образ из исходников: `docker build -t db-stat .`. Запуск — той же командой `docker run`, но вместо `olegegoism/db-stat:latest` укажите `db-stat`.

## Обновление

Прочитайте раздел «Перед обновлением» в [CHANGELOG](../CHANGELOG.md): там сказано, что изменится.

### Docker

1. Сделайте копию данных, как описано [ниже](#резервное-копирование).
2. Замените контейнер:

```bash
docker pull olegegoism/db-stat:latest
docker stop -t 40 db-stat && docker rm db-stat
```

3. Запустите его той же командой `docker run` с теми же `-v` и `-e`. Данные остаются в томе `db-stat-data`, миграции применятся сами.

Удаляйте контейнер, только если данные лежат в именованном томе (`-v db-stat-data:/app/data`): анонимный том к новому контейнеру не подключится.

### Без Docker

Остановите приложение, скопируйте служебную базу и обновите код:

```bash
cp db.sqlite3 db-stat-backup.sqlite3
git pull
pip install -r requirements.txt
python manage.py migrate --noinput --fake-initial
python manage.py ensure_indexes
```

Запустите приложение снова. Для рабочего сервера с `DEBUG=False` перед запуском выполните ещё `python manage.py collectstatic --noinput`.

### Возврат на прежнюю версию

Миграции меняют служебную базу, поэтому прежней версии нужна копия, сделанная до обновления. Восстановите её и запустите прежний образ или код.

## Резервное копирование

Все данные (пользователи, подключения, избранное, журнал аудита) лежат в томе `db-stat-data`. Копируйте их при остановленном контейнере: копия работающей базы SQLite может получиться неконсистентной.

```bash
docker stop db-stat
docker run --rm -v db-stat-data:/data -v "$(pwd)":/backup alpine \
  tar czf /backup/db-stat-backup-$(date +%Y%m%d-%H%M%S).tar.gz -C /data .
docker start db-stat
```

Восстановление из архива `<архив>.tar.gz`:

```bash
docker stop db-stat
docker run --rm -v db-stat-data:/data -v "$(pwd)":/backup alpine \
  sh -c "rm -rf /data/* && tar xzf /backup/<архив>.tar.gz -C /data"
docker start db-stat
```

Без остановки приложения копию базы создаёт команда `backup_db`. Она же проверяет копию, поэтому подходит для cron:

```bash
docker exec -u appuser db-stat python manage.py backup_db /app/data
```

Файл `db-stat-<дата>.sqlite3` появится в томе с данными. Заберите его на другой диск: `docker cp db-stat:/app/data/<файл> .`. Ключ `DB_CONNECTION_ENCRYPTION_KEY` храните отдельно: без него пароли подключений из копии не прочитать.

## Пользователи и доступы

- Учётные записи создаёт суперпользователь в Django admin: http://localhost:8000/admin/ или кнопка с шестерёнкой рядом с логином.
- Доступ к подключению выдаёт его создатель или суперпользователь: кнопка с замком рядом со списком подключений.
- Редактировать и удалять подключение может только создатель. Если он ушёл, суперпользователь назначает другого в Django admin, поле «Создатель подключения».

## Частые проблемы

- **Страница не открывается.** Проверьте `docker logs db-stat`. Если порт 8000 занят, используйте `-p 8080:8000`.
- **Остановка во время VACUUM или отчёта.** По умолчанию Docker ждёт 10 секунд. Дайте задаче больше времени: `docker stop -t 40 db-stat`. Прерванная задача запустится заново после старта, а её прошлый запуск на сервере БД будет завершён. VACUUM FULL не повторяется.
- **«Не видны чужие запросы».** Роли подключения нужны права на статистику: `GRANT pg_monitor TO <роль>;` (PostgreSQL 10+, Greenplum/Greengage 7). На более старых версиях чужие запросы видит только суперпользователь.
- **PgBouncer.** Подключение через него работает, в том числе с `pool_mode = transaction`: таймауты приложение задаёт внутри каждой транзакции. Длительность VACUUM тогда ограничивает само приложение, а предел ожидания блокировки не действует, поэтому для обслуживания надёжнее прямое подключение.
- **Вход по IP сервера.** Добавьте в команду `docker run` (контейнер придётся пересоздать): `-e ALLOWED_HOSTS=<ip>,localhost,127.0.0.1 -e CSRF_TRUSTED_ORIGINS=http://<ip>:8000`.
- **База на этом же компьютере.** В подключении укажите `localhost`: приложение заменит его на адрес хоста (`LOCALHOST_DB_HOST`, в образе это `host.docker.internal`). Адрес `127.0.0.1` внутри контейнера означает сам контейнер.
- **Ошибка 503 «Превышен лимит соединений с целевой БД».** См. «Бюджет соединений» ниже.

## Настройки

Полный список — в [.env.example](../.env.example). Основные:

| Переменная | По умолчанию | Когда менять |
|---|---|---|
| `SECRET_KEY` | небезопасная строка | Всегда задавайте свой ключ |
| `DB_CONNECTION_ENCRYPTION_KEY` | равен `SECRET_KEY` | Задайте отдельно до сохранения первого подключения |
| `INITIAL_ADMIN_PASSWORD` | случайный (при `DEBUG=True` — `admin`) | Задайте при первом запуске |
| `INITIAL_ADMIN_LOGIN`, `INITIAL_ADMIN_EMAIL` | `admin`, `admin@example.com` | Если нужны другие значения |
| `TIME_ZONE` | `Europe/Minsk` | Задайте свой часовой пояс: без него даты показываются в поясе Europe/Minsk |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Если открываете приложение по IP сервера или другому имени |
| `CSRF_TRUSTED_ORIGINS` | по `ALLOWED_HOSTS` | Вместе с `ALLOWED_HOSTS`: полные адреса с `http://` или `https://` |
| `SECURE_PROXY_SSL_HEADER`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_SSL_REDIRECT` | `False` | За обратным прокси с HTTPS задайте `True` |
| `CLIENT_ADDRESS_HEADER` | пусто | За обратным прокси: заголовок с адресом клиента, например `X-Forwarded-For`. Без него блокировка входа после 5 неверных паролей общая для всех клиентов прокси |
| `DB_BACKGROUND_STATEMENT_TIMEOUT_MS` | `600000` | Предел для VACUUM, ANALYZE и разделов PDF. Увеличьте, если VACUUM больших таблиц не успевает за 10 минут; `0` — без предела |
| `REPORT_RETENTION_DAYS` | `90` | Сколько дней хранить готовые PDF-отчёты; `0` — не удалять |
| `METRICS_INTERVAL_SECONDS` | `300` | Как часто опрашивать подключения для истории на вкладке «Состояние сервера»; `0` — не собирать |
| `METRICS_RETENTION_DAYS` | `30` | Сколько дней хранить историю показателей и закрытые события |
| `ALERT_WEBHOOK_URL` | пусто | Адрес, куда отправлять критические события и их окончание: входящий webhook Slack, Mattermost или Rocket.Chat |
| `LANGUAGE_CODE` | `ru` | Язык интерфейса по умолчанию: `ru` или `en` |
| `GUNICORN_WORKERS` | `3` | Число рабочих процессов в контейнере |
| `GUNICORN_THREADS` | `8` | Потоков в процессе: запас нужен, чтобы зависший сервер БД не занял их все |
| `LOCALHOST_DB_HOST` | `127.0.0.1` (в образе `host.docker.internal`) | Адрес, на который заменяется `localhost` в подключениях |

### Бюджет соединений

Каждый процесс gunicorn держит свой пул: на каждое сохранённое подключение — до `DB_CONNECTION_POOL_MAX_CONN` соединений (по умолчанию 10). Итого на целевой БД ≈ `GUNICORN_WORKERS` × `DB_CONNECTION_POOL_MAX_CONN` × число подключений. Это число должно укладываться в `max_connections` целевой БД. Если пул исчерпан, приложение отвечает 503. Соединения, которыми не пользуются 2 минуты, закрываются.

## Разработка

### Windows (PowerShell)

Команды `make` ниже можно заменить прямыми вызовами Python. Из корня проекта:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
```

Создайте `.env`, как описано ниже (с собственными ключами и паролем администратора), затем:

```powershell
python manage.py check
python manage.py migrate --noinput --fake-initial
python manage.py ensure_indexes
python manage.py ensure_initial_admin
python manage.py runserver 127.0.0.1:8000
```

`makemigrations` нужен только после изменения моделей; для первого запуска используйте существующие миграции.
Тесты: `python manage.py collectstatic --noinput`, затем `python manage.py test`.
Проверка блокировок без установки Django: `python -m unittest db_statistics.tests.test_job_locks -v`.

Блокировки фоновых задач используют `msvcrt` на Windows и `fcntl` на Linux/macOS; оба модуля входят в Python, устанавливать их через pip не нужно.
Храните lock-файлы в локальном временном каталоге; все процессы приложения должны использовать один и тот же каталог.
Gunicorn и `docker-entrypoint.sh` предназначены для Linux; на Windows используйте `runserver` для разработки или Linux-контейнер Docker для развёртывания.
Если установка `psycopg2` требует сборки из исходников, нужны инструменты сборки C и заголовки/библиотеки PostgreSQL (`pg_config` в PATH); это отдельное требование от исправления `fcntl`.

### Linux/macOS

Нужен Python 3.12+ (Docker-образ собирается на 3.13). Все команды раздела выполняйте из корня проекта — папки, где лежит `Makefile`.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
make install
```

Создайте файл `.env` в корне проекта. Минимум (все переменные — в `.env.example`):

```
DEBUG=True
SECRET_KEY=<случайная строка>
INITIAL_ADMIN_PASSWORD=admin
TIME_ZONE=Europe/Minsk
```

Затем:

```bash
make migrate   # миграции и недостающие индексы: подходит и для новой, и для существующей базы
make admin     # первый администратор: логин и пароль из INITIAL_ADMIN_*
make run       # сервер разработки: http://127.0.0.1:8000
```

Если вы меняли модели, создайте миграцию и примените её. При первом запуске это не нужно — достаточно `make migrate`. Файл миграции коммитьте вместе с моделью:

```bash
make migrations
make migrate
```

Проверки:

```bash
make test      # тесты без PostgreSQL (интеграционные пропускаются)
make test-pg   # все тесты против PostgreSQL: нужен PG_TEST_PASSWORD; остальные PG_TEST_* — по необходимости
make test-gg GG=6   # все тесты против Greengage 6 или 7 в Docker: нужен PG_TEST_PASSWORD
make lint      # проверка кода ruff
make format    # форматирование ruff
```

### Устройство проекта

| Путь | Что там |
|---|---|
| `db/settings.py` | Настройки и переменные окружения |
| `db_statistics/views/` | Обработчики запросов по разделам, `pool.py` — соединения с целевыми базами |
| `db_statistics/queries/` | SQL к целевым базам. Текст зависит от версии сервера и типа базы |
| `db_statistics/metrics.py` | Сбор истории показателей, события и уведомления |
| `db_statistics/job_recovery.py`, `job_locks.py` | Восстановление и блокировки фоновых задач |
| `db_statistics/tests/` | Тесты; `test_integration_*` работают с настоящим сервером БД |
| `static/js/home.js`, `i18n.js` | Интерфейс и его перевод на английский |

Фоновые задачи выполняются в потоках самого приложения, отдельный обработчик не нужен. Служебные данные лежат в SQLite, пароли подключений зашифрованы.

### Браузерные тесты

Тесты Playwright (`tests/e2e`) проверяют вход, сохранённое подключение и вкладки. Нужны запущенное приложение (`make run`) и PostgreSQL. Адрес приложения задаёт `E2E_BASE_URL` (по умолчанию `http://127.0.0.1:8000`).

```bash
pip install -r requirements.txt -r requirements-e2e.txt
python -m playwright install chromium
E2E_PG_PASSWORD=... python -m pytest tests/e2e -q
```

Служебные команды:

- `python manage.py backup_db <файл или каталог>` — копия служебной базы без остановки приложения, с проверкой. На Windows копию читают все, у кого есть доступ к каталогу: выберите закрытый каталог.
- `python manage.py purge_audit --older-than-days 365` — сколько старых записей аудита можно удалить; с `--yes` удаляет их. Сам журнал не очищается.
- `python manage.py encrypt_connection_passwords` — один раз зашифровать пароли подключений, сохранённые открытым текстом после обновления со старой версии. Безопасно повторять.
- `python manage.py recover_maintenance_jobs` — вернуть прерванные фоновые задачи (VACUUM/ANALYZE, PDF-отчёты) в очередь после аварийной остановки. VACUUM FULL и операции старше часа не повторяются: они отмечаются ошибкой. В Docker и при `runserver` это происходит автоматически.

## Команды Make

Полный список с описанием: `make help`.

| Команда | Что делает |
|---|---|
| `make install` | Установить зависимости для разработки |
| `make hooks` | Включить git-хуки проекта для этого клона (один раз после клонирования) |
| `make migrations` | Создать миграции после изменения моделей |
| `make migrate` | Применить миграции и добавить недостающие индексы |
| `make run` | Запустить сервер разработки |
| `make admin` | Создать первого администратора |
| `make test` / `make test-pg` | Тесты без PostgreSQL / все тесты против PostgreSQL |
| `make test-gg GG=6` | Все тесты против Greengage 6 или 7 в Docker |
| `make lint` / `make format` | Проверить код / отформатировать код (ruff) |
| `make docker-build` | Собрать Docker-образ |
| `make docker-run` / `make docker-stop` | Запустить / остановить контейнер |
| `make reset-db` | ОПАСНО: удалить только SQLite-базу (миграции не трогаются), с подтверждением |
