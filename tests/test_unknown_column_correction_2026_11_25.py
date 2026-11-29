"""RC-17 (RC-7 full run, 2026-11-25): 11 answers stayed blocked on an unknown column after two model repairs - a misspelled name or
a real column qualified with the wrong table of the same query. They are corrected deterministically from the visible schema,
among the tables the query uses; anything ambiguous is left to the model repair."""
import copy
import sqlite3

import pytest

from core import db_connector
from core.sql_validator import correct_unknown_columns, validate_query


@pytest.fixture()
def bank(tmp_path):
    p = tmp_path / "b.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE cust (cust_no INTEGER PRIMARY KEY, ntnlty TEXT, seg_cd TEXT);
        CREATE TABLE acct (acct_id INTEGER PRIMARY KEY, cust_no INTEGER, jnt_fl TEXT, arch_fl TEXT);
        CREATE TABLE acct_bal (acct_id INTEGER PRIMARY KEY, chgoff_fl TEXT, ldgr_bal REAL);
        CREATE TABLE secret (acct_id INTEGER PRIMARY KEY, ntnlty_x TEXT, hidden_amt REAL);
    """)
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    yield db_connector.introspect_schema(eng)
    db_connector.dispose_engine(eng)


def test_a_misspelled_column_is_corrected_to_the_clear_closest(bank):
    sql, notes = correct_unknown_columns("SELECT COUNT(*) FROM acct a JOIN cust c ON a.cust_no = c.cust_no WHERE c.ntlty = 'JO'", bank)
    assert sql and "c.ntnlty" in sql.lower() and notes
    validate_query(sql, bank)


def test_a_column_of_another_used_table_is_requalified(bank):
    sql, _ = correct_unknown_columns("SELECT COUNT(*) FROM acct a JOIN acct_bal b ON a.acct_id = b.acct_id WHERE a.chgoff_fl = 'Y'", bank)
    assert sql and "b.chgoff_fl" in sql.lower()
    validate_query(sql, bank)


@pytest.mark.parametrize("sql", [
    "SELECT SUM(ldgr_bal) FROM acct",                         # the owner table is not in the query: left to the model (hint)
    "SELECT trmnl_id FROM acct",                              # nothing close
    "SELECT acct_id FROM acct a JOIN acct_bal b ON a.acct_id = b.acct_id",   # ambiguous: two used tables have it
    "SELECT x.n FROM (SELECT COUNT(*) AS n FROM acct) x",     # derived columns are not checked
])
def test_ambiguous_or_missing_names_are_not_guessed(bank, sql):
    assert correct_unknown_columns(sql, bank)[0] is None


def test_only_the_visible_schema_is_used(bank):
    visible = copy.deepcopy(bank)
    visible.tables.pop("secret")
    # the hidden table is not even consulted: a query naming it is not "corrected" through it
    sql, _ = correct_unknown_columns("SELECT hidden_amt FROM acct", visible)
    assert sql is None
    sql, _ = correct_unknown_columns("SELECT s.ntnlty_y FROM secret s", visible)
    assert sql is None


def test_no_schema_means_no_correction(bank):
    assert correct_unknown_columns("SELECT ntlty FROM cust", None) == (None, [])


@pytest.mark.parametrize("sql", [
    # RC-22: the join key is named on the wrong table; requalifying it would compare acct_bal.chgoff_fl / acct.acct_id with itself
    "SELECT COUNT(*) FROM acct a JOIN acct_bal b ON b.cust_no = a.cust_no",
    "SELECT COUNT(*) FROM cust c JOIN acct a ON c.jnt_fl = a.jnt_fl",
])
def test_a_correction_that_makes_a_join_compare_a_column_with_itself_is_not_made(bank, sql):
    assert correct_unknown_columns(sql, bank)[0] is None
