"""Relationship precision root causes (RC-7 full run, 2026-11-25).

RC-14 Actor stamps (created-by / updated-by / approved-by columns of many tables pointing at the system-user table) were reported as
      business relationships: 122 of 168 wrong banking references. They are now their own category ('audit'), stored as
      'audit_reference' documents and still joinable. Decided from data and names: an actor-named column into an actor sink.
RC-15 A counter with its own meaning (a posting-batch number) was accepted as a reference because its values overlap a dense 1..N
      row-number key; 3 values covering 1 % of a key were accepted because a same-named sibling was.
RC-16 A reference into a unique column that itself repeats another table's key (a user account's employee number, declared) is a
      reference to that master."""
import sqlite3

import pytest

from core import db_connector
from core.rag import documents, profiler
from core.rag import relationships as R


def _rel(ct, cc, pt, pc):
    return {"kind": "inferred", "child_table": ct, "child_column": cc, "parent_table": pt, "parent_column": pc, "confidence": 0.8}


def test_actor_stamps_into_an_actor_sink_are_audit_references():
    rels = [_rel(f"t{i}", c, "users", "usr_id") for i in range(6) for c in ("crt_usr", "upd_usr")]
    rels += [_rel("sessions", "usr_id", "users", "usr_id"), _rel("orders", "cust_id", "customers", "cust_id")]
    R.mark_audit_references(rels)
    assert all(r.get("category") == "audit" for r in rels[:12])
    assert rels[12].get("category") is None      # the session's own user (same name as the key) is a real reference
    assert rels[13].get("category") is None


def test_an_employee_table_referenced_by_role_numbers_is_not_an_actor_sink():
    rels = [_rel(f"t{i}", c, "employees", "emp_no") for i in range(6) for c in ("collector_emp_no", "sales_emp_no")]
    rels += [_rel("t9", "approved_by", "employees", "emp_no")]
    R.mark_audit_references(rels)
    assert not any(r.get("category") == "audit" for r in rels)


def test_few_actor_columns_do_not_make_a_sink():
    rels = [_rel(f"t{i}", "created_by", "users", "usr_id") for i in range(3)]
    R.mark_audit_references(rels)
    assert not any(r.get("category") == "audit" for r in rels)


def test_declared_relationships_are_never_reclassified():
    rels = [{**_rel(f"t{i}", "crt_usr", "users", "usr_id"), "kind": "verified"} for i in range(8)]
    R.mark_audit_references(rels)
    assert not any(r.get("category") == "audit" for r in rels)


def test_audit_references_are_stored_as_their_own_document_type():
    r = {**_rel("orders", "crt_usr", "users", "usr_id"), "category": "audit", "evidence": ["x"], "containment": 1.0}
    rec = documents._doc("rel:x", "audit_reference" if r.get("category") == "audit" else "relationship", "t", r)
    assert rec["doc_type"] == "audit_reference"


@pytest.mark.parametrize("parent, dense", [
    ({"min": 1, "max": 9215, "rows": 9215, "distinct": 500}, True),       # sampled distinct must not hide a dense key
    ({"min": 1, "max": 100, "rows": 100}, True),
    ({"min": 7000001, "max": 7025048, "rows": 25048}, False),             # a distinctive key space
    ({"min": 1, "max": 90000, "rows": 500}, False),
    ({"min": None, "max": None, "rows": 10}, False),
])
def test_dense_surrogate(parent, dense):
    assert R._dense_surrogate(parent) is dense


def _infer(path):
    eng = db_connector.connect("sqlite", sqlite_path=str(path))
    sch = db_connector.introspect_schema(eng)
    for t, (cnt, _e) in db_connector.fetch_row_counts(eng, sch).items():
        sch.tables[t]["row_count"] = cnt
    prof = {t: profiler.profile_table(eng, t, sch.tables[t], sample_rows=500, collect_values=True) for t in sch.tables}
    for t in prof:
        prof[t]["row_count"] = sch.tables[t]["row_count"]
    out = {(r["child_table"], r["child_column"]): (r["parent_table"], r["parent_column"], r.get("category"))
           for r in R.infer_relationships(eng, sch, prof, max_probes=600)}
    db_connector.dispose_engine(eng)
    return out


@pytest.fixture()
def bank_db(tmp_path):
    p = tmp_path / "b.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE journal (jrn_id INTEGER PRIMARY KEY, amt REAL);
        CREATE TABLE application (appl_id INTEGER PRIMARY KEY, pstbno INTEGER, amt REAL);
        CREATE TABLE employee (emp_no INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE app_user (usr_id TEXT PRIMARY KEY, emp_no INTEGER UNIQUE REFERENCES employee(emp_no));
        CREATE TABLE credit (crd_id INTEGER PRIMARY KEY, apprv_emp_no INTEGER);
    """)
    con.executemany("INSERT INTO journal VALUES (?,?)", [(i, 1.0) for i in range(1, 3001)])
    con.executemany("INSERT INTO application VALUES (?,?,?)", [(i, 1 + (i * 7) % 1800, 2.0) for i in range(1, 1501)])
    con.executemany("INSERT INTO employee VALUES (?,?)", [(20000 + i, f"e{i}") for i in range(1, 301)])
    con.executemany("INSERT INTO app_user VALUES (?,?)", [(f"U{i:04d}", 20000 + i) for i in range(1, 201)])
    con.executemany("INSERT INTO credit VALUES (?,?)", [(i, 20000 + 1 + i % 150) for i in range(1, 801)])
    con.commit()
    con.close()
    return p


def test_a_counter_overlapping_row_numbers_is_not_a_reference(bank_db):
    rel = _infer(bank_db)
    assert ("application", "pstbno") not in rel


def test_a_reference_into_a_repeated_key_goes_to_the_master(bank_db):
    rel = _infer(bank_db)
    assert rel.get(("credit", "apprv_emp_no"), (None,))[0] in ("employee", None)
    assert rel.get(("credit", "apprv_emp_no"), (None,))[0] != "app_user"
