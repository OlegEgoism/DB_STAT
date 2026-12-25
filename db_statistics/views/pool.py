"""Target-database connection handling: parameter building, pooling, and query execution.

Это самая самостоятельная и чувствительная к конкурентности часть: она зависит только от настроек
и psycopg2, без сессий, прав и аудита.
"""

import hashlib
import logging
import selectors
import socket
import threading
import time
from contextlib import closing, contextmanager
from functools import cached_property

import psycopg2
import psycopg2.errors
import psycopg2.extensions
from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from psycopg2.pool import PoolError, ThreadedConnectionPool

from db_statistics.models import PasswordDecryptionError
from db_statistics.queries.common import LOCKED_RELATIONS_SQL

logger = logging.getLogger(__name__)


class ServerNotRespondingError(psycopg2.OperationalError):
    """Целевой сервер не ответил за отведённое время или недавно уже не отвечал."""


# Таймауты statement_timeout и lock_timeout отсчитывает сам сервер БД. Если он завис или пропала
# сеть, они не сработают, и поток приложения ждал бы ответа бесконечно. Поэтому psycopg2 ждёт
# сокет через этот обработчик, а предел ожидания текущего потока задаёт _client_timeout.
_client_wait = threading.local()


@contextmanager
def _client_timeout(seconds):
    """Предел ожидания ответа на одно обращение к серверу для запросов внутри блока."""
    previous = getattr(_client_wait, "seconds", None)
    _client_wait.seconds = seconds
    try:
        yield
    finally:
        _client_wait.seconds = previous


def _wait_for_server(connection):
    seconds = getattr(_client_wait, "seconds", None)
    deadline = None if seconds is None else time.monotonic() + seconds
    while True:
        state = connection.poll()
        if state == psycopg2.extensions.POLL_OK:
            return
        event = selectors.EVENT_READ if state == psycopg2.extensions.POLL_READ else selectors.EVENT_WRITE
        with selectors.DefaultSelector() as selector:
            selector.register(connection.fileno(), event)
            if not selector.select(None if deadline is None else max(deadline - time.monotonic(), 0)):
                raise ServerNotRespondingError(f"сервер не ответил за {seconds} с")


psycopg2.extensions.set_wait_callback(_wait_for_server)


class _LenientTextCursor(psycopg2.extensions.cursor):
    """Курсор, который не падает на тексте в чужой кодировке.

    pg_stat_activity показывает запросы всех баз сервера, и текст из базы не в UTF-8 приходит как есть.
    Обычный курсор поднял бы UnicodeDecodeError, и один чужой запрос ломал бы всю вкладку. Здесь текст
    читается байтами: сначала как UTF-8, затем в кодировке базы, а непонятные символы заменяются на «�».
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        psycopg2.extensions.register_type(psycopg2.extensions.BYTES, self)

    def _text(self, value):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            database_encoding = psycopg2.extensions.encodings.get(self.connection.get_parameter_status("server_encoding"), "utf-8")
            return value.decode("utf-8" if database_encoding == "ascii" else database_encoding, "replace")

    def _decode(self, row):
        return row and tuple(self._text(value) if isinstance(value, bytes) else value for value in row)

    def fetchone(self):
        return self._decode(super().fetchone())

    def fetchmany(self, size=None):
        return [self._decode(row) for row in super().fetchmany(self.arraysize if size is None else size)]

    def fetchall(self):
        return [self._decode(row) for row in super().fetchall()]


class _TargetConnection(psycopg2.extensions.connection):
    """Соединение, которое помнит, приняты ли таймауты при подключении.

    PgBouncer отвергает их («unsupported startup parameter») или, если options перечислен в ignore_startup_parameters,
    молча отбрасывает. Тогда пределы задаются в каждой транзакции. Обычный SET здесь нельзя: при pool_mode = transaction он остался бы
    в сессии, которую PgBouncer потом отдаст чужому приложению.
    """

    has_startup_timeouts = True
    transaction_timeouts = None
    is_greenplum = None

    def limit_transaction(self):
        """Задаёт таймауты до конца текущей транзакции, если они не приняты при подключении."""
        if self.transaction_timeouts:
            with self.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = %s; SET LOCAL lock_timeout = %s", self.transaction_timeouts)


def _are_startup_timeouts_set(connection):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM pg_catalog.pg_settings WHERE name IN ('statement_timeout', 'lock_timeout') AND source = 'client'")
            is_set = cursor.fetchone()[0] == 2
        connection.commit()
    except Exception:
        connection.close()
        raise
    return is_set


def _connect(kwargs):
    """Подключается к серверу; если сервер — это PgBouncer, повторяет без таймаутов в параметрах."""
    if "options" in kwargs:
        try:
            connection = psycopg2.connect(**kwargs)
        except psycopg2.OperationalError as exc:
            if "unsupported startup parameter" not in str(exc):
                raise
        else:
            connection.has_startup_timeouts = _are_startup_timeouts_set(connection)
            return connection
    connection = psycopg2.connect(**{name: value for name, value in kwargs.items() if name != "options"})
    connection.has_startup_timeouts = False
    return connection


# Серверы, которые не ответили вовремя: {(хост, порт): момент, до которого к ним не обращаемся}.
# Без паузы каждый запрос к зависшему серверу занимал бы поток приложения до таймаута,
# и свободных потоков для остальных подключений не осталось бы.
_not_responding = {}


def _ensure_server_responds(server):
    remaining = _not_responding.get(server, 0) - time.monotonic()
    if remaining > 0:
        raise ServerNotRespondingError(f"сервер недавно не ответил, повторная попытка через {remaining:.0f} с")


def _mark_not_responding(server):
    _not_responding[server] = time.monotonic() + settings.DB_NOT_RESPONDING_PAUSE_SECONDS


def _server_addresses(host, port):
    """Адреса сервера по одному: список хостов через запятую и все адреса каждого имени.

    libpq перебирает их сама, но не в асинхронном режиме, который включает _wait_for_server:
    там она ждала бы первый зависший адрес и до исправного не дошла.
    """
    addresses = []
    for name in str(host).split(","):
        found = []
        if not name.startswith("/"):
            try:
                found = list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)))
            except (OSError, UnicodeError):
                pass  # понятную ошибку об имени вернёт сама libpq
        addresses += [{"host": name, "hostaddr": address} for address in found] if len(found) > 1 else [{"host": name}]
    return addresses


# Адрес, по которому сервер ответил последним: с него начинается следующее подключение.
_working_addresses = {}


def _connect_to_any_address(connect, host, port, *, skip_paused=True):
    """Вызывает connect(адрес) по очереди, у каждого адреса свой предел ожидания.

    Зависший адрес на время паузы пропускается: иначе каждое новое соединение снова ждало бы его, а вместе
    с ним и остальные потоки. Если хоть один адрес завис, а другие не подошли, сервер считается зависшим.
    """
    addresses = _server_addresses(host, port)
    if len(addresses) > 1:
        working = _working_addresses.get((host, port))
        addresses.sort(key=lambda address: address != working)
    timed_out, last_error = None, None
    for address in addresses:
        key = (address.get("hostaddr", address["host"]), port, "address")
        if skip_paused and _not_responding.get(key, 0) > time.monotonic():
            timed_out = timed_out or ServerNotRespondingError(f"адрес {key[0]} недавно не ответил")
            continue
        try:
            with _client_timeout(settings.CONNECTION_TIMEOUT_SECONDS):
                connection = connect(address)
        except ServerNotRespondingError as exc:
            timed_out = exc
            if len(addresses) > 1:
                _mark_not_responding(key)
        except psycopg2.OperationalError as exc:
            last_error = exc
        else:
            _working_addresses[(host, port)] = address
            return connection
    raise timed_out or last_error


# Сколько соединение может простоять в пуле без проверки и сколько ждать ответа на проверку.
IDLE_SECONDS_BEFORE_CHECK = 30
IDLE_CHECK_TIMEOUT_SECONDS = 3
# Сколько свободных соединений пул держит готовыми и через сколько секунд простоя закрывает их.
# Без запаса одновременные запросы каждый раз открывали бы новые сессии, а без закрытия процесс
# бессрочно держал бы сессии подключений, которые удалены, отключены или просто не используются.
IDLE_CONNECTIONS_KEPT = 3
IDLE_SECONDS_BEFORE_CLOSE = 120
IDLE_CLEANUP_INTERVAL_SECONDS = 30


def _is_alive(connection, idle_seconds):
    """Живо ли соединение, простоявшее в пуле.

    Данные в сокете простаивающего соединения — это сообщение о закрытии (сервер перезапустили, сессию завершили).
    Обрыв, о котором никто не сообщил (сетевой экран забыл соединение), виден только по запросу.
    """
    with selectors.DefaultSelector() as selector:
        selector.register(connection.fileno(), selectors.EVENT_READ)
        if selector.select(0):
            return False
    if idle_seconds < IDLE_SECONDS_BEFORE_CHECK:
        return True
    try:
        with _client_timeout(IDLE_CHECK_TIMEOUT_SECONDS), connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        connection.commit()
    except psycopg2.Error:
        return False
    return True


class _TargetConnectionPool(ThreadedConnectionPool):
    """Пул, который не подключается к серверу во время паузы, ограничивает время подключения и проверяет простоявшие соединения."""

    def __init__(self, *args, **kwargs):
        self._retired = False
        self._returned_at = {}
        super().__init__(*args, **kwargs)
        # minconn задаёт и число соединений при создании пула, и сколько свободных хранить; запас нужен только второй.
        self.minconn = min(max(self.minconn, IDLE_CONNECTIONS_KEPT), self.maxconn)

    def _connect(self, key=None):
        kwargs = self._kwargs
        server = (kwargs["host"], kwargs["port"])
        # Проверка внутри пула: потоки, ждавшие его замок, не должны по очереди ждать тот же сервер.
        _ensure_server_responds(server)

        try:
            connection = _connect_to_any_address(lambda address: _connect({**kwargs, **address}), *server)
        except ServerNotRespondingError:
            _mark_not_responding(server)
            raise
        if not connection.has_startup_timeouts:
            # Дальше этот пул подключается сразу без них.
            self._kwargs = {name: value for name, value in kwargs.items() if name != "options"}
        # Учёт из psycopg2: родительский _connect() подключился бы сам и занял место в пуле до проверки таймаутов.
        if key is None:
            self._pool.append(connection)
        else:
            self._used[key] = connection
            self._rused[id(connection)] = key
        return connection

    def checkout(self):
        """Соединение из пула; оборвавшиеся за время простоя заменяются новыми."""
        while True:
            connection = self.getconn()
            returned_at = self._returned_at.pop(id(connection), None)
            if returned_at is None or _is_alive(connection, time.monotonic() - returned_at):
                return connection
            self.putconn(connection, close=True)

    def _putconn(self, conn, key=None, close=False):
        close = close or self._retired
        if not close:
            self._returned_at[id(conn)] = time.monotonic()
        super()._putconn(conn, key, close)
        if conn.closed:
            self._returned_at.pop(id(conn), None)

    def close_idle(self):
        """Закрывает соединения, которыми давно не пользовались."""
        oldest = time.monotonic() - IDLE_SECONDS_BEFORE_CLOSE
        with self._lock:
            idle = [connection for connection in self._pool if self._returned_at.get(id(connection), oldest) <= oldest]
            for connection in idle:
                self._pool.remove(connection)
                self._returned_at.pop(id(connection), None)
        for connection in idle:
            connection.close()

    def retire(self):
        """Закрывает свободные соединения сразу, а занятые — когда их вернут.

        closeall() закрыл бы и занятые: он ждал бы конца фоновой операции, а её результат терялся бы.
        """
        with self._lock:
            self._retired = True
            while self._pool:
                self._pool.pop().close()


def _normalize_database_host(host):
    """Нормализует имя хоста базы данных для локальных подключений"""
    normalized_host = (host or "").strip().lower()
    if normalized_host in settings.LOCALHOST_NAMES:
        return settings.LOCALHOST_DB_HOST
    return host


def _connection_kwargs(host, port, database, username, password, ssl=True):
    """Формирует параметры подключения psycopg2.

    Таймауты передаются в самом подключении, поэтому действуют на все запросы
    пула, а не только на отдельные view. См. комментарий к DB_LOCK_TIMEOUT_MS.
    """
    options = f"-c lock_timeout={settings.DB_LOCK_TIMEOUT_MS} -c statement_timeout={settings.DB_STATEMENT_TIMEOUT_MS}"
    return {
        "host": _normalize_database_host(host),
        "port": port,
        "dbname": database,
        "user": username,
        "password": password,
        "connect_timeout": settings.CONNECTION_TIMEOUT_SECONDS,
        "sslmode": "prefer" if ssl else "disable",
        "client_encoding": "UTF8",
        "connection_factory": _TargetConnection,
        "cursor_factory": _LenientTextCursor,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "options": options,
    }


_SERVER_TIMEOUTS_CACHE_SECONDS = 300


def _server_timeouts(db_connection):
    """Таймауты, которые сервер задаёт роли подключения; «—», если узнать их не удалось.

    В соединениях пула действуют таймауты самого приложения, и сервер возвращает их же (в том числе в reset_val).
    Поэтому значения читаются отдельным соединением без этих параметров и запоминаются на несколько минут.
    """
    kwargs = _connection_kwargs(db_connection.host, db_connection.port, db_connection.database, db_connection.username, db_connection.get_password())
    cache_key = "server_timeouts:" + hashlib.sha256(repr(_pool_key(db_connection, True)).encode()).hexdigest()
    timeouts = cache.get(cache_key)
    if timeouts:
        return timeouts
    del kwargs["options"]
    try:
        with closing(_connect_to_any_address(lambda address: psycopg2.connect(**{**kwargs, **address}), kwargs["host"], db_connection.port)) as connection, _client_timeout(settings.CONNECTION_TIMEOUT_SECONDS):
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute("SELECT name, current_setting(name) FROM pg_catalog.pg_settings WHERE name IN ('statement_timeout', 'lock_timeout')")
                timeouts = dict(cursor.fetchall())
    except psycopg2.Error as exc:
        logger.warning("Не удалось прочитать таймауты сервера: %s", exc)
        return {"statement_timeout": "—", "lock_timeout": "—"}
    cache.set(cache_key, timeouts, _SERVER_TIMEOUTS_CACHE_SECONDS)
    return timeouts


def _test_connection_params(host, port, database, username, password, ssl):
    """Проверяет подключение по переданным параметрам."""
    kwargs = _connection_kwargs(host, port, database, username, password, ssl)
    with closing(_connect_to_any_address(lambda address: _connect({**kwargs, **address}), kwargs["host"], port, skip_paused=False)) as connection, _client_timeout(settings.CONNECTION_TIMEOUT_SECONDS):
        # Без autocommit закрытие соединения откатило бы транзакцию и попало в статистику откатов.
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()


class TargetServer:
    """Версия и тип целевого сервера: по ним выбирается вариант SQL.

    Тип определяется по самому серверу, а не по выбору в подключении: пользователь мог ошибиться.
    """

    def __init__(self, connection):
        self._connection = connection
        self.version_num = connection.server_version

    @property
    def is_greenplum(self):
        """Тип сервера за время соединения не меняется, поэтому версия спрашивается один раз на соединение."""
        if self._connection.is_greenplum is None:
            with self._connection.cursor() as cursor:
                cursor.execute("SELECT version()")
                version = cursor.fetchone()[0].lower()
            self._connection.is_greenplum = "greenplum" in version or "greengage" in version
        return self._connection.is_greenplum

    @cached_property
    def locked_relations(self):
        """OID таблиц под ACCESS EXCLUSIVE (или с очередью на неё): функции размера ждали бы их до таймаута."""
        with self._connection.cursor() as cursor:
            cursor.execute(LOCKED_RELATIONS_SQL)
            return [int(row[0]) for row in cursor.fetchall()]


def _query_text(query, connection):
    """SQL, зависящий от версии сервера, передаётся функцией от TargetServer, остальной — готовым текстом."""
    return query(TargetServer(connection)) if callable(query) else query


_connection_pools = {}
_connection_pools_lock = threading.Lock()
# Свой замок на каждое подключение: недоступный сервер не задерживает работу с остальными.
_pool_creation_locks = {}
_idle_cleanup_thread = None


def _close_idle_connections_forever():
    while True:
        time.sleep(IDLE_CLEANUP_INTERVAL_SECONDS)
        with _connection_pools_lock:
            pools = list(_connection_pools.values())
        for pool in pools:
            try:
                pool.close_idle()
            except Exception:
                logger.exception("Не удалось закрыть простаивающие соединения")


def _start_idle_cleanup():
    """Запускает поток очистки при первом пуле: до этого gunicorn ещё мог бы породить процесс, а потоки не переживают fork."""
    global _idle_cleanup_thread
    if _idle_cleanup_thread is None:
        _idle_cleanup_thread = threading.Thread(target=_close_idle_connections_forever, name="db-stat-idle-connections", daemon=True)
        _idle_cleanup_thread.start()


def _pool_key(db_connection, ssl):
    """Ключ пула: слепок текущих параметров подключения.

    Если пользователь меняет хост/пользователя/пароль сохранённого
    подключения, ключ меняется вместе с ними, и код ниже сам закрывает пул со
    старыми параметрами — новые соединения не создаются с устаревшим паролем.
    """
    # В ключе хранится отпечаток пароля, а не сам пароль: ключи пулов видны в отладке и дампах памяти.
    password_fingerprint = hashlib.sha256(db_connection.get_password().encode("utf-8")).hexdigest()
    return (db_connection.pk, db_connection.host, db_connection.port, db_connection.database, db_connection.username, password_fingerprint, ssl, settings.DB_LOCK_TIMEOUT_MS, settings.DB_STATEMENT_TIMEOUT_MS)


def _get_connection_pool(db_connection, ssl):
    """Возвращает пул psycopg2-соединений для этого подключения, создавая его при необходимости."""
    key = _pool_key(db_connection, ssl)
    with _connection_pools_lock:
        if key in _connection_pools:
            return _connection_pools[key]
        creation_lock = _pool_creation_locks.setdefault(db_connection.pk, threading.Lock())
    with creation_lock:
        with _connection_pools_lock:
            if key in _connection_pools:
                return _connection_pools[key]
        pool = _TargetConnectionPool(settings.DB_CONNECTION_POOL_MIN_CONN, settings.DB_CONNECTION_POOL_MAX_CONN, **_connection_kwargs(db_connection.host, db_connection.port, db_connection.database, db_connection.username, db_connection.get_password(), ssl))
        with _connection_pools_lock:
            stale_pools = [_connection_pools.pop(existing) for existing in list(_connection_pools) if existing[0] == db_connection.pk]
            _connection_pools[key] = pool
            _start_idle_cleanup()
    for stale_pool in stale_pools:
        stale_pool.retire()
    return pool


def _close_connection_pools_for(connection_id):
    """Закрывает и забывает все пулы соединений для указанного подключения (например, при удалении)."""
    with _connection_pools_lock:
        stale_pools = [_connection_pools.pop(existing) for existing in list(_connection_pools) if existing[0] == connection_id]
    for stale_pool in stale_pools:
        stale_pool.retire()


def _apply_session_timeouts(connection, statement_ms, lock_ms):
    """Задаёт таймауты сессии и фиксирует их, не трогая открытую транзакцию вызывающего кода.

    SET откатывается вместе с транзакцией, поэтому значение фиксируется коммитом;
    вызывается только на чистом соединении из пула.
    """
    with connection.cursor() as cursor:
        cursor.execute(f"SET statement_timeout = {int(statement_ms)}")
        cursor.execute(f"SET lock_timeout = {int(lock_ms)}")
    if not connection.autocommit:
        connection.commit()


def _restore_session_timeouts(connection):
    """Возвращает таймауты сессии к значениям из параметров подключения перед отдачей в пул."""
    with connection.cursor() as cursor:
        if connection.has_startup_timeouts:
            cursor.execute("RESET statement_timeout")
            cursor.execute("RESET lock_timeout")
        cursor.execute("RESET application_name")


@contextmanager
def _open_database_connection(db_connection, ssl=True, background=False):
    """Берёт соединение с сохранённой базой данных из пула этого подключения.

    Соединение возвращается в пул при выходе из блока `with` вместо того,
    чтобы закрывать сокет и открывать новый на каждый запрос — это особенно
    важно для часто опрашиваемых панелей (активные запросы/сессии/блокировки).
    Если соединение осталось в аварийном состоянии (ошибка внутри блока) или
    оказалось нежизнеспособным, оно закрывается и не возвращается в пул, чтобы
    следующий запрос получил заведомо рабочее соединение.

    background=True для фоновых задач (VACUUM, PDF): им выставляются более
    длинный statement_timeout и отдельный lock_timeout, а после выхода таймауты
    возвращаются к обычным значениям, чтобы пул не сохранил их для других запросов.
    """
    server = (_normalize_database_host(db_connection.host), db_connection.port)
    _ensure_server_responds(server)
    pool = _get_connection_pool(db_connection, ssl)
    connection = pool.checkout()
    # Сервер отменяет запрос сам и успевает сообщить об этом; клиентский предел чуть больше и нужен, только если сервер молчит.
    statement_timeout_ms = settings.DB_BACKGROUND_STATEMENT_TIMEOUT_MS if background else settings.DB_STATEMENT_TIMEOUT_MS
    with _client_timeout(statement_timeout_ms / 1000 + settings.DB_CLIENT_TIMEOUT_MARGIN_SECONDS if statement_timeout_ms else None):
        discard = False
        if not connection.has_startup_timeouts:
            connection.transaction_timeouts = (statement_timeout_ms, settings.DB_BACKGROUND_LOCK_TIMEOUT_MS if background else settings.DB_LOCK_TIMEOUT_MS)
        elif background:
            try:
                _apply_session_timeouts(connection, settings.DB_BACKGROUND_STATEMENT_TIMEOUT_MS, settings.DB_BACKGROUND_LOCK_TIMEOUT_MS)
            except psycopg2.Error:
                pool.putconn(connection, close=True)
                raise
        try:
            if not background:
                connection.limit_transaction()
            yield connection
        except ServerNotRespondingError:
            discard = True
            # Долгую фоновую операцию через PgBouncer сервер сам не прервёт: истёк предел приложения, а сервер исправен.
            if connection.has_startup_timeouts or not background:
                _mark_not_responding(server)
            raise
        except Exception:
            discard = True
            raise
        finally:
            if connection.closed:
                discard = True
            elif not discard:
                try:
                    if connection.autocommit:
                        if background:
                            _restore_session_timeouts(connection)
                        connection.autocommit = False
                    else:
                        # Не rollback(): он увеличивал бы долю откатов, которую показывает само приложение.
                        connection.commit()
                        if background:
                            _restore_session_timeouts(connection)
                            connection.commit()
                except psycopg2.Error:
                    discard = True
            pool.putconn(connection, close=discard)


def _execute_and_fetch(connection, queries):
    """Выполняет запросы и возвращает строки каждого.

    Если база не в UTF-8, сервер сам переводит текст и отвергает символы, которых в её кодировке нет, — например,
    в чужом запросе из pg_stat_activity. Тогда запросы повторяются без перевода, а текст разбирает _LenientTextCursor.
    """

    def run():
        resultsets = []
        connection.limit_transaction()
        with connection.cursor() as cursor:
            for query, params in queries:
                cursor.execute(_query_text(query, connection), params or [])
                resultsets.append(cursor.fetchall())
        return resultsets

    try:
        return run()
    except (psycopg2.errors.UntranslatableCharacter, psycopg2.errors.CharacterNotInRepertoire):
        connection.rollback()
        with connection.cursor() as cursor:
            # LOCAL: действует до конца транзакции. psycopg2 продолжает отправлять запросы в UTF-8.
            cursor.execute("SET LOCAL client_encoding TO 'SQL_ASCII'")
        return run()


class SectionReader:
    """Читает независимые разделы через одно соединение: ошибка одного раздела не мешает остальным.

    Отдельное соединение и его настройка на каждый раздел отчёта давали больше 200 обращений к серверу:
    на медленной сети он строился в несколько раз дольше. Транзакция у каждого раздела своя, после обрыва
    следующий раздел получает новое соединение.
    """

    def __init__(self, db_connection, *, background=False):
        self._background = background
        self._db_connection = db_connection
        self._context = None
        self._connection = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._close()

    def _close(self, exc=None):
        context, self._context, self._connection = self._context, None, None
        if context is None:
            return
        try:
            context.__exit__(type(exc) if exc else None, exc, exc.__traceback__ if exc else None)
        except psycopg2.Error:
            pass  # та же ошибка, о ней уже сообщил fetch

    def fetch(self, query, params=None):
        if self._connection is None:
            context = _open_database_connection(self._db_connection, background=self._background)
            self._connection = context.__enter__()
            self._context = context
        try:
            rows = _execute_and_fetch(self._connection, [(query, params)])[0]
            self._connection.commit()
            return rows
        except psycopg2.Error as exc:
            if isinstance(exc, ServerNotRespondingError) or self._connection.closed:
                self._close(exc)
            else:
                self._connection.rollback()
            raise


def _fetch_db_rows(db_connection, query, params=None, background=False):
    """Выполняет запрос и возвращает все строки результата."""
    with _open_database_connection(db_connection, background=background) as connection:
        return _execute_and_fetch(connection, [(query, params)])[0]


def _fetch_db_row(db_connection, query, params=None):
    """Выполняет запрос и возвращает первую строку результата."""
    rows = _fetch_db_rows(db_connection, query, params)
    return rows[0] if rows else None


def _fetch_db_resultsets(db_connection, *queries):
    """Выполняет несколько запросов в одном соединении."""
    with _open_database_connection(db_connection) as connection:
        return _execute_and_fetch(connection, queries)


def _safe_db_error_message(action_description, exc):
    """Логирует подробности ошибки БД и возвращает безопасное сообщение для клиента.

    Сырой текст исключения psycopg2/драйвера может содержать имена схем, таблиц
    и другие внутренние детали целевой БД, которые не должны попадать в ответ
    пользователю (в том числе Аналитику с ограниченным доступом).
    """
    if isinstance(exc, PasswordDecryptionError):
        logger.warning("%s: %s", action_description, exc)
        return f"{action_description}. {PASSWORD_UNREADABLE_MESSAGE}"
    logger.warning("%s", action_description, exc_info=exc)
    return f"{action_description}. Подробности см. в журнале сервера приложения"


def _query_or_error(action_description, fn):
    """Выполняет запрос к целевой БД, превращая ошибки драйвера в безопасный JSON-ответ.

    Перехватывает только ``psycopg2.Error`` — ошибки самой целевой БД (сеть,
    авторизация, синтаксис SQL и т.п.). Программные ошибки (KeyError, TypeError
    и другие баги в обработке результата) не перехватываются и всплывают как
    обычно, а не маскируются под «ошибку базы данных».

    Возвращает (результат fn(), None) при успехе или (None, JsonResponse) при
    ошибке БД — вызывающий код должен вернуть этот JsonResponse клиенту.
    """
    try:
        return fn(), None
    except psycopg2.Error as exc:
        return None, _db_error_response(action_description, exc)


# Коды SQLSTATE, которые означают не ошибку запроса, а перегрузку или блокировку.
LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"
QUERY_CANCELED_SQLSTATE = "57014"
LOCKED_MESSAGE = "Объект заблокирован другой транзакцией: посмотрите вкладку «Блокировки»"
TIMEOUT_MESSAGE = "Запрос не уложился в допустимое время: попробуйте позже или сузьте фильтр"
NOT_RESPONDING_MESSAGE = "Сервер БД не отвечает: проверьте его доступность и повторите через несколько секунд"
PASSWORD_UNREADABLE_MESSAGE = "Ключ шифрования изменился: введите пароль подключения заново"
POOL_EXHAUSTED_MESSAGE = "Превышен лимит соединений с целевой БД: попробуйте позже"


def _db_error_response(action_description, exc):
    """Ответ для ошибки БД: блокировка, таймаут и исчерпанный пул — 503 с понятной причиной, остальное — 400."""
    if isinstance(exc, ServerNotRespondingError):
        logger.warning("%s: %s", action_description, exc)
        return JsonResponse({"ok": False, "message": f"{action_description}. {NOT_RESPONDING_MESSAGE}"}, status=503)
    # PoolError — подкласс psycopg2.Error без SQLSTATE, поэтому проверяется первым:
    # его бросает pool.getconn(), когда все соединения пула заняты.
    if isinstance(exc, PoolError):
        logger.warning("%s: пул соединений с целевой БД исчерпан", action_description)
        return JsonResponse({"ok": False, "message": f"{action_description}. {POOL_EXHAUSTED_MESSAGE}"}, status=503)
    sqlstate = getattr(exc, "pgcode", None)
    if sqlstate in (LOCK_NOT_AVAILABLE_SQLSTATE, QUERY_CANCELED_SQLSTATE):
        reason = LOCKED_MESSAGE if sqlstate == LOCK_NOT_AVAILABLE_SQLSTATE else TIMEOUT_MESSAGE
        logger.info("%s: SQLSTATE %s", action_description, sqlstate)
        return JsonResponse({"ok": False, "message": f"{action_description}. {reason}"}, status=503)
    return JsonResponse({"ok": False, "message": _safe_db_error_message(action_description, exc)}, status=400)
