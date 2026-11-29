"""RC-10 (banking full run, 2026-11-22): 10 of 14 'unknown column' failures used a column that exists, but in another table of the
context, and three repair rounds told the model only 'Unknown column: ldgr_bal'. The repair message now says which tables hold the
column and which columns of the tables used have similar names, from the schema the user may see only."""
import sqlite3

import pytest

from core import db_connector
from core.sql_validator import FixableSQLError, validate_query


@pytest.fixture()
def bank(tmp_path):
    p = tmp_path / "b.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE acct (acct_id INTEGER PRIMARY KEY, opn_dt TEXT, arch_fl TEXT);
        CREATE TABLE acct_bal (acct_id INTEGER PRIMARY KEY, ldgr_bal REAL, chgoff_fl TEXT, chgoff_dt TEXT);
        CREATE TABLE salary_secret (emp_id INTEGER PRIMARY KEY, bonus_amt REAL);
    """)
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    yield db_connector.introspect_schema(eng)
    db_connector.dispose_engine(eng)


def _err(sql, schema, hint_schema):
    with pytest.raises(FixableSQLError) as ei:
        validate_query(sql, schema, hint_schema=hint_schema)
    return str(ei.value)


def test_the_hint_names_the_table_that_holds_the_column(bank):
    msg = _err("SELECT SUM(ldgr_bal) FROM acct", bank, bank)
    assert "it is a column of acct_bal" in msg and "join that table" in msg


def test_the_hint_lists_similar_columns_of_the_tables_used(bank):
    msg = _err("SELECT COUNT(*) FROM acct a JOIN acct_bal b ON a.acct_id = b.acct_id WHERE a.chgoff_fl = 'Y'", bank, bank)
    assert "it is a column of acct_bal" in msg and "qualify it" in msg and "acct_bal.chgoff_dt" in msg


def test_a_column_no_table_has_is_said_so(bank):
    assert "no table has a column named" in _err("SELECT trmnl_id FROM acct", bank, bank)


def test_no_hint_without_the_visible_schema(bank):
    msg = _err("SELECT SUM(ldgr_bal) FROM acct", bank, None)
    assert "column of" not in msg and "similar columns" not in msg


def test_hidden_tables_are_never_named(bank):
    import copy
    visible = copy.deepcopy(bank)
    visible.tables.pop("salary_secret")
    msg = _err("SELECT SUM(bonus_amt) FROM acct", bank, visible)
    assert "salary_secret" not in msg and "no table has a column named" in msg
