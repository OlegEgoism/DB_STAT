# Installation, running and development of DB STAT

The short description is in the [README](../README.en.md), the [user guide](USER_GUIDE.en.md) explains how to use the application, and the [CHANGELOG](../CHANGELOG.en.md) lists changes by version.

## Running in Docker

Image on Docker Hub: [olegegoism/db-stat](https://hub.docker.com/r/olegegoism/db-stat).

```bash
docker run -d --name db-stat --restart unless-stopped -p 8000:8000 \
  -v db-stat-data:/app/data \
  -e SECRET_KEY='<random string>' \
  -e DB_CONNECTION_ENCRYPTION_KEY='<another random string>' \
  -e INITIAL_ADMIN_PASSWORD='<administrator password>' \
  -e TIME_ZONE=Europe/Minsk \
  olegegoism/db-stat:latest
```

- Replace `Europe/Minsk` with your own time zone.
- Random strings: `openssl rand -hex 32`. Keep them: saved connection passwords cannot be decrypted without the same `DB_CONNECTION_ENCRYPTION_KEY`.
- Without `INITIAL_ADMIN_PASSWORD` the application generates the administrator password and shows it once in `docker logs`.
- Data is kept in the `db-stat-data` volume. Without `-v` it goes to an anonymous volume, which is deleted together with the container when you use `--rm`.
- Open http://localhost:8000 and sign in as `admin` (or the value of `INITIAL_ADMIN_LOGIN`).
- The container applies migrations and missing indexes itself on every start.
- To build the image from sources: `docker build -t db-stat .`. Run it with the same `docker run` command, but replace `olegegoism/db-stat:latest` with `db-stat`.

## Update

Read "Before you update" in the [CHANGELOG](../CHANGELOG.en.md): it says what will change.

### Docker

1. Back up the data as described [below](#backup).
2. Replace the container:

```bash
docker pull olegegoism/db-stat:latest
docker stop -t 40 db-stat && docker rm db-stat
```

3. Start it with the same `docker run` command, with the same `-v` and `-e` options. Data stays in the `db-stat-data` volume, and migrations are applied automatically.

Remove the container only if the data is in a named volume (`-v db-stat-data:/app/data`): an anonymous volume will not be attached to the new container.

### Without Docker

Stop the application, copy its database and update the code:

```bash
cp db.sqlite3 db-stat-backup.sqlite3
git pull
pip install -r requirements.txt
python manage.py migrate --noinput --fake-initial
python manage.py ensure_indexes
```

Start the application again. For a production server with `DEBUG=False`, also run `python manage.py collectstatic --noinput` first.

### Going back to the previous version

Migrations change the application database, so the previous version needs a copy made before the update. Restore it and start the previous image or code.

## Backup

All data (users, connections, favorites, audit log) is in the `db-stat-data` volume. Copy it while the container is stopped: a copy of a running SQLite database may turn out inconsistent.

```bash
docker stop db-stat
docker run --rm -v db-stat-data:/data -v "$(pwd)":/backup alpine \
  tar czf /backup/db-stat-backup-$(date +%Y%m%d-%H%M%S).tar.gz -C /data .
docker start db-stat
```

Restore from `<archive>.tar.gz`:

```bash
docker stop db-stat
docker run --rm -v db-stat-data:/data -v "$(pwd)":/backup alpine \
  sh -c "rm -rf /data/* && tar xzf /backup/<archive>.tar.gz -C /data"
docker start db-stat
```

The `backup_db` command copies the database without stopping the application. It also verifies the copy, so it suits cron:

```bash
docker exec -u appuser db-stat python manage.py backup_db /app/data
```

The file `db-stat-<date>.sqlite3` appears in the data volume. Move it to another disk: `docker cp db-stat:/app/data/<file> .`. Keep `DB_CONNECTION_ENCRYPTION_KEY` separately: without it, connection passwords in the copy cannot be read.

## Users and access

- A superuser creates accounts in Django admin: http://localhost:8000/admin/ or the gear button next to the login.
- The creator of a connection or a superuser grants access to it: the lock button next to the connection list.
- Only the creator can edit or delete a connection. If they have left, a superuser assigns another one in Django admin, in the connection creator field.

## Common problems

- **The page does not open.** Check `docker logs db-stat`. If port 8000 is busy, use `-p 8080:8000`.
- **Stopping during VACUUM or a report.** Docker waits 10 seconds by default. Give the job more time: `docker stop -t 40 db-stat`. An interrupted job starts again after launch, and its previous run on the database server is terminated. VACUUM FULL is not repeated.
- **Other users' queries are not visible.** The connection role needs statistics rights: `GRANT pg_monitor TO <role>;` (PostgreSQL 10+, Greenplum/Greengage 7). On older versions only a superuser sees other users' queries.
- **PgBouncer.** Connecting through it works, including `pool_mode = transaction`: the application sets its timeouts inside every transaction. The duration of VACUUM is then limited by the application itself and the lock wait limit does not apply, so a direct connection is more reliable for maintenance.
- **Opening by the server IP.** Add to the `docker run` command (the container must be recreated): `-e ALLOWED_HOSTS=<ip>,localhost,127.0.0.1 -e CSRF_TRUSTED_ORIGINS=http://<ip>:8000`.
- **Database on this computer.** In the connection use `localhost`: the application replaces it with the host address (`LOCALHOST_DB_HOST`, `host.docker.internal` in the image). Address `127.0.0.1` inside the container means the container itself.
- **HTTP 503 "The connection limit for the target database is exceeded".** See "Connection budget" below.

## Settings

The full list is in [.env.example](../.env.example). Main ones:

| Variable | Default | When to change |
|---|---|---|
| `SECRET_KEY` | an insecure string | Always set your own key |
| `DB_CONNECTION_ENCRYPTION_KEY` | equal to `SECRET_KEY` | Set it separately before saving the first connection |
| `INITIAL_ADMIN_PASSWORD` | random (`admin` with `DEBUG=True`) | Set it on the first start |
| `INITIAL_ADMIN_LOGIN`, `INITIAL_ADMIN_EMAIL` | `admin`, `admin@example.com` | If you need other values |
| `TIME_ZONE` | `Europe/Minsk` | Set your own time zone: without it dates are shown in Europe/Minsk |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | If you open the application by a server IP or another name |
| `CSRF_TRUSTED_ORIGINS` | derived from `ALLOWED_HOSTS` | Together with `ALLOWED_HOSTS`: full addresses with `http://` or `https://` |
| `SECURE_PROXY_SSL_HEADER`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_SSL_REDIRECT` | `False` | Behind a reverse proxy with HTTPS set them to `True` |
| `CLIENT_ADDRESS_HEADER` | empty | Behind a reverse proxy: the header with the client address, such as `X-Forwarded-For`. Without it, the login lockout after 5 wrong passwords is shared by all clients of the proxy |
| `DB_BACKGROUND_STATEMENT_TIMEOUT_MS` | `600000` | Limit for VACUUM, ANALYZE and PDF sections. Raise it if VACUUM of large tables does not finish in 10 minutes; `0` means no limit |
| `REPORT_RETENTION_DAYS` | `90` | How many days to keep finished PDF reports; `0` keeps them forever |
| `METRICS_INTERVAL_SECONDS` | `300` | How often to poll connections for the history on the Server health tab; `0` turns it off |
| `METRICS_RETENTION_DAYS` | `30` | How many days to keep metric history and closed events |
| `ALERT_WEBHOOK_URL` | empty | Where to send critical events and their end: an incoming webhook of Slack, Mattermost or Rocket.Chat |
| `LANGUAGE_CODE` | `ru` | Default interface language: `ru` or `en` |
| `GUNICORN_WORKERS` | `3` | Number of worker processes in the container |
| `GUNICORN_THREADS` | `8` | Threads per process: spare threads keep a hung database server from occupying them all |
| `LOCALHOST_DB_HOST` | `127.0.0.1` (`host.docker.internal` in the image) | Address that replaces `localhost` in connections |

### Connection budget

Each gunicorn worker keeps its own pool: up to `DB_CONNECTION_POOL_MAX_CONN` connections (default 10) per saved connection. Total on a target database ≈ `GUNICORN_WORKERS` × `DB_CONNECTION_POOL_MAX_CONN` × number of connections. This must fit into the target database's `max_connections`. When the pool is exhausted, the application responds with 503. Connections that are not used for 2 minutes are closed.

## Development

### Windows (PowerShell)

Use direct Python commands instead of the Make targets below. From the project root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
```

Create `.env` as described below (with your own keys and administrator password), then:

```powershell
python manage.py check
python manage.py migrate --noinput --fake-initial
python manage.py ensure_indexes
python manage.py ensure_initial_admin
python manage.py runserver 127.0.0.1:8000
```

Use `makemigrations` only after changing models; a first installation uses the existing migrations.
For tests, run `python manage.py collectstatic --noinput`, then `python manage.py test`.
Test job locks without installing Django: `python -m unittest db_statistics.tests.test_job_locks -v`.

Background job locks use Python's built-in `msvcrt` on Windows and `fcntl` on Linux/macOS; neither needs a pip installation.
Keep lock files on a local temporary filesystem shared by all application processes on the host.
Gunicorn and `docker-entrypoint.sh` target Linux. On Windows, use `runserver` for development or a Linux Docker container for deployment.
If installing `psycopg2` requires a source build, install C build tools and PostgreSQL headers/libraries (`pg_config` on PATH); this prerequisite is separate from the `fcntl` fix.

### Linux/macOS

Requires Python 3.12+ (the Docker image is built on 3.13). Run all commands in this section from the project root — the folder that contains the `Makefile`.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
make install
```

Create a `.env` file in the project root. Minimum (all variables are in `.env.example`):

```
DEBUG=True
SECRET_KEY=<random string>
INITIAL_ADMIN_PASSWORD=admin
TIME_ZONE=Europe/Minsk
```

Then:

```bash
make migrate   # migrations and missing indexes: works for both a new and an existing database
make admin     # first administrator: login and password from INITIAL_ADMIN_*
make run       # development server: http://127.0.0.1:8000
```

If you changed models, create a migration and apply it. On the first run this is not needed — `make migrate` is enough. Commit the migration file together with the model:

```bash
make migrations
make migrate
```

Checks:

```bash
make test      # tests without PostgreSQL (integration tests are skipped)
make test-pg   # all tests against PostgreSQL: requires PG_TEST_PASSWORD; other PG_TEST_* variables as needed
make test-gg GG=6   # all tests against Greengage 6 or 7 in Docker: requires PG_TEST_PASSWORD
make lint      # ruff check
make format    # ruff format
```

### Project structure

| Path | Contents |
|---|---|
| `db/settings.py` | Settings and environment variables |
| `db_statistics/views/` | Request handlers by page; `pool.py` holds connections to target databases |
| `db_statistics/queries/` | SQL for target databases. The text depends on server version and database type |
| `db_statistics/metrics.py` | Metric history, events and notifications |
| `db_statistics/job_recovery.py`, `job_locks.py` | Recovery and locks of background jobs |
| `db_statistics/tests/` | Tests; `test_integration_*` work with a real database server |
| `static/js/home.js`, `i18n.js` | The interface and its English translation |

Background jobs run in threads of the application itself, so no separate worker is needed. Application data is stored in SQLite, and connection passwords are encrypted.

### Browser tests

Playwright tests (`tests/e2e`) check sign-in, a saved connection and the tabs. They need a running application (`make run`) and PostgreSQL. The application address is set by `E2E_BASE_URL` (default `http://127.0.0.1:8000`).

```bash
pip install -r requirements.txt -r requirements-e2e.txt
python -m playwright install chromium
E2E_PG_PASSWORD=... python -m pytest tests/e2e -q
```

Service commands:

- `python manage.py backup_db <file or directory>` — a verified copy of the application database without stopping it. On Windows everyone with access to the folder can read the copy, so choose a private folder.
- `python manage.py purge_audit --older-than-days 365` — how many old audit records can be deleted; with `--yes` it deletes them. The log is never cleaned automatically.
- `python manage.py encrypt_connection_passwords` — run once to encrypt connection passwords stored in plain text after an upgrade from an old version. Safe to repeat.
- `python manage.py recover_maintenance_jobs` — requeue interrupted background jobs (VACUUM/ANALYZE, PDF reports) after an abrupt stop. VACUUM FULL and operations older than an hour are not repeated: they are marked as failed. Happens automatically in Docker and with `runserver`.

## Make commands

Full list with descriptions: `make help`.

| Command | What it does |
|---|---|
| `make install` | Install development dependencies |
| `make hooks` | Enable the project's git hooks for this clone (once, after cloning) |
| `make migrations` | Create migrations after model changes |
| `make migrate` | Apply migrations and add missing indexes |
| `make run` | Start the development server |
| `make admin` | Create the first administrator |
| `make test` / `make test-pg` | Tests without PostgreSQL / all tests against PostgreSQL |
| `make test-gg GG=6` | All tests against Greengage 6 or 7 in Docker |
| `make lint` / `make format` | Check code / format code (ruff) |
| `make docker-build` | Build the Docker image |
| `make docker-run` / `make docker-stop` | Start / stop the container |
| `make reset-db` | DANGEROUS: delete only the SQLite database (migrations are kept), with confirmation |
