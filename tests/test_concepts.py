import random
import sqlite3

import pytest

from core import db_connector
from core.rag import profiler, relationships, semantics


@pytest.fixture(scope="module")
def sem(tmp_path_factory):
    rnd = random.Random(3)
    path = str(tmp_path_factory.mktemp("sem") / "s.db")
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE a1 (c01 INTEGER, c02 TEXT, c03 TEXT, c04 TEXT);
        CREATE TABLE inv_stock_x (wh_k INTEGER, p_7 INTEGER, snap_dt TEXT, q_sys INTEGER, q_cnt INTEGER);
        CREATE TABLE wh_z (wk INTEGER, nm_x TEXT, cap_n INTEGER);
        CREATE TABLE ledgerish (v2_id INTEGER, cust_k INTEGER, dt_0 TEXT, st_c TEXT, amt_raw REAL, ccy_x TEXT, wh_k INTEGER);
        CREATE TABLE zq_9 (c1 INTEGER, c2 TEXT, c3 REAL);
        CREATE TABLE hist_x (e_id INTEGER, ou_id INTEGER, fr_dt TEXT, to_dt TEXT, is_cur TEXT);
        CREATE TABLE emp_m (e_id INTEGER, nm TEXT, mgr_ref INTEGER, hir_dt TEXT, dpt_ref TEXT);
        CREATE TABLE ou_m (ou_id INTEGER, ou_nm TEXT, par_id INTEGER);
    """)
    first = ["Noah", "Maya", "Omar", "Lina", "Adam", "Sara"]
    last = ["Khalil", "Smith", "Nasser", "Muller", "Patel", "Farouk"]
    c.executemany("INSERT INTO a1 VALUES (?,?,?,?)", [(i, f"{rnd.choice(first)} {rnd.choice(last)}", f"u{i}@mail.com", rnd.choice(["US", "DE", "JO"])) for i in range(1, 80)])
    c.executemany("INSERT INTO wh_z VALUES (?,?,?)", [(i, f"WH-{i}", 1000 * i) for i in range(1, 6)])
    c.executemany("INSERT INTO inv_stock_x VALUES (?,?,?,?,?)", [(rnd.randint(1, 5), rnd.randint(1, 50), "2024-01-31", 100, 98) for _ in range(300)])
    c.executemany("INSERT INTO ledgerish VALUES (?,?,?,?,?,?,?)", [(i, rnd.randint(1, 79), f"2024-02-{1 + i % 27:02d}", rnd.choice(["delivered", "shipped", "cancelled"]), 10.5 * i, "USD", rnd.randint(1, 5)) for i in range(1, 400)])
    c.executemany("INSERT INTO zq_9 VALUES (?,?,?)", [(i, f"x{rnd.randint(1, 9)}", rnd.random()) for i in range(200)])
    c.executemany("INSERT INTO emp_m VALUES (?,?,?,?,?)", [(i, f"{rnd.choice(first)} {rnd.choice(last)}", max(1, i // 5), f"2020-01-{1 + i % 27:02d}", f"D{i % 4}") for i in range(1, 40)])
    c.executemany("INSERT INTO ou_m VALUES (?,?,?)", [(i, rnd.choice(["Sales", "Finance", "Operations"]), None if i == 1 else 1) for i in range(1, 12)])
    c.executemany("INSERT INTO hist_x VALUES (?,?,?,?,?)", [(rnd.randint(1, 39), rnd.randint(1, 11), "2021-01-01", rnd.choice([None, "2022-01-01"]), rnd.choice(["1", "0"])) for _ in range(90)])
    c.commit()
    c.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    for t, (n, _x) in db_connector.fetch_row_counts(engine, schema).items():
        schema.tables[t]["row_count"] = n
    profiles = {t: profiler.profile_table(engine, t, i) for t, i in schema.tables.items()}
    rels = relationships.infer_relationships(engine, schema, profiles)
    ref = {}
    for r in rels:
        ref[r["parent_table"]] = ref.get(r["parent_table"], 0) + 1
    out, _mode = semantics.build_semantics(schema, profiles, list(schema.tables), ref, use_llm=False, relationships=rels)
    db_connector.dispose_engine(engine)
    return {t: v["table"] for t, v in out.items()}


def test_party_table_is_identified_from_values_not_name(sem):
    assert "customer" in sem["a1"]["meaning"]
    assert sem["a1"]["uncertain"] or sem["a1"]["confidence"] < 0.7


def test_inventory_snapshot_is_not_confused_with_invoices(sem):
    assert "invoice" not in sem["inv_stock_x"]["meaning"]
    assert "inventory" in sem["inv_stock_x"]["meaning"] or sem["inv_stock_x"]["uncertain"]


def test_misleading_name_is_overridden_by_evidence(sem):
    m = sem["ledgerish"]["meaning"]
    assert "order" in m and "ledger" not in m


def test_warehouse_lookup_from_references(sem):
    assert "warehouse" in sem["wh_z"]["meaning"]


def test_hierarchy_and_employee_tables(sem):
    assert "employee" in sem["emp_m"]["meaning"]
    assert "unit" in sem["ou_m"]["meaning"] or "organi" in sem["ou_m"]["meaning"]


def test_history_table_found_by_validity_dates(sem):
    assert "history" in sem["hist_x"]["meaning"]


def test_no_evidence_means_unclear_not_invented(sem):
    assert sem["zq_9"]["uncertain"] and "unclear" in sem["zq_9"]["meaning"]
    assert sem["zq_9"]["confidence"] < 0.5


def test_confident_meanings_carry_evidence_and_stay_labelled_inferred(sem):
    for t, v in sem.items():
        if not v["uncertain"]:
            assert v["source"] == "heuristic" and v["evidence"]


def test_concept_scoring_is_deterministic(sem):
    assert semantics._name_is_recognised("customers") and not semantics._name_is_recognised("zlog_2")
