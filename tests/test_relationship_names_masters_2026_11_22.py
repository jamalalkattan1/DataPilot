"""Relationship root causes from the banking full run (2026-11-22).

RC-8  73 of 78 'supported/named' references were wrong. Four name readings caused them: a measure tied to an id through a modifier
      word (score value -> collateral via 'security'), identical housekeeping names (SEQNO -> SEQNO), a two-letter stem (RV -> RVRS_ID)
      or a per-parent sequence (ACTV_SEQ -> ACT_ID) read as an abbreviation, and a modifier rather than the head carrying the concept
      (posting batch number -> journal via 'posting').
RC-9  25 true references were attached to a one-to-one extension of the real parent (card id -> card controls instead of the card
      master), because the extension holds the same key set under the same name. The database's own declared foreign keys and
      extension chains now send them to the master."""
import sqlite3

import pytest

from core import db_connector
from core.rag import profiler
from core.rag import relationships as R


@pytest.mark.parametrize("pair", [
    ("AU_SES", "SEQNO", "POS_SUM", "SEQNO"),
    ("GL_ENT", "LOAD_SEQ", "DLQ_HST", "LOAD_SEQ"),
    ("AU_TRL", "RV", "SWT_RVRS_Q", "RVRS_ID"),
    ("CASE_ACTV", "ACTV_SEQ", "COLL_ACT", "ACT_ID"),
])
def test_housekeeping_names_are_not_name_evidence(pair):
    assert R.name_affinity(*pair)[0] == 0.0


@pytest.mark.parametrize("pair", [
    ("tb_showing", "scr_no", "tb_screen", "scr_no"),          # a screen NUMBER, not a score
    ("ldg_a", "rgn_k", "reg_t", "rg_cd"),                      # the parent stem may be short; the child's is not
    ("orders", "cust_id", "customers", "cust_id"),
    ("atm_rpl", "cust_emp_no", "hr_emp", "emp_no"),
    ("run_members", "run_id", "settle_runs", "run_id"),       # a settlement run is an entity: no sequence or version word
    ("items", "batch_id", "batches", "batch_id"),
    ("readings", "load_id", "loads", "load_id"),
])
def test_real_reference_names_keep_their_evidence(pair):
    assert R.name_affinity(*pair)[0] > 0.0


@pytest.mark.parametrize("col, measure", [
    ("RQST_AMT", True), ("SCR_VAL", True), ("PTS_BAL", True), ("FRD_SCR", True), ("TXN_CNT", True),
    ("SCR_NO", False), ("CRD_ID", False), ("AMT_CD", False), ("CREATED_BY", False), ("CUST_ID", False),
])
def test_measure_heads(col, measure):
    assert R._measure_head(col) is measure


def test_concept_comes_from_the_head_not_a_modifier():
    # 'posting' (a modifier of a batch number) must not tie the batch number to a posting journal
    assert R.name_affinity("PYMT", "PST_BTCH_NO", "ATMJ_DTL", "JRN_ID")[0] == 0.0


def _infer(path):
    eng = db_connector.connect("sqlite", sqlite_path=str(path))
    sch = db_connector.introspect_schema(eng)
    for t, (cnt, _e) in db_connector.fetch_row_counts(eng, sch).items():
        sch.tables[t]["row_count"] = cnt
    prof = {t: profiler.profile_table(eng, t, sch.tables[t], sample_rows=2000, collect_values=True) for t in sch.tables}
    for t in prof:
        prof[t]["row_count"] = sch.tables[t]["row_count"]
    out = {(r["child_table"], r["child_column"]): (r["parent_table"], r["parent_column"])
           for r in R.declared_relationships(sch) + R.infer_relationships(eng, sch, prof, max_probes=600)}
    db_connector.dispose_engine(eng)
    return out


@pytest.fixture()
def cards_db(tmp_path):
    p = tmp_path / "cards.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE crd_acct (acct_id INTEGER PRIMARY KEY, opn_dt TEXT, lmt_amt REAL);
        CREATE TABLE crd_acct_bal (cr_acct_id INTEGER PRIMARY KEY, ldgr_bal REAL);
        CREATE TABLE crd_mst (crd_id INTEGER PRIMARY KEY, cr_acct_id INTEGER REFERENCES crd_acct(acct_id), crd_typ TEXT);
        CREATE TABLE crd_ctl (crd_id INTEGER PRIMARY KEY, ecm_on TEXT, atm_on TEXT);
        CREATE TABLE fee_txn (fee_id INTEGER PRIMARY KEY, crd_id INTEGER, cr_acct_id INTEGER, fee_amt REAL);
        CREATE TABLE alert (alrt_id INTEGER PRIMARY KEY, crd_id INTEGER, sev TEXT);
    """)
    con.executemany("INSERT INTO crd_acct VALUES (?,?,?)", [(500000 + i, "2024-01-01", 1000.0 * i) for i in range(1, 301)])
    con.executemany("INSERT INTO crd_acct_bal VALUES (?,?)", [(500000 + i, 10.0 * i) for i in range(1, 301)])
    con.executemany("INSERT INTO crd_mst VALUES (?,?,?)", [(700000 + i, 500000 + 1 + i % 300, "CD"[i % 2]) for i in range(1, 801)])
    con.executemany("INSERT INTO crd_ctl VALUES (?,?,?)", [(700000 + i, "YN"[i % 2], "Y") for i in range(1, 801)])
    con.executemany("INSERT INTO fee_txn VALUES (?,?,?,?)", [(i, 700000 + 1 + i % 800, 500000 + 1 + i % 300, 5.0) for i in range(1, 2001)])
    con.executemany("INSERT INTO alert VALUES (?,?,?)", [(i, 700000 + 1 + (7 * i) % 800, "HML"[i % 3]) for i in range(1, 1201)])
    con.commit()
    con.close()
    return p


def test_references_go_to_the_master_not_its_one_to_one_extension(cards_db):
    rel = _infer(cards_db)
    # the declared convention: crd_mst.cr_acct_id -> crd_acct.acct_id, so fee_txn.cr_acct_id follows it (not the balance extension)
    assert rel[("fee_txn", "cr_acct_id")] == ("crd_acct", "acct_id")
    # crd_ctl is a one-to-one extension of crd_mst: references to card ids go to the master
    assert rel[("fee_txn", "crd_id")] == ("crd_mst", "crd_id")
    assert rel[("alert", "crd_id")] == ("crd_mst", "crd_id")
    # the extensions themselves are still linked to their masters
    assert rel.get(("crd_ctl", "crd_id")) == ("crd_mst", "crd_id")
