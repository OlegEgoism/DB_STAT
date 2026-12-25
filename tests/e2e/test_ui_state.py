"""Браузерные тесты состояния страницы: гонки запросов, окна, фокус, избранное и сессия.

Ответы сервера задерживаются или подменяются через page.route, поэтому гонки воспроизводятся одинаково при каждом запуске.
"""

import json
import re

from playwright.sync_api import expect
from test_ui_smoke import CONNECTION_NAME, PG_DATABASE, PG_HOST, PG_PASSWORD, PG_PORT, PG_USER, SLOW_TIMEOUT_MS, login, open_home_with_connection, open_tab, postgres, select_connection, wait_for_connection_list  # noqa: F401

SECOND_CONNECTION = "E2E Second"


def open_home_with_two_connections(page):
    open_home_with_connection(page)
    payload = {"name": SECOND_CONNECTION, "host": PG_HOST, "port": PG_PORT, "database": PG_DATABASE, "user": PG_USER, "password": PG_PASSWORD, "db_type": "PostgreSQL"}
    page.evaluate(
        """async payload => {
            const token = document.cookie.split('; ').find(item => item.startsWith('csrftoken=')).split('=')[1];
            await fetch('/connections/', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': token}, body: JSON.stringify(payload)});
        }""",
        payload,
    )
    page.reload()
    wait_for_connection_list(page)
    select_connection(page)


def choose_connection(page, name):
    page.locator("#connectionSelectToggle").click()
    page.locator("#connectionSelectMenu").get_by_role("option", name=name, exact=True).click()
    expect(page.locator("#connectionSelectLabel")).to_have_text(name)


def answer(route, body, status=200):
    route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def test_last_page_is_opened_when_the_list_became_shorter(page):
    open_home_with_connection(page)
    requested = []

    def tables(route):
        number = json.loads(route.request.post_data)["page"]
        requested.append(number)
        rows = [{"schema_name": "s", "table_name": f"t{number}", "row_count": 1}] if number <= 2 else []
        answer(route, {"ok": True, "tables": rows, "page": 7 if len(requested) == 1 else number, "page_size": 10, "total_count": 15})

    page.route("**/tables/sizes/", tables)
    open_tab(page, "tables")
    expect(page.locator("#tableSizesTableBody")).to_contain_text("t2")
    expect(page.locator("#tablePaginationInfo")).to_have_text("Страница 2 из 2")
    assert requested[-1] == 2


def test_late_answer_of_an_action_does_not_show_rows_of_another_server(page):
    open_home_with_two_connections(page)
    transaction = {"pid": 4242, "username": "u", "application_name": "a", "client_addr": "c", "state": "idle in transaction", "transaction_duration": "0:00:05", "idle_duration": "0:00:05", "query": "SELECT 1", "token": "t"}
    first_id = page.locator("#connectionSelect").input_value()
    requested = []

    def transactions(route):
        connection_id = str(json.loads(route.request.post_data)["id"])
        requested.append(connection_id)
        answer(route, {"ok": True, "transactions": [transaction] if connection_id == first_id else []})

    waiting = []
    page.route("**/transactions/idle/", transactions)
    page.route("**/transactions/terminate/", lambda route: waiting.append(route))
    open_tab(page, "transactions")
    page.locator("#idleTransactionsTableBody button[data-transaction-pid]").click()
    page.locator("#backendTerminationConfirmBtn").click()
    expect(page.locator("#backendTerminationModal")).to_be_hidden()
    choose_connection(page, SECOND_CONNECTION)
    expect(page.locator("#idleTransactionsTableBody")).to_contain_text("Транзакции не найдены")
    before = len(requested)
    answer(waiting[0], {"ok": True, "message": "Транзакция с PID 4242 завершена"})
    expect(page.locator("#toastMessage")).to_contain_text("4242")
    page.wait_for_timeout(500)
    assert first_id not in requested[before:]
    expect(page.locator("#idleTransactionsTableBody")).to_contain_text("Транзакции не найдены")


def test_cancelled_form_does_not_save_the_connection(page):
    open_home_with_connection(page)
    saved, waiting = [], []
    page.route("**/connections/test/", lambda route: waiting.append(route))
    page.on("request", lambda request: saved.append(request.url) if request.method == "POST" and request.url.endswith("/connections/") else None)
    page.locator("#openConnectionModalBtn").click()
    page.locator("#connName").fill("E2E Cancelled")
    page.locator("#connPassword").fill("x")
    page.locator("#connPassword").press("Enter")
    expect(page.locator("#saveConnectionBtn")).to_be_disabled()
    page.locator("#connectionModal .btn-outline-secondary[data-bs-dismiss]").click()
    expect(page.locator("#connectionModal")).to_be_hidden()
    answer(waiting[0], {"ok": True, "message": "ok"})
    page.wait_for_timeout(500)
    assert saved == []
    expect(page.locator("#connectionSelectLabel")).to_have_text(CONNECTION_NAME)


def test_escape_closes_the_type_list_but_not_the_form(page):
    open_home_with_connection(page)
    page.locator("#openConnectionModalBtn").click()
    expect(page.locator("#connectionModal")).to_have_class(re.compile("show"))
    page.locator("#connName").fill("Моё имя")
    page.locator("#connDbTypeToggle").click()
    page.keyboard.press("Escape")
    expect(page.locator("#connDbTypeToggle")).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#connName")).to_be_visible()
    expect(page.locator("#connName")).to_have_value("Моё имя")


def test_focus_returns_to_the_button_that_opened_the_dialog(page):
    open_home_with_connection(page)
    page.locator("#openConnectionModalBtn").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#connectionModal")).to_have_attribute("aria-modal", "true")
    page.wait_for_function("!bootstrap.Modal.getInstance('#connectionModal')._isTransitioning")
    page.keyboard.press("Escape")
    expect(page.locator("#connectionModal")).to_be_hidden()
    expect(page.locator("#openConnectionModalBtn")).to_be_focused()


def test_star_keeps_the_object_when_another_tab_already_added_it(page, postgres):  # noqa: F811
    with postgres.cursor() as cursor:
        cursor.execute("CREATE TABLE e2e_probe.items (id int)")
    open_home_with_connection(page)
    open_tab(page, "databases")
    page.locator("#schemaSearchInput").fill("e2e_probe")
    star = page.locator('#schemaSizesTableBody [data-favorite-key="e2e_probe"]')
    expect(star).to_be_visible(timeout=SLOW_TIMEOUT_MS)
    request = "async isFavorite => { const token = getCookie('csrftoken'); await fetch('/favorites/', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': token}, body: JSON.stringify({id: activeConnectionId, object_type: 'schema', object_key: 'e2e_probe', is_favorite: isFavorite})}); }"
    page.evaluate(request, True)
    try:
        star.click()
        expect(star).to_have_class(re.compile(r"\bactive\b"))
        saved = page.evaluate("async () => (await (await fetch(`/favorites/?id=${activeConnectionId}`)).json()).favorites.map(item => item.object_key)")
        assert "e2e_probe" in saved
    finally:
        page.evaluate(request, False)


def test_session_end_is_decided_by_the_server_not_by_the_computer_clock(page):
    page.add_init_script("const now = Date.now; Date.now = () => now() + 9 * 3600 * 1000;")
    login(page)
    page.wait_for_timeout(1500)
    expect(page.locator("#logoutForm")).to_be_attached()
    expect(page.locator("#sessionCountdownValue")).not_to_have_text("00:00:00")


def test_unreadable_answer_is_an_error_not_an_empty_list(page):
    open_home_with_connection(page)
    page.route("**/tables/sizes/", lambda route: route.fulfill(status=200, content_type="text/html", body="<html>proxy</html>"))
    open_tab(page, "tables")
    expect(page.locator("#tableSizesTableBody")).to_contain_text("непонятный ответ")


def test_long_connection_list_can_be_scrolled(page):
    items = [{"id": index, "name": f"server-{index:02}", "host": "h", "port": 1, "database": "d", "user": "u", "db_type": "PostgreSQL"} for index in range(1, 41)]
    login(page)
    page.route("**/connections/", lambda route: answer(route, {"connections": items, "session_remaining_seconds": 1000}))
    page.reload()
    page.locator("#connectionSelectToggle").click()
    last = page.locator("#connectionSelectMenu").get_by_role("option", name="server-40", exact=True)
    last.scroll_into_view_if_needed()
    expect(last).to_be_in_viewport()


def test_counters_and_durations_follow_the_language(page):
    open_home_with_connection(page)
    session = {"pid": 1, "username": "u", "database": "d", "application_name": "a", "client_addr": "c", "client_port": 1, "state": "active", "wait_event": "—", "backend_type": "b", "session_duration": "3 д 2:03:04", "session_duration_seconds": 1, "sql": "SELECT 1", "token": "t"}
    page.route("**/sessions/active/", lambda route: answer(route, {"ok": True, "sessions": [session], "summary": {}, "hidden_sessions": 0}))
    open_tab(page, "sessions")
    expect(page.locator("#activeSessionsCount")).to_have_text("1 сессия")
    page.evaluate("document.cookie = 'django_language=en; path=/'")
    page.reload()
    wait_for_connection_list(page)
    expect(page.locator("#activeSessionsCount")).to_have_text("Sessions: 1", timeout=SLOW_TIMEOUT_MS)
    expect(page.locator("#activeSessionsTableBody")).to_contain_text("3d 2:03:04")


def test_mobile_menu_is_closed_from_the_keyboard(page):
    login(page)
    page.set_viewport_size({"width": 400, "height": 800})
    expect(page.locator("#sidebar")).to_be_hidden()
    page.locator("#menuToggle").click()
    expect(page.locator("#sidebar .nav-item").first).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#sidebar")).to_be_hidden()
    expect(page.locator("#menuToggle")).to_be_focused()
