"""Historical questions / SQL / answers as retrieval knowledge (core/rag/history_knowledge.py): 12-month window, similar wording,
reliability ranking, re-validation against the current schema, tenant and connection isolation, invalidation and deletion, and
the full path (an earlier answer reaches the prompt of a later similar question; it is never executed as it is)."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from config import Config
from core import data_lifecycle, feedback, text_to_sql
from core.rag import history_knowledge as hk
from tests.conftest import FakeLLM, SessionStub, build_index, connect

REV_SQL = ("SELECT c.country, SUM(p.amount) AS revenue FROM payments p JOIN orders o ON o.order_id = p.order_id "
           "JOIN customers c ON c.customer_id = o.customer_id GROUP BY c.country")


@pytest.fixture()
def on(monkeypatch):
    monkeypatch.setattr(Config, "HISTORY_KNOWLEDGE", True)
    return hk.get_store()


@pytest.fixture()
def shop(shop_path):
    return connect(shop_path)


def _ago(days):
    return datetime.now(timezone.utc) - timedelta(days=days)


def test_similar_wording_finds_the_earlier_answer(on, shop):
    _e, schema = shop
    on.record(1, "k", 7, question="What is the total revenue by customer country?", sql=REV_SQL, status="ok")
    on.record(1, "k", 7, question="How many employees are there?", sql="SELECT COUNT(*) FROM employees", status="ok")
    got = on.search(1, "k", "show revenue per country of the customers", schema=schema)
    assert got and got[0]["sql_text"] == REV_SQL and got[0]["revalidated"]
    assert all("employees" not in e["sql_text"] for e in got)


def test_only_successful_valid_first_questions_are_retrieved(on, shop):
    _e, schema = shop
    q = "What is the total revenue by customer country?"
    on.record(1, "k", 7, question=q, sql=REV_SQL, status="error")
    on.record(1, "k", 7, question=q, sql="", status="clarification")
    on.record(1, "k", 7, question=q, sql=REV_SQL, status="ok", follow_up=True)
    assert on.search(1, "k", q, schema=schema) == []
    bad = on.record(1, "k", 7, question=q, sql=REV_SQL.replace("c.country", "c.region"), status="ok")   # column does not exist now
    assert on.search(1, "k", q, schema=schema) == []
    assert bad


def test_twelve_month_window_and_retention(on, shop):
    _e, schema = shop
    q = "What is the total revenue by customer country?"
    on.record(1, "k", 7, question=q, sql=REV_SQL, status="ok", created_at=_ago(330))
    assert len(on.search(1, "k", q, schema=schema)) == 1                    # 11 months ago: inside the window
    on.record(1, "k", 7, question=q + " overall", sql=REV_SQL + " ORDER BY 2", status="ok", created_at=_ago(400))
    assert all(e["created_at"] >= _ago(366).isoformat(timespec="seconds") for e in on.list(1, "k"))   # pruned on write
    assert on.search(1, "k", q, schema=schema, as_of=datetime.now(timezone.utc) + timedelta(days=40)) == []   # aged out


def test_verified_answers_rank_first_and_rejected_ones_never_appear(on, shop):
    _e, schema = shop
    q1, q2 = "Total revenue by customer country", "Total revenue by country of customer"
    sql2 = REV_SQL + " ORDER BY revenue DESC"
    on.record(1, "k", 7, question=q1, sql=REV_SQL, status="ok")
    on.record(1, "k", 8, question=q2, sql=sql2, status="ok")
    verdicts = {(q2.lower(), sql2): "correct"}
    got = on.search(1, "k", "revenue by customer country", schema=schema, verdicts=verdicts)
    assert got[0]["sql_text"] == sql2 and got[0]["verified"]
    got = on.search(1, "k", "revenue by customer country", schema=schema, verdicts={(q1.lower(), REV_SQL): "incorrect"})
    assert [e["sql_text"] for e in got] == [sql2]


def test_feedback_store_ratings_are_the_verdicts(on, shop):
    _e, schema = shop
    q = "What is the total revenue by customer country?"
    on.record(1, "k", 7, question=q, sql=REV_SQL, status="ok")
    feedback.get_store().submit(7, "k", question=q, sql=REV_SQL, rating="incorrect", comment="wrong currency")
    assert on.search(1, "k", q, schema=schema, verdicts=lambda uids: hk.feedback_verdicts(uids, "k")) == []


def test_isolation_between_tenants_and_connections(on, shop):
    _e, schema = shop
    q = "What is the total revenue by customer country?"
    on.record(1, "k", 7, question=q, sql=REV_SQL, status="ok")
    assert on.search(2, "k", q, schema=schema) == []            # another tenant, same connection key
    assert on.search(1, "other", q, schema=schema) == []        # same tenant, another database
    assert on.search("user:7", "k", q, schema=schema) == []
    assert not on.invalidate(2, "k", 1) and not on.delete(2, "k", 1)   # nor can another tenant change it


def test_invalidate_and_delete(on, shop):
    _e, schema = shop
    q = "What is the total revenue by customer country?"
    i = on.record(1, "k", 7, question=q, sql=REV_SQL, status="ok")
    assert on.invalidate(1, "k", i, "currency rules changed") and on.search(1, "k", q, schema=schema) == []
    j = on.record(1, "k", 7, question=q, sql=REV_SQL, status="ok")
    assert on.delete(1, "k", j) and on.search(1, "k", q, schema=schema) == []


def test_schema_change_is_flagged_and_relative_dates_marked(on, shop):
    _e, schema = shop
    sql = "SELECT COUNT(*) FROM orders WHERE order_date >= '2025-10-01'"
    on.record(1, "k", 7, question="How many orders last month?", sql=sql, status="ok",
              fingerprints={"orders": "old-fingerprint"})
    got = on.search(1, "k", "how many orders were placed last month", schema=schema)
    assert got and got[0]["schema_changed"] == ["orders"] and got[0]["relative_dates"]
    text = hk.render_section(got)
    assert "recompute relative dates" in text and "structure of orders changed" in text


def test_connection_and_tenant_deletion_purge_history(on):
    on.record(5, "saved:41", 1, question="q one", sql="SELECT 1", status="ok")
    on.record(5, "saved:42", 1, question="q two", sql="SELECT 1", status="ok")
    on.record("user:9", "saved:43", 9, question="q three", sql="SELECT 1", status="ok")
    assert on.purge(connection_keys=["saved:41"]) == 1 and on.list(5, "saved:42")
    assert on.purge(tenants=[5]) == 1 and on.purge(user_ids=[9]) == 1
    assert data_lifecycle._purge_history(connection_keys=["none"]) == 0


def test_end_to_end_an_earlier_answer_supports_a_later_similar_question(on, manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    state = SessionStub(engine, schema)
    llm = FakeLLM(lambda q, c: REV_SQL)
    first = text_to_sql.run_question(user_id=1, state=state, question="What is the total revenue by customer country?", history=[],
                                     manager=manager, llm=llm)
    assert first.status == "ok"
    assert "PREVIOUSLY ANSWERED" not in llm.contexts[-1]
    entries = on.list("user:1", "k")
    assert entries and entries[0]["status"] == "ok" and entries[0]["sql_text"] == first.sql
    assert set(entries[0]["tables"]) >= {"payments", "orders", "customers"}
    second = text_to_sql.run_question(user_id=1, state=state, question="Show the revenue per country of our customers", history=[],
                                      manager=manager, llm=llm)
    assert second.status == "ok" and second.rag.get("history_examples")
    assert "PREVIOUSLY ANSWERED SIMILAR QUESTIONS" in llm.contexts[-1] and "GROUP BY c.country" in llm.contexts[-1]
    assert llm.calls == ["rag_sql"] and len(llm.contexts) == 2   # generated again with the example as support, not replayed
    # another user of another tenant on the same connection key sees none of it
    other = FakeLLM(lambda q, c: REV_SQL)
    text_to_sql.run_question(user_id=2, state=state, question="Show the revenue per country of our customers", history=[],
                             manager=manager, llm=other)
    assert "PREVIOUSLY ANSWERED" not in other.contexts[-1]


def test_follow_ups_are_recorded_but_never_used(on, manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    state = SessionStub(engine, schema)
    llm = FakeLLM(lambda q, c: REV_SQL)
    text_to_sql.run_question(user_id=1, state=state, question="and by country?", history=[{"role": "user", "content": "revenue"}],
                             manager=manager, llm=llm)
    e = on.list("user:1", "k")
    assert e and e[0]["follow_up"] == 1
    text_to_sql.run_question(user_id=1, state=state, question="revenue by country", history=[], manager=manager, llm=llm)
    assert "PREVIOUSLY ANSWERED" not in llm.contexts[-1]


def test_disabled_means_nothing_is_recorded(manager, shop_path):
    assert hk.get_store() is None
    engine, schema = build_index(manager, shop_path)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many customers are there?",
                                   history=[], manager=manager, llm=FakeLLM(lambda q, c: "SELECT COUNT(*) FROM customers"))
    assert out.status == "ok" and not out.rag.get("history_examples")
    con = sqlite3.connect(Config.HISTORY_DB_PATH) if __import__("os").path.exists(Config.HISTORY_DB_PATH) else None
    assert con is None or con.execute("SELECT name FROM sqlite_master WHERE name='hk_entry'").fetchone() is None


@pytest.mark.parametrize("q,dep", [
    ("and by country?", True), ("only those over 30", True), ("sort it by date", True), ("what about last year?", True),
    ("by region", True), ("What is the average salary per department?", False),
    ("How many orders were shipped to Norway in 2024?", False)])
def test_context_dependence(q, dep):
    assert hk.depends_on_context(q) is dep


def test_a_self_contained_question_mid_conversation_uses_history(on, manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    state = SessionStub(engine, schema)
    llm = FakeLLM(lambda q, c: REV_SQL)
    text_to_sql.run_question(user_id=1, state=state, question="What is the total revenue by customer country?", history=[],
                             manager=manager, llm=llm)
    convo = [{"role": "user", "content": "How many employees are there?"}, {"role": "assistant", "content": "There are 20."}]
    out = text_to_sql.run_question(user_id=1, state=state, question="Show the revenue per country of our customers", history=convo,
                                   manager=manager, llm=llm)
    assert out.rag.get("history_examples") and "PREVIOUSLY ANSWERED" in llm.contexts[-1]
    assert on.list("user:1", "k")[0]["follow_up"] == 0


def test_backfill_imports_twelve_months_of_saved_connection_conversations(on):
    from models import AppUser, Conversation, Message, SavedConnection, get_session, init_db
    init_db()
    db = get_session()
    try:
        u = AppUser(username=f"bf_{datetime.now().timestamp()}", email=f"bf{datetime.now().timestamp()}@example.com", password_hash="x")
        db.add(u)
        db.flush()
        sc = SavedConnection(user_id=u.id, name="shop", db_type="sqlite", tenant_id=None)
        db.add(sc)
        db.flush()
        old = datetime.utcnow() - timedelta(days=200)
        ancient = datetime.utcnow() - timedelta(days=500)
        conv = Conversation(user_id=u.id, connection_id=sc.id, created_at=old)
        db.add(conv)
        db.flush()
        for role, content, sql, when in (("user", "What is the total revenue by customer country?", "", old),
                                          ("assistant", "Revenue per country ...", REV_SQL, old),
                                          ("user", "and only for 2024?", "", old), ("assistant", "...", REV_SQL + " -- 2024", old),
                                          ("user", "How many customers are there?", "", old), ("error", "Database error", "", old),
                                          ("user", "Ancient question about revenue by country", "", ancient),
                                          ("assistant", "...", REV_SQL, ancient)):
            db.add(Message(conversation_id=conv.id, role=role, content=content, sql_text=sql, created_at=when))
        db.commit()
        key, tenant = f"saved:{sc.id}", f"user:{u.id}"
    finally:
        db.close()
    res = hk.backfill_from_messages(on)
    # the app DB is shared by the whole test session: other tests' saved-connection conversations are imported too, so this
    # test checks its own connection's records exactly (3) rather than the global total
    assert res["imported"] >= 3 and len(on.list(tenant, key)) == 3
    assert hk.backfill_from_messages(on)["imported"] == 0                       # idempotent
    rows = {r["question"]: r for r in on.list(tenant, key)}
    assert rows["What is the total revenue by customer country?"]["status"] == "ok"
    assert rows["and only for 2024?"]["follow_up"] == 1
    assert rows["How many customers are there?"]["status"] == "error"
    assert not any("Ancient" in q for q in rows)                                 # outside the 12-month window
    got = on.search(tenant, key, "revenue per country of our customers")
    assert got and got[0]["question"] == "What is the total revenue by customer country?"
