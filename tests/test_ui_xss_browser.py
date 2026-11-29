"""Browser-level XSS checks: a hostile database (table and column names carrying HTML/JS), a hostile saved-connection name, and hostile
result column aliases (which become chart titles, KPI labels and statistics headings) must be rendered as text, never executed.
Runs the real app in a local server and drives Chromium with Playwright; the LLM is scripted at the llm_engine boundary."""
import os
import sqlite3
import threading
import uuid

import pytest

playwright = pytest.importorskip("playwright.sync_api")

import app as app_module  # noqa: E402
from core import llm_engine  # noqa: E402
from core.rag import embeddings, indexer  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402

T_NAME = "<img src=x onerror='window.__xss=1'>"
C_NAME = "<svg onload='window.__xss=2'>"
ALIAS = "<img src=y onerror='window.__xss=3'>"
CONN_NAME = "<img src=z onerror='window.__xss=4'>"


def _hostile_db(path):
    con = sqlite3.connect(path)
    con.execute(f'CREATE TABLE "{T_NAME}" (id INTEGER PRIMARY KEY, "{C_NAME}" TEXT, amount REAL)')
    con.executemany(f'INSERT INTO "{T_NAME}" VALUES (?, ?, ?)', [(i, f"<b>v{i % 3}</b><script>window.__xss=5</script>", i * 1.5) for i in range(1, 30)])
    con.commit()
    con.close()


@pytest.fixture()
def live(tmp_path, monkeypatch):
    from werkzeug.serving import make_server
    m = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    indexer.set_manager(m)
    sql = f'SELECT "{C_NAME}" AS "{ALIAS}", SUM(amount) AS "{ALIAS}2" FROM "{T_NAME}" GROUP BY 1'

    def fake(prompt):
        if "Analyse this question" in prompt:
            return '{"intent": "aggregate", "concepts": [], "search_terms": []}'
        if "plain sentences" in prompt or "analyst" in prompt.lower():
            return "<script>window.__xss=6</script> Summary."
        return sql
    monkeypatch.setattr(llm_engine, "_generate", fake)
    srv = make_server("127.0.0.1", 0, app_module.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", m
    srv.shutdown()
    indexer.set_manager(None)


def test_hostile_names_and_values_are_never_executed(live, tmp_path):
    base, _mgr = live
    db = tmp_path / "hostile.db"
    _hostile_db(db)
    name = f"xss_{uuid.uuid4().hex[:8]}"
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_context().new_page()
        dialogs = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        from tests.test_tenancy_security import _bank, _mk_user

        _mk_user(_bank(), ["data_analyst", "data_engineer"], name=name)
        r = page.request.post(base + "/api/auth/login", data={"identifier": name, "password": "password123"})
        assert r.ok and r.json()["ok"]
        page.goto(base + "/#connections")
        page.set_input_files("#sqlite_file", str(db))
        page.check("#save-connection-toggle")
        page.fill("#save-connection-name", CONN_NAME)
        page.click("#connect-btn")
        page.locator("#connect-status.ok").wait_for()
        page.click("button[data-tab='schema']")
        page.wait_for_selector(".schema-table", timeout=60_000)
        page.wait_for_function("() => !document.querySelector('#index-state-text') || !/learning|indexing/i.test(document.querySelector('#index-state-text').textContent)",
                               timeout=120_000)
        page.click("button[data-tab='chat']")
        page.fill("#chat-input", "total amount per category")
        page.press("#chat-input", "Enter")
        page.wait_for_selector(".msg.assistant .meta", timeout=60_000)
        page.click("button[data-tab='dashboard']")
        page.click("#generate-dashboard-btn")
        page.wait_for_timeout(1500)
        page.click("button[data-tab='insights']")
        page.click("#generate-insights-btn")
        page.wait_for_timeout(1500)
        # data dictionary renders hostile table / column names, meanings and evidence; a hostile correction reaches Approvals
        page.click("button[data-tab='dictionary']")
        page.select_option("#dict-filter", "all")
        page.wait_for_selector(".dict-card")
        for card in page.locator(".dict-card").all():
            card.locator(".dict-head").click()
            if card.locator(".cols-wrap summary").count():
                card.locator(".cols-wrap summary").click()
        card = page.locator(".dict-card").first
        card.locator(".editor-row input").first.fill("<img src=q onerror='window.__xss=7'> balance account")
        card.get_by_role("button", name="Save correction").first.click()
        page.wait_for_timeout(1500)
        page.click("button[data-tab='approvals']")
        page.wait_for_timeout(1500)
        page.click("button[data-tab='account']")
        page.wait_for_timeout(500)
        assert T_NAME in page.locator("#tab-dictionary").inner_text()
        page.reload()
        page.wait_for_timeout(1500)
        assert page.evaluate("() => window.__xss") is None, "injected script executed"
        assert not dialogs
        page.goto(base + "/#connections")
        page.wait_for_selector(".saved-item", timeout=30_000)
        assert CONN_NAME in page.inner_text("#saved-connections-list")
        assert page.evaluate("() => window.__xss") is None
        assert page.locator("#saved-connections-list img").count() == 0
        browser.close()
