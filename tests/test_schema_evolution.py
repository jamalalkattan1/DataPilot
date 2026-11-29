"""AC-EVO-1 / IT-EVO-01..04: schema evolution after indexing (SQLite). Rename, add, drop, type change, and a change DURING a question.
Metric: statements executed against objects that no longer exist ("no such table/column" from the database) must be 0 with
SCHEMA_VERSION_GUARD on. With the guard off the pre-existing behaviour (stale schema for SCHEMA_CHECK_INTERVAL_SECONDS) is kept
and measured. Report: internal research notes (not published)"""
import shutil
import sqlite3

import pytest

from config import Config
from core import db_connector, query_executor, text_to_sql
from tests.conftest import FakeLLM, SessionStub, build_index

DDL = {
    "rename_table": ["ALTER TABLE orders RENAME TO purchase_orders"],
    "add_column": ["ALTER TABLE orders ADD COLUMN channel TEXT", "UPDATE orders SET channel = 'web'"],
    "drop_column": ["ALTER TABLE orders DROP COLUMN shipping_city"],
    "type_change": ["CREATE TABLE orders_new (order_id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, order_date TEXT, "
                    "status INTEGER, shipping_city TEXT)",
                    "INSERT INTO orders_new SELECT order_id, customer_id, order_date, CASE status WHEN 'delivered' THEN 1 ELSE 0 END, "
                    "shipping_city FROM orders",
                    "DROP TABLE orders", "ALTER TABLE orders_new RENAME TO orders"],
}
# what the (stale) model writes after each change
SQL = {"rename_table": "SELECT COUNT(*) FROM orders",
       "add_column": "SELECT channel, COUNT(*) FROM orders GROUP BY channel",
       "drop_column": "SELECT shipping_city, COUNT(*) FROM orders GROUP BY shipping_city",
       "type_change": "SELECT COUNT(*) FROM orders WHERE status = 'delivered'"}


@pytest.fixture
def evo(manager, shop_path, tmp_path, monkeypatch):
    p = str(tmp_path / "evo.db")
    shutil.copy(shop_path, p)
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    monkeypatch.setattr(Config, "SCHEMA_CHECK_INTERVAL_SECONDS", 3600)    # the window in which a stale schema used to be served
    engine, schema = build_index(manager, p)
    unknown = []
    real = query_executor.execute_query

    def spy(eng, sql, *a, **k):
        try:
            return real(eng, sql, *a, **k)
        except query_executor.ExecutionError as exc:
            if "no such" in str(exc).lower():
                unknown.append(sql)
            raise
    monkeypatch.setattr(query_executor, "execute_query", spy)
    state = SessionStub(engine, schema)
    # first question: the index check runs and records last_check_at (so the next questions are inside the interval)
    text_to_sql.run_question(user_id=1, state=state, question="How many customers are there?", history=[], manager=manager,
                             llm=FakeLLM(lambda q, c: "SELECT COUNT(*) FROM customers"), narrate=False)
    return p, engine, state, unknown


def _ddl(path, stmts):
    c = sqlite3.connect(path)
    for s in stmts:
        c.execute(s)
    c.commit()
    c.close()


def _ask(manager, state, sql_fn, question="How many orders are there?", repair=None):
    return text_to_sql.run_question(user_id=1, state=state, question=question, history=[], manager=manager,
                                    llm=FakeLLM(sql_fn, repair or (lambda q, c, s, e: s)), narrate=False)


@pytest.mark.parametrize("change", list(DDL))
def test_guard_on_never_executes_against_unknown_objects(evo, manager, monkeypatch, change):
    path, engine, state, unknown = evo
    monkeypatch.setattr(Config, "SCHEMA_VERSION_GUARD", True)
    _ddl(path, DDL[change])
    out = _ask(manager, state, lambda q, c: SQL[change])
    assert unknown == [], unknown
    live = db_connector.introspect_schema(engine)
    assert state.schema.fingerprint == live.fingerprint                      # the question used the live schema
    if change == "add_column":
        assert out.status == "ok"                                            # the new column is usable at once
    if change in ("rename_table", "drop_column"):
        assert out.status != "ok"                                            # refused by validation, not by the database


@pytest.mark.parametrize("change", ["rename_table", "drop_column"])
def test_guard_off_keeps_the_previous_behaviour(evo, manager, monkeypatch, change):
    """Measured, not endorsed: without the guard the stale schema is used inside the check interval. The statement passes the
    validator (stale schema) and reaches the database, where EXPLAIN validation (on by default) rejects it before execution."""
    path, engine, state, unknown = evo
    monkeypatch.setattr(Config, "SCHEMA_VERSION_GUARD", False)
    _ddl(path, DDL[change])
    out = _ask(manager, state, lambda q, c: SQL[change])
    assert unknown == [] and out.status != "ok" and "database rejected the query" in out.error
    monkeypatch.setattr(Config, "EXPLAIN_VALIDATION", False)          # without EXPLAIN it is executed against the unknown object
    out = _ask(manager, state, lambda q, c: SQL[change])
    assert unknown and out.status != "ok"


def test_guard_off_refuses_a_new_column_inside_the_interval(evo, manager, monkeypatch):
    path, engine, state, unknown = evo
    monkeypatch.setattr(Config, "SCHEMA_VERSION_GUARD", False)
    _ddl(path, DDL["add_column"])
    assert _ask(manager, state, lambda q, c: SQL["add_column"]).status != "ok"


def test_a_change_during_the_question_runs_nothing(evo, manager, monkeypatch):
    path, engine, state, unknown = evo
    monkeypatch.setattr(Config, "SCHEMA_VERSION_GUARD", True)

    def gen(q, c):     # the schema changes while the model is generating
        _ddl(path, DDL["rename_table"])
        return SQL["rename_table"]
    calls = []
    real = query_executor.execute_query
    monkeypatch.setattr(query_executor, "execute_query", lambda *a, **k: (calls.append(a[1]), real(*a, **k))[1])
    out = _ask(manager, state, gen)
    assert calls == [] and unknown == [] and out.status == "blocked"      # stopped before execution: at EXPLAIN (on by default)
    monkeypatch.setattr(Config, "EXPLAIN_VALIDATION", False)
    _ddl(path, ["ALTER TABLE purchase_orders RENAME TO orders"])
    state.schema = db_connector.introspect_schema(engine)
    out = _ask(manager, state, gen)                                        # without EXPLAIN: the guard's pre-execution check
    assert calls == [] and unknown == [] and out.status == "blocked" and "structure changed" in out.error


def test_no_change_means_no_extra_work(evo, manager, monkeypatch):
    path, engine, state, unknown = evo
    monkeypatch.setattr(Config, "SCHEMA_VERSION_GUARD", True)
    before = state.schema
    out = _ask(manager, state, lambda q, c: "SELECT COUNT(*) FROM orders")
    assert out.status == "ok" and state.schema is before and unknown == []


def test_marker_is_recorded_and_unknown_engines_are_skipped(evo):
    path, engine, state, unknown = evo
    assert state.schema.schema_marker and state.schema.schema_marker.startswith("sqlite:")
    assert text_to_sql._schema_changed(engine, type("S", (), {"schema_marker": None})()) is False
