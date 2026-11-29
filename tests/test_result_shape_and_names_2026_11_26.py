"""RC-21..RC-25 (RC-20 full run, 2026-11-26): fan-out rewrite keeps restrictions; no self-join from a column correction (in
test_unknown_column_correction); a name written in the question's words is looked up; 'how many' over groups counts the groups;
'which X ... the most' returns the top row."""
import sqlite3

import pytest

from core import db_connector, sql_semantics_check as chk


@pytest.fixture()
def org(tmp_path):
    p = tmp_path / "o.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE brn (brn_cd TEXT PRIMARY KEY, brn_nm TEXT);"
                      "CREATE TABLE emp (emp_no INTEGER PRIMARY KEY, brn_cd TEXT);")
    con.executemany("INSERT INTO brn VALUES (?,?)", [(f"B{i:02d}", f"Town {i} Branch") for i in range(40)] +
                    [("CC", "Cards Center - Operations"), ("HO", "Head Office - Main")])
    con.executemany("INSERT INTO emp VALUES (?,?)", [(i, ("CC", "HO", "B01")[i % 3]) for i in range(90)])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    yield eng, db_connector.introspect_schema(eng)
    db_connector.dispose_engine(eng)


def test_a_name_in_the_questions_words_is_looked_up(org):
    eng, sch = org
    f = chk.absent_value_findings("SELECT COUNT(*) FROM emp e JOIN brn b ON b.brn_cd = e.brn_cd WHERE b.brn_nm = 'Cards Center operations branch'", sch, eng)
    assert len(f) == 1 and "'Cards Center - Operations'" in f[0]


@pytest.mark.parametrize("lit", ["Cards Center - Operations", "Moon Base", "Branch"])
def test_stored_or_unclear_names_are_not_reported(org, lit):
    eng, sch = org
    assert chk.absent_value_findings(f"SELECT COUNT(*) FROM brn WHERE brn_nm = '{lit}'", sch, eng) == []


def test_how_many_over_groups_counts_the_groups():
    sql = "SELECT emp_no, COUNT(*) FROM asgn GROUP BY emp_no HAVING COUNT(*) > 2"
    out = chk.count_grouped_rows(sql, "How many employees have had more than two assignments?")
    assert out.upper().startswith("SELECT COUNT(*)") and "HAVING" in out.upper()


@pytest.mark.parametrize("q", ["How many employees are there in each branch?", "How many cards per type?",
                               "Show how many accounts each customer holds", "What is the number of employees?"])
def test_breakdowns_are_not_counted(q):
    sql = "SELECT brn_cd, COUNT(*) FROM emp GROUP BY brn_cd"
    assert chk.count_grouped_rows(sql, q) == sql


def test_which_one_with_a_superlative_returns_the_top_row():
    sql = "SELECT u.dsc FROM unit u JOIN q ON q.unit_id = u.id GROUP BY u.dsc ORDER BY COUNT(*) DESC LIMIT 100000"
    out = chk.limit_single_superlative(sql, "Which unit owns the most queues?", None, 100000)
    assert out.upper().endswith("LIMIT 1")


@pytest.mark.parametrize("q", ["Which 3 merchants had the most declines?", "Which employees sold the most? If tied, list all.",
                               "Which units own the most queues?", "What are the busiest branches by most visits?",
                               "Which unit owns queues?"])
def test_several_rows_or_no_superlative_are_unchanged(q):
    sql = "SELECT u.dsc FROM unit u JOIN q ON q.unit_id = u.id GROUP BY u.dsc ORDER BY COUNT(*) DESC LIMIT 100000"
    assert chk.limit_single_superlative(sql, q, None, 100000) == sql


def test_a_model_limit_is_kept():
    sql = "SELECT dsc FROM unit ORDER BY n DESC LIMIT 5"
    assert chk.limit_single_superlative(sql, "Which unit has the most?", None, 100000) == sql


@pytest.mark.parametrize("q, plural", [
    ("Which organisational unit owns the most work queues?", False),   # RC-26: 'owns' is the verb
    ("Which branch holds the most deposit accounts?", False),
    ("Which sales employees brought in the most card applications?", True),
    ("Which card products have the most cards?", True),
    ("Which customers placed the most orders?", True),
])
def test_a_verb_ending_in_s_is_not_a_plural_subject(q, plural):
    from core import query_grain
    assert query_grain.plural_ranking(q) is plural
