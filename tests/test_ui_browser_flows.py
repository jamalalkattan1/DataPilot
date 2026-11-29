"""Browser tests (Chromium via Playwright) of the main workflows against the real app in a local server. The LLM is scripted at the
llm_engine boundary (prompts are built by production code); everything else is real: HTTP, sessions, RBAC, approvals, indexing.

Covered: login, connect, schema explorer, chat answer with chart / SQL / summary, the full feedback -> proposed correction ->
confirmation -> reuse-on-paraphrase lifecycle, data-dictionary correction flowing into the index, high-impact approval by an
independent steward, admin screens and their authorization, MFA self-service, responsive layout, and error states."""
import os
import re
import sqlite3
import threading
import uuid

import pytest

playwright = pytest.importorskip("playwright.sync_api")

import app as app_module  # noqa: E402
from core import approvals, feedback, llm_engine, mfa  # noqa: E402
from core.rag import embeddings, indexer  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402
from tests.test_tenancy_security import _bank, _mk_user  # noqa: E402

WRONG = "SELECT Name FROM Employees"
RIGHT = ("SELECT d.Department_Name, AVG(e.Salary) AS avg_salary FROM Employees e JOIN Departments d ON d.Department_ID = e.Department_ID "
         "GROUP BY d.Department_Name ORDER BY avg_salary DESC")


@pytest.fixture()
def live(tmp_path, monkeypatch):
    from werkzeug.serving import make_server
    fs = feedback.FeedbackStore(str(tmp_path / "fb.db"))
    svc = approvals.ApprovalService(str(tmp_path / "appr.db"))
    monkeypatch.setattr(feedback, "get_store", lambda: fs)
    monkeypatch.setattr(approvals, "get_service", lambda: svc)
    m = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    indexer.set_manager(m)

    def fake(prompt):
        if "Analyse this question" in prompt:
            return '{"intent": "aggregate", "concepts": [], "search_terms": []}'
        if "plain sentences" in prompt:
            return "Here is the answer."
        if "failed for the" in prompt:
            return "SELECT 1"
        return RIGHT if "Learned knowledge (user-confirmed)" in prompt else WRONG
    monkeypatch.setattr(llm_engine, "_generate", fake)
    srv = make_server("127.0.0.1", 0, app_module.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    indexer.set_manager(None)


@pytest.fixture()
def browser():
    with playwright.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _page(browser, base, username, viewport=None):
    ctx = browser.new_context(viewport=viewport or {"width": 1366, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base + "/login")
    page.fill("#identifier", username)
    page.fill("#password", "password123")
    page.click("#login-form button[type=submit]")
    page.wait_for_url(re.compile(r".*/$"), timeout=20_000)
    # a Normal User with no database shared lands on the waiting screen (2026-11-22); everyone else on Chat
    page.wait_for_selector("#chat-input, #tab-waiting.active")
    # The tabs, admin entry and MFA controls are shown after /api/me and other start-up calls return. Checking visibility before
    # that raced the requests: under CPU load positive checks failed, and a "must NOT be visible" check could pass vacuously.
    page.wait_for_load_state("networkidle", timeout=30_000)
    page.errors = errors
    return page


# The connect form requires a SQLite file (2026-11-21: no file-less demo connection from the UI); the sample database is uploaded.
SAMPLE_DB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample_databases", "demo_company.db")


def _connect(page, path=None):
    page.click("button[data-tab='connections']")
    assert page.locator("#connect-btn").is_disabled()          # nothing can be connected before a file is chosen
    page.set_input_files("#sqlite_file", path or SAMPLE_DB)
    page.click("#connect-btn")
    page.locator("#connect-status.ok").wait_for(timeout=60_000)
    page.click("button[data-tab='schema']")
    page.wait_for_selector(".schema-table", timeout=60_000)
    page.wait_for_function("() => { const t = document.querySelector('#index-state-text'); return !t || !/learning|index|queued|%/i.test(t.textContent) "
                           "|| /ready/i.test(t.textContent); }", timeout=120_000)
    page.click("button[data-tab='chat']")


def _ask(page, q):
    n = page.locator(".msg.assistant .meta").count()
    page.fill("#chat-input", q)
    page.press("#chat-input", "Enter")
    page.wait_for_function(f"() => document.querySelectorAll('.msg.assistant .meta, .msg.error').length > {n}", timeout=60_000)


def _cryptic_db(path):
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE QX7 (id INTEGER PRIMARY KEY, zz_txt TEXT, zz_dt TEXT, cst INTEGER); CREATE TABLE CUST (cst INTEGER PRIMARY KEY, nm TEXT);")
    con.executemany("INSERT INTO CUST VALUES (?, ?)", [(i, f"c{i}") for i in range(1, 20)])
    con.executemany("INSERT INTO QX7 VALUES (?, ?, ?, ?)", [(i, "late" if i % 2 else "damaged", f"2026-0{1 + i % 9}-01", 1 + i % 19) for i in range(1, 60)])
    con.commit()
    con.close()


def test_chat_answer_feedback_confirmation_and_reuse(live, browser):
    t = _bank()
    name, _ = _mk_user(t, ["data_analyst", "data_engineer"])
    page = _page(browser, live, name)
    _connect(page)
    assert page.locator(".schema-table").count() >= 2
    _ask(page, "What is the average salary per department?")
    assert page.locator(".sql-disclosure").count() >= 1
    # wrong answer -> Incorrect -> say what was wrong -> corrected SQL -> proposed correction -> explicit confirmation
    fb = page.locator(".msg.feedback").last
    fb.get_by_role("button", name="Incorrect").click()
    fb.locator("select.fb-kind").select_option("wrong_aggregation")
    fb.locator("textarea").nth(0).fill("it should average salary by department")
    fb.locator("textarea").nth(1).fill(RIGHT)
    fb.get_by_role("button", name="Send feedback").click()
    dialog = fb.get_by_role("dialog", name="Verify corrected SQL")
    dialog.wait_for()
    assert RIGHT in dialog.locator("pre").text_content()
    assert feedback.get_store().list_memory(_uid(name), _key(name)) == []  # nothing learned before confirmation
    dialog.get_by_role("button", name="Confirm as verified").click()
    dialog.wait_for(state="hidden")
    fb.get_by_role("status").get_by_text("Saved as verified knowledge", exact=False).wait_for(timeout=20_000)
    # a differently worded question reuses the confirmed knowledge, and the UI says so
    _ask(page, "mean wage per department")
    page.locator(".msg.info").last.wait_for(timeout=20_000)
    assert "confirmed" in page.locator(".msg.info").last.inner_text().lower()
    assert "AVG" in page.locator(".sql-disclosure .sql-box").last.text_content().upper()
    page.click("button[data-tab='results']")
    assert page.locator("#results-table tbody tr").count() >= 1
    assert page.locator(".history-item").count() >= 1
    assert not page.errors, page.errors


def _uid(name):
    from models import AppUser, get_session
    db = get_session()
    try:
        return db.query(AppUser).filter_by(username=name).first().id
    finally:
        db.close()


def _key(name):
    return indexer.make_connection_key(_uid(name), "sqlite", sqlite_name="demo_company.db")


def test_data_dictionary_correction_and_independent_approval(live, browser, tmp_path):
    t = _bank()
    maker, _ = _mk_user(t, ["data_analyst", "data_engineer"])
    steward, _ = _mk_user(t, ["data_steward"])
    db = tmp_path / "cryptic.db"
    _cryptic_db(db)
    page = _page(browser, live, maker)
    _connect(page, str(db))
    page.click("button[data-tab='dictionary']")
    page.wait_for_selector(".dict-card")
    card = page.locator(".dict-card", has_text="QX7")
    assert card.count() == 1 and "Confirmed" not in card.locator(".badge").first.inner_text()
    card.locator(".dict-head").click()
    card.locator(".editor-row input").first.fill("customer complaints")
    card.get_by_role("button", name="Save correction").first.click()
    page.wait_for_function("() => [...document.querySelectorAll('.dict-card')].some(c => c.innerText.includes('QX7') && c.innerText.includes('customer complaints') "
                           "&& c.querySelector('.badge.st-confirmed'))", timeout=60_000)
    # a financially relevant column meaning needs an independent approver
    page.select_option("#dict-filter", "all")
    card = page.locator(".dict-card", has_text="QX7")
    card.locator(".dict-head").click()
    card.locator(".cols-wrap summary").click()
    row = card.locator(".dict-cols tbody tr", has_text="zz_txt").first
    row.get_by_role("button", name="Review").click()
    ed = card.locator(".dict-cols .meaning-editor").first
    ed.locator("input").fill("complaint reason posted to the ledger account")
    ed.get_by_role("button", name="Save correction").click()
    ed.locator(".meta", has_text="independent approval").wait_for(timeout=20_000)
    # the maker sees it waiting and cannot approve it
    page.click("button[data-tab='approvals']")
    page.wait_for_selector(".appr-card")
    assert "another authorised person must decide" in page.locator(".appr-card").first.inner_text()
    # the steward approves it from the Approvals screen
    sp = _page(browser, live, steward)
    assert sp.locator("#approvals-count").inner_text().strip() == "1"
    sp.click("button[data-tab='approvals']")
    sp.locator(".appr-card").first.get_by_role("button", name="Approve").click()
    sp.locator(".manage-empty", has_text="Nothing here").wait_for(timeout=20_000)
    sp.select_option("#appr-filter", "approved,rejected,revoked,superseded,expired")
    sp.locator(".appr-card", has_text="column:QX7.zz_txt").wait_for(timeout=20_000)
    approved = [a for a in approvals.get_service().list(__import__("core.rbac", fromlist=["x"]).load_principal(_uid(steward)), ["approved"])]
    assert any(a["subject"] == "column:QX7.zz_txt" for a in approved)
    assert not page.errors and not sp.errors, (page.errors, sp.errors)


def test_admin_screens_and_authorization(live, browser):
    t, other = _bank(), _bank()
    admin, _ = _mk_user(t, ["bank_admin", "security_admin"])
    analyst, _ = _mk_user(t, ["data_analyst"])
    foreign, _ = _mk_user(other, ["data_analyst"])
    an = _page(browser, live, analyst)  # signed in before the bank turns on mandatory MFA below
    ap = _page(browser, live, admin)
    assert ap.locator("#admin-tab-btn").is_visible()
    ap.click("#admin-tab-btn")
    ap.wait_for_selector("#admin-users table")
    users_text = ap.locator("#admin-users").inner_text()
    assert analyst in users_text and foreign not in users_text  # tenant isolation
    new = f"nu_{uuid.uuid4().hex[:6]}"
    ap.fill("#nu-name", new)
    ap.fill("#nu-email", f"{new}@example.com")
    ap.fill("#nu-pass", "Password-12345")
    # 2026-11-21: people get an access level, not individual roles; only levels the admin may grant are offered
    opts = ap.locator("#nu-role option").all_inner_texts()
    assert opts and set(opts) <= {"Normal User", "SQL Expert", "Admin"} and "Normal User" not in opts
    ap.select_option("#nu-role", index=0)
    ap.click("#admin-user-form button[type=submit]")
    ap.locator("#admin-users-status", has_text="User created").wait_for(timeout=20_000)
    ap.wait_for_function(f"() => document.querySelector('#admin-users').innerText.includes('{new}')")
    ap.check("#st-mfa")
    ap.click("#admin-settings-form button[type=submit]")
    ap.locator("#admin-settings-status", has_text="Settings saved").wait_for()
    ap.click("#audit-verify")
    ap.locator("#audit-verify-result", has_text="Intact").wait_for(timeout=20_000)
    assert ap.locator("#admin-status .badge").count() >= 3
    # the analyst gets no admin screen, and the backend refuses the APIs even if called directly
    assert not an.locator("#admin-tab-btn").is_visible()
    codes = an.evaluate("""async () => Promise.all(['/api/admin/users', '/api/admin/connections', '/api/admin/settings', '/api/audit']
                          .map(u => fetch(u).then(r => r.status)))""")
    assert codes == [403, 403, 403, 403]
    # with MFA now required by the bank, a fresh sign-in must enrol a second factor before reaching the app
    fresh = browser.new_context().new_page()
    fresh.goto(live + "/login")
    fresh.fill("#identifier", new)
    fresh.fill("#password", "Password-12345")
    fresh.click("#login-form button[type=submit]")
    fresh.wait_for_selector("#mfa-form", state="visible", timeout=20_000)
    assert fresh.evaluate("() => fetch('/api/me').then(r => r.status)") == 401
    assert not ap.errors and not an.errors, (ap.errors, an.errors)


def test_mfa_self_service(live, browser):
    t = _bank()
    name, uid = _mk_user(t, ["business_user"])
    page = _page(browser, live, name)
    page.click("button[data-tab='account']")
    page.click("#mfa-start")
    page.wait_for_selector("#mfa-qr img")
    secret = page.locator("#mfa-secret").inner_text().strip()
    page.fill("#mfa-code", mfa.code(secret))
    page.click("#mfa-confirm-form button[type=submit]")
    page.wait_for_selector("#mfa-codes:not(.hidden)")
    assert len(page.locator("#mfa-codes-list").inner_text().split()) == 10
    from models import AppUser, get_session
    db = get_session()
    try:
        assert db.query(AppUser).filter_by(id=uid).first().mfa_enabled
    finally:
        db.close()


def test_responsive_layout_and_error_states(live, browser):
    t = _bank()
    name, _ = _mk_user(t, ["data_analyst", "data_engineer"])
    page = _page(browser, live, name, viewport={"width": 390, "height": 844})
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
    assert not page.locator("#sidebar").is_visible()
    page.click("#sidebar-toggle")
    assert page.locator("#sidebar").is_visible()
    page.keyboard.press("Escape")
    assert not page.locator("#sidebar").is_visible()
    # asking before connecting is an error state, not a crash
    page.fill("#chat-input", "anything")
    page.press("#chat-input", "Enter")
    page.locator("#chat-input-status", has_text="Choose a database").wait_for()
    for tab in ("dictionary", "approvals", "account", "results", "dashboard", "insights"):
        page.click("#sidebar-toggle")
        page.click(f"button[data-tab='{tab}']")
        assert page.locator(f"#tab-{tab}").is_visible()
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1"), tab
    assert "Connect a database" in page.locator("#dict-empty").inner_text()
    assert not page.errors, page.errors


def test_navigation_and_core_workflows(live, browser):
    t = _bank()
    analyst, _ = _mk_user(t, ["data_analyst", "data_engineer"])
    admin, _ = _mk_user(t, ["bank_admin"])
    reader, _ = _mk_user(t, ["business_user"])
    rp = _page(browser, live, reader)
    assert rp.locator("#admin-tab-btn").is_hidden()  # no admin permission, no admin navigation
    page = _page(browser, live, analyst)
    assert page.locator("#admin-tab-btn").count() == 0
    page.goto(live + "/#admin")
    assert page.locator("#tab-chat").is_visible()
    assert not page.locator("#tab-admin").is_visible()
    page.click("button[data-tab='connections']")
    page.check("#save-connection-toggle")
    page.fill("#save-connection-name", "Demo company")
    _connect(page)
    _ask(page, "list the employee names")
    assert page.locator(".chart-bubble").count() == 0  # a plain list gets no chart
    page.click("button[data-tab='results']")
    assert page.locator("#results-table tbody tr").count() >= 2
    page.click("#export-csv")  # personal names are above the export clearance: the policy message is shown, the app stays open
    page.wait_for_function("() => /cannot be exported/.test(document.querySelector('#results-meta').textContent)", timeout=15_000)
    assert page.url == live + "/#results"
    page.click("button[data-tab='dashboard']")
    page.click("#generate-dashboard-btn")
    page.wait_for_selector("#charts-grid .chart-card, #kpi-cards .kpi-card", timeout=20_000)
    for tab in ("insights", "dictionary", "approvals", "account", "chat"):
        page.click(f"button[data-tab='{tab}']")
        assert page.locator(f"#tab-{tab}").is_visible(), tab
    page.wait_for_selector(".history-item", timeout=20_000)
    first_title = page.locator(".history-item .h-title").first.inner_text()
    page.click("#new-chat-btn")
    page.wait_for_timeout(500)
    page.locator(".history-item").first.click()
    page.wait_for_timeout(1500)
    assert page.locator(".msg.user").count() >= 1 and first_title
    page.click("button[data-tab='connections']")
    page.wait_for_selector(".saved-item", timeout=20_000)
    assert "Demo company" in page.inner_text("#saved-connections-list")
    page.locator(".saved-item .del").first.click()
    page.wait_for_timeout(1000)
    assert "Demo company" not in page.inner_text("#saved-connections-list")
    assert not page.errors, page.errors
    adm = _page(browser, live, admin)
    assert adm.locator("#admin-tab-btn").is_visible()
    adm.click("#admin-tab-btn")
    assert adm.locator("#admin-users-card").is_visible()
    assert not adm.errors, adm.errors


def test_next_steps_and_result_identity(live, browser):
    tenant = _bank()
    name, _ = _mk_user(tenant, ["data_analyst", "data_engineer"])
    page = _page(browser, live, name, viewport={"width": 390, "height": 844})

    page.click("#sidebar-toggle")
    page.click("button[data-tab='results']")
    assert page.locator("#results-search").is_disabled()
    page.get_by_role("button", name="Open Chat").click()
    page.get_by_role("button", name="Choose a database").click()
    assert page.locator("#connect-btn").is_disabled()
    page.set_input_files("#sqlite_file", SAMPLE_DB)
    page.click("#connect-btn")
    page.locator("#connect-status.ok").wait_for()
    page.get_by_role("button", name="Ask a question").click()
    assert page.locator("#chat-input").evaluate("(input) => document.activeElement === input")

    _ask(page, "List employee names")
    page.click("#sidebar-toggle")
    page.locator(".history-item .h-title", has_text="List employee names").wait_for()
    page.keyboard.press("Escape")
    page.locator(".result-preview").last.wait_for()
    page.locator(".result-preview button").last.click()
    first_results = page.locator("#results-table tbody").inner_text()
    assert first_results and page.locator("#export-actions").is_visible()

    page.click("#sidebar-toggle")
    page.click("button[data-tab='chat']")
    _ask(page, "List employee names again")
    assert page.locator(".result-preview").count() == 2
    page.locator(".result-preview button").first.click()
    assert page.locator("#results-table tbody").inner_text() == first_results
    assert page.locator("#export-actions").is_hidden()
    page.get_by_role("button", name="View latest query result").click()
    assert page.locator("#export-actions").is_visible()

    page.click("#sidebar-toggle")
    page.locator(".history-item").first.click()
    # 2026-11-21: this is the conversation whose (uploaded, unsaved) database is still connected; opening it again continues it
    # instead of switching to read-only
    page.locator("#workspace-connection", has_text="SQLite connected").wait_for()
    assert page.locator("#chat-log").get_by_text("List employee names", exact=True).is_visible()
    assert page.get_by_text("You can read this conversation here.", exact=False).count() == 0
    assert not page.errors, page.errors


def test_normal_users_connect_from_chat(live, browser):
    tenant = _bank()
    normal, normal_id = _mk_user(tenant, ["business_user"])
    admin, _ = _mk_user(tenant, ["bank_admin", "data_engineer", "data_analyst"])
    page = _page(browser, live, normal)
    # 2026-11-22: without any database shared, a Normal User sees only the waiting screen (and the account page)
    page.get_by_text("Waiting for the SQL Expert to connect the database.", exact=False).wait_for()
    assert page.locator("#open-ticket-btn").is_visible() and not page.locator("#chat-input").is_visible()
    assert set(page.locator(".tab-btn:visible").evaluate_all("buttons => buttons.map(button => button.dataset.tab)")) == {"waiting", "account"}

    owner = _page(browser, live, admin)
    connection = owner.request.post(live + "/api/connect", data={"db_type": "sqlite", "save_as": "Shared demo"})
    assert connection.ok and connection.json()["ok"]
    connections = owner.request.get(live + "/api/connections").json()["connections"]
    conn_id = next(conn["id"] for conn in connections if conn["name"] == "Shared demo")
    grant = owner.request.post(live + f"/api/admin/connections/{conn_id}/grants", data={"user_id": normal_id})
    assert grant.ok and grant.json()["ok"]

    page.reload()
    page.locator("#chat-connection-picker").wait_for()
    assert set(page.locator(".tab-btn").evaluate_all("buttons => buttons.map(button => button.dataset.tab)")) == {
        "chat", "overview", "dashboard", "insights", "results", "account",
    }
    page.select_option("#chat-saved-connection", label="Shared demo")
    page.click("#chat-connect-btn")
    page.locator("#workspace-connection", has_text="SQLite connected").wait_for()
    assert not page.locator("#tab-schema").is_visible()
    assert page.request.get(live + "/api/index/status").status == 403
    assert not page.errors, page.errors
