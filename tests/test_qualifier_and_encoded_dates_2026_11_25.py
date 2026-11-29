"""RC-19 / RC-20 (RC-7 full run, 2026-11-25).

RC-19 The model dropped a qualifier the question states ('frozen' accounts) or used another stored code ('open' -> RSV instead of
      OPN) although a code column of a table the query uses stores a code that spells the word. Checked after generation; soft.
RC-20 Date functions on an INTEGER column storing YYYYDDD / YYYYMMDD dates return nothing; reported with the encoding."""
import sqlite3

import pytest

from core import db_connector, sql_semantics_check as chk


@pytest.fixture()
def db(tmp_path):
    p = tmp_path / "q.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE acct (acct_id INTEGER PRIMARY KEY, acct_sts TEXT, opn_dt TEXT, ccy_cd TEXT);
        CREATE TABLE exc_itm (itm_id INTEGER PRIMARY KEY, exc_sts TEXT, pst_dt INTEGER, pst_dt8 INTEGER);
        CREATE TABLE note (note_id INTEGER PRIMARY KEY, acct_id INTEGER, txt TEXT);
    """)
    con.executemany("INSERT INTO acct VALUES (?,?,?,?)",
                    [(i, ("ACTV", "FRZN", "CLSD")[i % 3], "2025-01-01", ("USD", "EUR")[i % 2]) for i in range(1, 61)])
    con.executemany("INSERT INTO exc_itm VALUES (?,?,?,?)",
                    [(i, ("OPN", "RSV")[i % 2], 2024001 + i, 20240101 + i) for i in range(1, 61)])
    con.executemany("INSERT INTO note VALUES (?,?,?)", [(i, i, f"text {i}") for i in range(1, 61)])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    yield eng, db_connector.introspect_schema(eng)
    db_connector.dispose_engine(eng)


def test_an_unfiltered_column_is_not_reported(db):
    # refined after the paired replay: suggesting a filter the query lacks added redundant filters (4 losses, 0 gains)
    eng, sch = db
    assert chk.qualifier_value_findings("SELECT COUNT(*) FROM acct", "How many frozen accounts are there?", sch, eng) == []


def test_another_stored_code_is_reported(db):
    eng, sch = db
    f = chk.qualifier_value_findings("SELECT COUNT(*) FROM exc_itm WHERE exc_sts = 'RSV'", "How many exceptions are still open?", sch, eng)
    assert len(f) == 1 and "'OPN'" in f[0] and "'rsv'" in f[0].lower()


@pytest.mark.parametrize("sql, q", [
    ("SELECT COUNT(*) FROM acct WHERE acct_sts = 'FRZN'", "How many frozen accounts are there?"),       # already filtered
    ("SELECT COUNT(*) FROM acct", "How many accounts are there?"),                                       # no qualifier
    ("SELECT COUNT(*) FROM acct WHERE opn_dt >= '2025-01-01'", "How many accounts were opened in 2025?"),  # 'opened' <- OPN_DT
    ("SELECT COUNT(*) FROM note", "How many frozen notes are there?"),                                   # no code column holds it
])
def test_no_finding_when_the_question_is_already_served(db, sql, q):
    eng, sch = db
    assert chk.qualifier_value_findings(sql, q, sch, eng) == []


def test_protected_columns_are_never_probed(db):
    eng, sch = db
    seen = []
    assert chk.qualifier_value_findings("SELECT COUNT(*) FROM acct WHERE acct_sts = 'ACTV'", "How many frozen accounts?", sch, eng,
                                        protected=lambda t, c: seen.append(c) or True) == []
    assert seen


@pytest.mark.parametrize("sql, fmt", [
    ("SELECT COUNT(*) FROM exc_itm WHERE strftime('%Y', pst_dt) = '2024'", "YYYYDDD"),
    ("SELECT COUNT(*) FROM exc_itm WHERE strftime('%Y', pst_dt8) = '2024'", "YYYYMMDD"),
])
def test_date_functions_on_integer_encoded_dates_are_reported(db, sql, fmt):
    eng, sch = db
    f = chk.encoded_date_findings(sql, sch, eng)
    assert len(f) == 1 and fmt in f[0]


def test_text_dates_and_numeric_comparisons_are_fine(db):
    eng, sch = db
    assert chk.encoded_date_findings("SELECT COUNT(*) FROM acct WHERE strftime('%Y', opn_dt) = '2025'", sch, eng) == []
    assert chk.encoded_date_findings("SELECT COUNT(*) FROM exc_itm WHERE pst_dt BETWEEN 2024001 AND 2024366", sch, eng) == []


def test_a_filtered_column_with_a_non_matching_code_is_reported(db):
    eng, sch = db
    f = chk.qualifier_value_findings("SELECT COUNT(*) FROM acct WHERE acct_sts = 'ACTV'", "How many frozen accounts are there?", sch, eng)
    assert len(f) == 1 and "'FRZN'" in f[0] and "'actv'" in f[0].lower()
