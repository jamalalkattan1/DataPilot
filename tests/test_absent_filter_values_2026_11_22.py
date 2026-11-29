"""Absent filter values (banking failure review, 2026-11-22): of 64 wrong answers whose context held every needed table, most
filtered a coded column with a value the column never holds (CUST_TYP = 'F' for female, SEG_CD = 'Youth', APPL_STS = 'DECLINED'
where the column stores short codes). The query runs and returns a wrong count. A filter value that a short code-like column never
holds is now reported with the stored values, so one repair can use the stored code."""
import sqlite3

import pytest

from core import db_connector, sql_semantics_check as chk
from tests.test_app_e2e import _client, _connect_demo, _register, _uid, mgr  # noqa: F401 - fixture


@pytest.fixture()
def cards(tmp_path):
    p = tmp_path / "c.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE appl (appl_id INTEGER PRIMARY KEY, appl_sts TEXT, cust_nm TEXT, doc_typ TEXT, amt REAL);
        CREATE TABLE note (note_id INTEGER PRIMARY KEY, txt TEXT);
    """)
    con.executemany("INSERT INTO appl VALUES (?,?,?,?,?)",
                    [(i, ("A", "D", "P")[i % 3], f"Customer {i}", ("PSPT", "NID")[i % 2], 10.0 * i) for i in range(1, 61)])
    con.executemany("INSERT INTO note VALUES (?,?)", [(i, f"free text number {i}") for i in range(1, 61)])
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    yield engine, db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)


@pytest.mark.parametrize("sql, bad, stored", [
    ("SELECT COUNT(*) FROM appl WHERE appl_sts = 'DECLINED'", "'DECLINED'", ["'A' (20 records)", "'D' (20 records)", "'P' (20 records)"]),
    ("SELECT COUNT(*) FROM appl a WHERE a.appl_sts IN ('D', 'REJECTED')", "'REJECTED'", ["'A' (20 records)", "'D' (20 records)"]),
    ("SELECT COUNT(*) FROM appl WHERE doc_typ LIKE '%Passport%'", "'%Passport%'", ["'PSPT' (30 records)", "'NID' (30 records)"]),
    ("SELECT COUNT(*) FROM (SELECT * FROM appl WHERE appl_sts = 'Closed') x", "'Closed'", ["'P' (20 records)"]),
])
def test_value_the_column_never_holds_is_reported_with_the_stored_values(cards, sql, bad, stored):
    engine, schema = cards
    found = chk.absent_value_findings(sql, schema, engine)
    assert len(found) == 1 and bad in found[0] and "no such records" in found[0]
    assert all(s in found[0] for s in stored)
    if "REJECTED" in sql:
        assert "'D', " not in found[0].split("matches no record")[0]          # the stored 'D' of the IN list is not reported


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM appl WHERE appl_sts = 'D'",
    "SELECT COUNT(*) FROM appl WHERE appl_sts = 'd'",                 # letter case is the case rewrite's job, not a missing value
    "SELECT COUNT(*) FROM appl WHERE appl_sts IN ('A', 'P')",
    "SELECT COUNT(*) FROM appl WHERE doc_typ LIKE 'PS%'",
    "SELECT COUNT(*) FROM appl WHERE cust_nm = 'Nobody'",             # 60 distinct names: not a code column, not checked
    "SELECT COUNT(*) FROM note WHERE txt LIKE '%invoice%'",           # free text: not checked
    "SELECT COUNT(*) FROM appl WHERE amt = 5",                        # not a text literal
    "SELECT COUNT(*) FROM appl WHERE appl_sts = cust_nm",             # not a literal
    "SELECT COUNT(*) FROM appl a WHERE a.sts_cd = 'A'",               # column the table does not have: not probed (no fake value)
    "SELECT COUNT(*) FROM appl a JOIN note n ON a.appl_id = n.note_id WHERE n.appl_sts = 'X'",
])
def test_stored_values_and_non_code_columns_are_not_reported(cards, sql):
    engine, schema = cards
    assert chk.absent_value_findings(sql, schema, engine) == []


def test_protected_columns_are_never_probed(cards):
    engine, schema = cards
    probed = []
    assert chk.absent_value_findings("SELECT COUNT(*) FROM appl WHERE appl_sts = 'DECLINED'", schema, engine,
                                     protected=lambda t, c: probed.append((t, c)) or True) == []
    assert probed == [("appl", "appl_sts")]


def test_no_engine_or_unparsable_sql_gives_no_finding(cards):
    _engine, schema = cards
    assert chk.absent_value_findings("SELECT COUNT(*) FROM appl WHERE appl_sts = 'X'", schema, None) == []
    assert chk.absent_value_findings("SELEC nonsense ((", schema, _engine) == []


def test_pipeline_repairs_an_absent_value_with_the_stored_one(mgr, scripted_llm):
    c = _client()
    uid = _uid(_register(c))
    _connect_demo(c, mgr, uid)
    scripted_llm.sql_by_question["furniture"] = "SELECT COUNT(*) AS n FROM Products WHERE Category = 'Furnishings'"
    scripted_llm.sql_by_question["__repair__"] = "SELECT COUNT(*) AS n FROM Products WHERE Category = 'Furniture'"
    body = c.post("/api/chat", json={"message": "How many furniture products are there?"}).get_json()
    assert body["ok"], body
    assert "'Furniture'" in body["sql"] and body["rows"][0]["n"] > 0
    repair_prompts = [p for p in scripted_llm.prompts if "failed for the" in p]
    assert repair_prompts and "'Furnishings'" in repair_prompts[0] and "'Furniture'" in repair_prompts[0]
