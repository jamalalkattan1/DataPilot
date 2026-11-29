"""P-39 / ADR-020 / T-09: SQLite plan-cost gate (faithful port of schemagraph agent/cost.py). UT-EXE-04."""
import sqlite3

import pytest

from config import Config
from core import db_connector, query_executor, sql_cost
from core.sql_validator import FixableSQLError


def _names(sizes):
    return sql_cost.SqliteNames(table_rows=lambda n: sizes.get(n.lower()))


def test_nested_scans_multiply():
    rows = [(2, 0, 0, "SCAN a"), (3, 0, 0, "SCAN b")]
    work, reason = sql_cost.sqlite_plan_cost(rows, _names({"a": 1000, "b": 2000}))
    assert work == 1000 + 1000 * 2000
    assert reason == "nested loop: SCAN a (1,000 rows) × SCAN b (2,000 rows)"


def test_index_search_costs_one_lookup_per_outer_row():
    rows = [(2, 0, 0, "SCAN o"), (3, 0, 0, "SEARCH c USING INTEGER PRIMARY KEY (rowid=?)")]
    work, _ = sql_cost.sqlite_plan_cost(rows, _names({"o": 1000, "c": 10 ** 9}))
    assert work == 2000


def test_automatic_index_adds_its_build_scan():
    rows = [(2, 0, 0, "SCAN o"), (3, 0, 0, "SEARCH c USING AUTOMATIC COVERING INDEX (k=?)")]
    work, _ = sql_cost.sqlite_plan_cost(rows, _names({"o": 10, "c": 500}))
    assert work == 10 + 500 + 10


def test_correlated_subquery_runs_per_outer_row():
    rows = [(2, 0, 0, "SCAN o"), (5, 0, 0, "CORRELATED SCALAR SUBQUERY 1"), (6, 5, 0, "SCAN i")]
    work, reason = sql_cost.sqlite_plan_cost(rows, _names({"o": 100, "i": 1000}))
    assert work == 100 + 100 * 1000
    assert reason.startswith("correlated subquery run")


def test_materialised_cte_is_sized_by_its_filling_nest():
    rows = [(2, 0, 0, "MATERIALIZE c"), (3, 2, 0, "SCAN t"), (8, 0, 0, "SCAN c"), (9, 0, 0, "SCAN u")]
    names = sql_cost.SqliteNames(table_rows=lambda n: {"t": 50, "u": 4}.get(n))
    work, _ = sql_cost.sqlite_plan_cost(rows, names)
    assert work == 50 + 50 + 50 * 4


def test_old_plan_format_fails_open():
    assert sql_cost.sqlite_plan_cost([(2, 0, 0, "SCAN TABLE a")], _names({"a": 10 ** 9})) == (None, "")
    assert sql_cost.cost_refusal(None, "", 1.0) is None


def test_unknown_sizes_count_as_one_row():
    work, _ = sql_cost.sqlite_plan_cost([(2, 0, 0, "SCAN a"), (3, 0, 0, "SCAN b")], _names({}))
    assert work == 2


def _db(tmp_path):
    p = str(tmp_path / "c.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE big_a (id INTEGER PRIMARY KEY, v INTEGER)")
    con.execute("CREATE TABLE big_b (id INTEGER PRIMARY KEY, w INTEGER)")
    con.executemany("INSERT INTO big_a VALUES (?, ?)", [(i, i % 7) for i in range(1, 50)])
    con.executemany("INSERT INTO big_b VALUES (?, ?)", [(i, i % 5) for i in range(1, 50)])
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=p)
    schema = db_connector.introspect_schema(engine)
    return engine, schema


def test_explain_reports_estimated_rows_with_aliases(tmp_path):
    engine, schema = _db(tmp_path)
    schema.tables["big_a"]["row_count"] = 10 ** 6
    schema.tables["big_b"]["row_count"] = 10 ** 6
    plan = query_executor.explain_query(engine, "SELECT COUNT(*) FROM big_a x, big_b y WHERE x.v < y.w", 15, schema=schema)
    assert plan["ok"] and plan["estimated_rows"] >= 10 ** 12
    assert "SCAN x" in plan["cost_reason"] and "SCAN y" in plan["cost_reason"]


def test_explain_without_schema_is_unchanged(tmp_path):
    engine, _schema = _db(tmp_path)
    plan = query_executor.explain_query(engine, "SELECT * FROM big_a", 15)
    assert plan == {"ok": True, "estimated_cost": None, "estimated_rows": None}


def test_gate_refuses_catastrophic_plan_and_accepts_indexed_join(tmp_path):
    engine, schema = _db(tmp_path)
    schema.tables["big_a"]["row_count"] = 10 ** 6
    schema.tables["big_b"]["row_count"] = 10 ** 6
    bad = query_executor.explain_query(engine, "SELECT COUNT(*) FROM big_a x, big_b y WHERE x.v < y.w", 15, schema=schema)
    assert sql_cost.cost_refusal(bad["estimated_rows"], bad["cost_reason"], Config.SQLITE_MAX_PLAN_ROWS) is not None
    good = query_executor.explain_query(engine, "SELECT COUNT(*) FROM big_a x JOIN big_b y ON y.id = x.id", 15, schema=schema)
    assert sql_cost.cost_refusal(good["estimated_rows"], good["cost_reason"], Config.SQLITE_MAX_PLAN_ROWS) is None


def test_pipeline_refuses_catastrophic_sqlite_plan(tmp_path):
    from core import text_to_sql
    engine, schema = _db(tmp_path)
    schema.tables["big_a"]["row_count"] = 10 ** 6
    schema.tables["big_b"]["row_count"] = 10 ** 6
    with pytest.raises(FixableSQLError) as exc:
        text_to_sql._prepare_and_execute(engine, schema, "SELECT COUNT(*) FROM big_a x, big_b y WHERE x.v < y.w", [], [], {})
    assert "would process about" in str(exc.value)
