"""Браузерные smoke-тесты: вход, сохранённое подключение, вкладки данных, поиск и выход.

Нужны запущенное приложение (E2E_BASE_URL) и PostgreSQL из E2E_PG_*. Тесты сохраняют
подключение к этой базе и на время работы создают в ней таблицы с префиксом e2e_.
Каждый тест работает в своём контексте браузера, подготовка идемпотентна, поэтому тесты
можно запускать по отдельности и в любом порядке.
"""

import os
import re
import threading

import psycopg2
import pytest
from playwright.sync_api import expect
from psycopg2 import sql

ADMIN_LOGIN = os.getenv("E2E_ADMIN_LOGIN", "admin")
ADMIN_PASSWORD = os.getenv("E2E_ADMIN_PASSWORD", "admin12345")

PG_HOST = os.getenv("E2E_PG_HOST", "127.0.0.1")
PG_PORT = int(os.getenv("E2E_PG_PORT", "5432"))
PG_USER = os.getenv("E2E_PG_USER", "postgres")
PG_PASSWORD = os.getenv("E2E_PG_PASSWORD", "")
PG_DATABASE = os.getenv("E2E_PG_DATABASE", "postgres")

CONNECTION_NAME = "E2E PostgreSQL"
# Две таблицы с именами, которые поиск различает: по «e2e_toast_probe» найдётся только первая.
TOAST_PROBE_TABLES = ("e2e_toast_probe", "e2e_toast_other")
# Загрузка запросов к PostgreSQL может занять заметное время, поэтому ждём дольше обычного.
SLOW_TIMEOUT_MS = 10_000

HOME_URL = re.compile(r"^https?://[^/]+/$")
LOGIN_URL = re.compile(r"/login/$")

# Вкладки с данными: пункт меню, тело таблицы, счётчик записей.
DATA_TABS = [("tables", "tableSizesTableBody", "tableSizesCount"), ("temp-tables", "tempTablesTableBody", "tempTablesCount"), ("toast-tables", "toastTablesTableBody", "toastTablesCount")]


def login(page):
    page.goto("/login/")
    page.locator("#identifierInput").fill(ADMIN_LOGIN)
    page.locator("#passwordInput").fill(ADMIN_PASSWORD)
    # Имя кнопки «Войти» в доступности содержит глиф иконки, поэтому находим её по форме.
    page.locator("form button[type='submit']").click()
    expect(page).to_have_url(HOME_URL)
    expect(page.locator("#logoutForm")).to_be_attached()
    wait_for_connection_list(page)


def wait_for_connection_list(page):
    # До ответа /connections/ селектор подключений показывает «Загрузка подключений...».
    expect(page.locator("#connectionSelectLabel")).not_to_have_text("Загрузка подключений...", timeout=SLOW_TIMEOUT_MS)


def create_saved_connection(page):
    """Сохраняет подключение к PostgreSQL тем же запросом, что отправляет форма «Новое подключение»."""
    payload = {"name": CONNECTION_NAME, "host": PG_HOST, "port": PG_PORT, "database": PG_DATABASE, "user": PG_USER, "password": PG_PASSWORD, "db_type": "PostgreSQL"}
    result = page.evaluate(
        """async (payload) => {
            const csrf = document.cookie.split('; ').find(item => item.startsWith('csrftoken='));
            const response = await fetch('/connections/', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf ? csrf.split('=')[1] : ''},
                body: JSON.stringify(payload),
            });
            return {status: response.status, body: await response.json()};
        }""",
        payload,
    )
    # 201 — подключение создано; 200 — оно уже было и обновлено на месте.
    assert result["status"] in (200, 201), result
    assert result["body"]["ok"] is True, result


def select_connection(page):
    page.locator("#connectionSelectToggle").click()
    page.locator("#connectionSelectMenu").get_by_role("option", name=CONNECTION_NAME, exact=True).click()
    expect(page.locator("#connectionSelectLabel")).to_have_text(CONNECTION_NAME)


def open_home_with_connection(page):
    login(page)
    create_saved_connection(page)
    page.reload()
    wait_for_connection_list(page)
    select_connection(page)


def open_tab(page, tab_id):
    page.locator(f'#sidebar .nav-item[data-page="{tab_id}"]').click()
    expect(page.locator(f"#page-{tab_id}")).to_have_class(re.compile(r"\bactive\b"))


def is_toast_list_request(response):
    return response.request.method == "POST" and response.url.endswith("/toast-tables/sizes/")


def connect_to_postgres():
    connection = psycopg2.connect(host=PG_HOST, port=PG_PORT, user=PG_USER, password=PG_PASSWORD, dbname=PG_DATABASE, connect_timeout=5)
    connection.autocommit = True
    return connection


@pytest.fixture
def postgres():
    """Отдельное соединение с PostgreSQL: схема e2e_probe создаётся заново и удаляется после теста."""
    connection = connect_to_postgres()
    try:
        with connection.cursor() as cursor:
            cursor.execute("DROP SCHEMA IF EXISTS e2e_probe CASCADE")
            cursor.execute("CREATE SCHEMA e2e_probe")
        yield connection
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP SCHEMA IF EXISTS e2e_probe CASCADE")
        connection.close()


@pytest.fixture
def toast_probe_tables():
    """Создаёт таблицы с крупными случайными значениями: PostgreSQL выносит их в TOAST.

    Значения случайные (md5), иначе сжатие уместит их в страницу основной таблицы и TOAST-таблица
    окажется пустой. Таблицы удаляются после теста.
    """
    connection = connect_to_postgres()
    try:
        with connection.cursor() as cursor:
            for table in TOAST_PROBE_TABLES:
                cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
                cursor.execute(sql.SQL("CREATE TABLE {} (id integer PRIMARY KEY, payload text)").format(sql.Identifier(table)))
                cursor.execute(sql.SQL("INSERT INTO {} (id, payload) VALUES (1, (SELECT string_agg(md5(random()::text), '') FROM generate_series(1, 4000)))").format(sql.Identifier(table)))
        yield TOAST_PROBE_TABLES
    finally:
        with connection.cursor() as cursor:
            for table in TOAST_PROBE_TABLES:
                cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
        connection.close()


def test_login_page_rejects_wrong_password(page):
    page.goto("/login/")
    expect(page.get_by_role("heading", name="DB STAT")).to_be_visible()

    page.locator("#identifierInput").fill(ADMIN_LOGIN)
    page.locator("#passwordInput").fill("wrong-password-e2e")
    page.locator("form button[type='submit']").click()

    expect(page.locator(".alert-danger")).to_contain_text("Неверный логин, почта или пароль")
    expect(page).to_have_url(LOGIN_URL)


def test_admin_login_opens_home_without_js_errors(page):
    js_errors = []

    def remember_console_error(message):
        if message.type == "error":
            js_errors.append(message.text)

    page.on("console", remember_console_error)
    page.on("pageerror", lambda error: js_errors.append(str(error)))

    login(page)

    sidebar = page.locator("#sidebar")
    for tab_id in ("database-overview", "tables", "temp-tables", "toast-tables", "settings"):
        expect(sidebar.locator(f'.nav-item[data-page="{tab_id}"]')).to_be_attached()
    expect(sidebar.locator('.nav-item[data-page="settings"]')).to_be_visible()
    assert js_errors == []


def test_saved_connection_appears_in_selector_after_reload(page):
    login(page)
    create_saved_connection(page)
    page.reload()
    wait_for_connection_list(page)

    page.locator("#connectionSelectToggle").click()
    expect(page.locator("#connectionSelectMenu").get_by_role("option", name=CONNECTION_NAME, exact=True)).to_be_visible()


def test_data_tabs_finish_loading_without_undefined(page):
    open_home_with_connection(page)

    for tab_id, body_id, count_id in DATA_TABS:
        open_tab(page, tab_id)
        body = page.locator(f"#{body_id}")
        count = page.locator(f"#{count_id}")
        expect(body).not_to_contain_text("Загрузка", timeout=SLOW_TIMEOUT_MS)
        # Счётчик остаётся «Нет данных», пока запрос не отрисован: при ошибке он тоже не меняется.
        expect(count).not_to_have_text("Нет данных", timeout=SLOW_TIMEOUT_MS)
        expect(body).not_to_contain_text("undefined")


def test_toast_tab_search_filters_rows(page, toast_probe_tables):
    first, second = toast_probe_tables
    open_home_with_connection(page)
    open_tab(page, "toast-tables")
    body = page.locator("#toastTablesTableBody")
    expect(body).to_contain_text(first, timeout=SLOW_TIMEOUT_MS)
    expect(body).to_contain_text(second)

    search = page.locator("#toastTableSearchInput")
    with page.expect_response(is_toast_list_request) as response_info:
        search.fill(first)
    assert response_info.value.ok
    expect(body.locator("tr")).to_have_count(1, timeout=SLOW_TIMEOUT_MS)
    expect(body).to_contain_text(first)
    expect(body).not_to_contain_text(second)

    with page.expect_response(is_toast_list_request) as response_info:
        search.fill("e2e-no-such-table")
    assert response_info.value.ok
    expect(body).not_to_contain_text(first, timeout=SLOW_TIMEOUT_MS)


def test_logout_returns_to_login_and_protects_home(page):
    login(page)

    page.locator("#logoutForm button[type='submit']").click()
    expect(page).to_have_url(LOGIN_URL)
    expect(page.locator("#identifierInput")).to_be_visible()

    page.goto("/")
    expect(page).to_have_url(LOGIN_URL)


def test_lost_session_opens_login_instead_of_an_error(page):
    open_home_with_connection(page)
    page.context.clear_cookies(name="sessionid")

    page.locator('#sidebar .nav-item[data-page="tables"]').click()

    expect(page).to_have_url(re.compile(r"/login/\?expired=1$"))
    expect(page.locator(".alert-info")).to_contain_text("Сессия завершена")


def test_query_text_opens_in_a_window(page):
    with psycopg2.connect(host=PG_HOST, port=PG_PORT, user=PG_USER, password=PG_PASSWORD, dbname=PG_DATABASE) as sleeper:
        thread = threading.Thread(target=lambda: sleeper.cursor().execute("SELECT pg_sleep(8), 'e2e_long_query'"), daemon=True)
        thread.start()
        open_home_with_connection(page)
        open_tab(page, "queries")
        preview = page.locator("#activeQueriesTableBody [data-sql-view]", has_text="e2e_long_query")
        expect(preview).to_be_visible(timeout=SLOW_TIMEOUT_MS)
        preview.click()
        expect(page.locator("#sqlViewText")).to_contain_text("e2e_long_query")
        thread.join(10)


def test_new_pages_show_data(page):
    open_home_with_connection(page)
    for tab, body, text in (("health", "healthChecksTableBody", "Подключения"), ("indexes", "indexesTableBody", ""), ("statements", "statementsTableBody", "")):
        open_tab(page, tab)
        expect(page.locator(f"#{body}")).not_to_contain_text(re.compile("Загрузка|Проверка сервера|Не удалось"), timeout=SLOW_TIMEOUT_MS)
        expect(page.locator(f"#{body}")).to_contain_text(text)


def test_address_opens_the_page_and_back_returns(page):
    open_home_with_connection(page)
    open_tab(page, "tables")
    address = page.url
    open_tab(page, "sessions")
    page.go_back()
    expect(page.locator("#page-tables")).to_be_visible()
    page.goto("about:blank")
    page.goto(address)
    expect(page.locator("#page-tables")).to_be_visible()
    expect(page.locator("#connectionSelectLabel")).to_have_text(CONNECTION_NAME)


def test_back_closes_the_dialog_of_the_previous_page(page):
    open_home_with_connection(page)
    open_tab(page, "tables")
    page.locator("#connectionEditBtn").click()
    expect(page.locator("#connectionModal")).to_be_visible()
    page.wait_for_function("document.querySelector('#connectionModal').getAttribute('aria-modal') === 'true' && !bootstrap.Modal.getInstance('#connectionModal')._isTransitioning")
    page.go_back()
    expect(page.locator("#connectionModal")).to_be_hidden()


def test_deleting_from_the_dialog_uses_the_connection_of_the_form(page):
    """Даже если активное подключение сменилось, удаляется и называется то, что открыто в окне."""
    open_home_with_connection(page)
    page.locator("#connectionEditBtn").click()
    expect(page.locator("#connectionModal")).to_be_visible()
    page.locator("#connId").evaluate("input => { input.value = '999999'; }")
    prompts = []
    page.on("dialog", lambda dialog: (prompts.append(dialog.message), dialog.dismiss()))
    page.locator("#connectionDeleteBtn").click()
    expect(page.locator("#toastMessage")).to_contain_text("Подключение не выбрано")
    assert prompts == []


def test_analyst_page_works_without_js_errors(page, chromium_browser, base_url):
    page.goto("/admin/login/?next=/admin/db_statistics/dbuser/add/")
    page.locator("#id_username").fill(ADMIN_LOGIN)
    page.locator("#id_password").fill(ADMIN_PASSWORD)
    page.locator("input[type='submit']").click()
    page.locator("#id_login").fill("e2e_analyst")
    page.locator("#id_email").fill("e2e_analyst@example.com")
    page.locator("#id_role").select_option("Аналитик")
    page.locator("#id_password1").fill("Quiet-Harbor-4821")
    page.locator("#id_password2").fill("Quiet-Harbor-4821")
    page.locator("input[name='_save']").click()
    # При повторном запуске пользователь уже есть: форма ответит ошибкой, и это тоже подходит (вход ниже проверит пароль).
    expect(page.locator(".messagelist .success, .errorlist").first).to_be_visible(timeout=SLOW_TIMEOUT_MS)

    context = chromium_browser.new_context(base_url=base_url, locale="ru-RU")
    try:
        analyst = context.new_page()
        js_errors = []
        analyst.on("pageerror", lambda error: js_errors.append(str(error)))
        analyst.goto("/login/")
        analyst.locator("#identifierInput").fill("e2e_analyst")
        analyst.locator("#passwordInput").fill("Quiet-Harbor-4821")
        analyst.locator("form button[type='submit']").click()
        expect(analyst.locator("#sessionCountdown strong")).to_have_text(re.compile(r"\d\d:\d\d:\d\d"), timeout=SLOW_TIMEOUT_MS)
        open_tab(analyst, "settings")
        assert js_errors == []
    finally:
        context.close()


def test_partitioned_table_is_one_row_that_opens_its_partitions(page, postgres):
    with postgres.cursor() as cursor:
        cursor.execute("CREATE TABLE e2e_probe.events (id int, day int) PARTITION BY RANGE (day)")
        for day in range(3):
            cursor.execute(f"CREATE TABLE e2e_probe.events_{day} PARTITION OF e2e_probe.events FOR VALUES FROM ({day}) TO ({day + 1})")
    open_home_with_connection(page)
    open_tab(page, "tables")
    page.locator("#tableSearchInput").fill("e2e_probe")
    rows = page.locator("#tableSizesTableBody tr")
    expect(rows).to_have_count(1, timeout=SLOW_TIMEOUT_MS)

    rows.get_by_role("button", name="Партиций: 3").click()
    expect(page.locator("#tablePartitionsName")).to_have_text("e2e_probe.events")
    expect(rows).to_have_count(3, timeout=SLOW_TIMEOUT_MS)

    page.locator("#tablePartitionsCloseBtn").click()
    expect(rows).to_have_count(1, timeout=SLOW_TIMEOUT_MS)
    expect(page.locator("#tableSearchInput")).to_have_value("e2e_probe")


def test_english_interface_does_not_translate_object_names(page, postgres):
    # Все эти слова есть в словаре интерфейса, поэтому раньше таблица «Пользователи» становилась Users.
    with postgres.cursor() as cursor:
        cursor.execute('CREATE TABLE e2e_probe."Пользователи" (id int)')
    open_home_with_connection(page)
    page.locator("#interfaceLanguage").evaluate("select => { select.value = 'en'; document.getElementById('interfaceLanguageSaveBtn').click(); }")
    expect(page.locator('#sidebar .nav-item[data-page="tables"]')).to_contain_text("Tables", timeout=SLOW_TIMEOUT_MS)
    open_tab(page, "tables")
    page.locator("#tableSearchInput").fill("e2e_probe")

    expect(page.locator("#tableSizesCount")).to_have_text("1 of 1 tables", timeout=SLOW_TIMEOUT_MS)
    expect(page.locator("#tableSizesTableBody")).to_contain_text("Пользователи")
    expect(page.locator("#tableDistributionChart")).not_to_contain_text("Users")


def test_cancelled_query_keeps_its_session(page, postgres):
    query = "SELECT pg_sleep(60) /* e2e_cancel_probe */"

    def run_until_cancelled():
        with postgres.cursor() as cursor, pytest.raises(psycopg2.errors.QueryCanceled):
            cursor.execute(query)

    pid = postgres.info.backend_pid
    worker = threading.Thread(target=run_until_cancelled, daemon=True)
    worker.start()
    open_home_with_connection(page)
    open_tab(page, "queries")
    row = page.locator("#activeQueriesTableBody tr", has_text="e2e_cancel_probe")
    expect(row).to_have_count(1, timeout=SLOW_TIMEOUT_MS)

    row.get_by_role("button", name=f"Отменить запрос PID {pid}").click()
    page.locator("#backendTerminationConfirmBtn").click()

    expect(row).to_have_count(0, timeout=SLOW_TIMEOUT_MS)
    worker.join(5)
    with postgres.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)


def test_sidebar_works_from_the_keyboard(page):
    open_home_with_connection(page)
    for key, tab_id in (("Enter", "views"), ("Space", "functions")):
        item = page.locator(f'#sidebar .nav-item[data-page="{tab_id}"]')
        item.focus()
        page.keyboard.press(key)
        expect(page.locator(f"#page-{tab_id}")).to_have_class(re.compile(r"\bactive\b"))
        expect(item).to_have_attribute("aria-current", "page")
    expect(page.locator("#sidebar [aria-current]")).to_have_count(1)


def test_long_table_name_stays_inside_its_column(page, postgres):
    with postgres.cursor() as cursor:
        cursor.execute("CREATE TABLE e2e_probe.very_long_table_name_for_monthly_customer_transactions_archive (id int)")
    page.set_viewport_size({"width": 1366, "height": 768})
    open_home_with_connection(page)
    open_tab(page, "tables")
    page.locator("#tableSearchInput").fill("e2e_probe")
    cell = page.locator("#tableSizesTableBody td", has_text="very_long_table_name")
    expect(cell).to_have_count(1, timeout=SLOW_TIMEOUT_MS)
    assert cell.evaluate("cell => cell.scrollWidth <= cell.clientWidth")


def test_lost_connection_to_the_application_is_explained(page):
    open_home_with_connection(page)
    page.context.set_offline(True)
    open_tab(page, "views")
    expect(page.locator("#viewsTableBody")).to_contain_text("Нет связи с сервером DB STAT", timeout=SLOW_TIMEOUT_MS)


def test_english_error_is_fully_translated(page):
    login(page)
    page.locator("#interfaceLanguage").evaluate("select => { select.value = 'en'; document.getElementById('interfaceLanguageSaveBtn').click(); }")
    expect(page.locator('#sidebar .nav-item[data-page="settings"]')).to_contain_text("Settings", timeout=SLOW_TIMEOUT_MS)
    for action in ("Не удалось получить активные запросы", "Не удалось получить размеры таблиц", "Не удалось выполнить VACUUM для a.b", "Не удалось получить обзор БД", "Не удалось получить статистику обслуживания", "Не удалось получить список таблиц"):
        for reason in (
            "Ключ шифрования изменился: введите пароль подключения заново",
            "Сервер БД не отвечает: проверьте его доступность и повторите через несколько секунд",
            "Подробности см. в журнале сервера приложения",
            "Превышен лимит соединений с целевой БД: попробуйте позже",
        ):
            translated = page.evaluate("text => window.DBStatI18n.translate(text)", f"{action}. {reason}")
            assert not re.search("[А-Яа-яЁё]", translated), translated
