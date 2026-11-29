"""Query grain and unit analysis (core/query_grain.py): invariants I1-I6, the deterministic rewrites, the must-not-fire cases and
the fail-closed pipeline behaviour. Every database is built in the test (generic project/staff/timesheet schema)."""
import random
import sqlite3

import pytest

from config import Config
from core import db_connector, query_grain as G, text_to_sql
from tests.conftest import FakeLLM, SessionStub, build_index


@pytest.fixture()
def org(tmp_path):
    rnd = random.Random(4)
    p = str(tmp_path / "org.db")
    c = sqlite3.connect(p)
    c.executescript("""
    CREATE TABLE department (dept_id INTEGER PRIMARY KEY, dept_name TEXT);
    CREATE TABLE staff (staff_id INTEGER PRIMARY KEY, dept_id INTEGER REFERENCES department(dept_id), full_name TEXT,
                        mentor_id INTEGER REFERENCES staff(staff_id), unit_price REAL, hourly_price REAL, hired_on TEXT);
    CREATE TABLE skill (skill_id INTEGER PRIMARY KEY, skill_name TEXT UNIQUE);
    CREATE TABLE staff_skill (staff_id INTEGER REFERENCES staff(staff_id), skill_id INTEGER REFERENCES skill(skill_id), level INTEGER,
                              PRIMARY KEY (staff_id, skill_id));
    CREATE TABLE device (device_id INTEGER PRIMARY KEY, device_name TEXT);
    CREATE TABLE timesheet (ts_id INTEGER PRIMARY KEY, staff_id INTEGER REFERENCES staff(staff_id),
                            device_id INTEGER REFERENCES device(device_id), work_date TEXT, hours REAL, upload_bytes INTEGER);
    """)
    c.executemany("INSERT INTO department VALUES (?,?)", [(i, f"dept {i}") for i in range(1, 6)])
    c.executemany("INSERT INTO staff VALUES (?,?,?,?,?,?,?)", [(i, (i % 4) + 1, f"person {i}", (i // 3) or None, 2.0 + i, 20.0 + i, f"2020-01-{(i % 28) + 1:02d}")
                                                              for i in range(1, 41)])
    c.executemany("INSERT INTO skill VALUES (?,?)", [(i, f"skill {i}") for i in range(1, 6)])
    c.executemany("INSERT INTO staff_skill VALUES (?,?,?)", [(s, k, rnd.randint(1, 5)) for s in range(1, 41) for k in range(1, 6) if (s + k) % 2])
    c.executemany("INSERT INTO device VALUES (?,?)", [(i, f"device {i}") for i in range(1, 5)])
    rows = []
    for i in range(1, 801):
        rows.append((i, rnd.randint(1, 40), rnd.randint(1, 3), f"2024-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}",
                     round(rnd.uniform(1, 8), 1), rnd.randint(100, 9000)))
    c.executemany("INSERT INTO timesheet VALUES (?,?,?,?,?,?)", rows)   # device 4 never used
    c.commit()
    c.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    return p, eng, db_connector.introspect_schema(eng)


def F(sql, q, org_):
    _p, eng, schema = org_
    return G.findings(sql, q, schema, eng, "sqlite")


# ------------------------------------------------------------------------------------------------------------ I1
def test_i1_count_of_the_counted_entity_over_a_fanout_is_rewritten_to_distinct(org):
    _p, eng, schema = org
    sql = ("SELECT d.dept_name, COUNT(s.staff_id) AS staff_count FROM department d JOIN staff s ON s.dept_id = d.dept_id "
           "JOIN timesheet t ON t.staff_id = s.staff_id GROUP BY d.dept_name")
    q = "How many staff work in each department?"
    out = G.rewrite_entity_counts(sql, q, schema, eng, "sqlite")
    assert "COUNT(DISTINCT s.staff_id)" in out
    assert F(out, q, org) == []


def test_i1_non_key_count_over_a_fanout_is_a_finding_confirmed_by_the_data(org):
    sql = ("SELECT d.dept_name, COUNT(s.full_name) FROM department d JOIN staff s ON s.dept_id = d.dept_id "
           "JOIN timesheet t ON t.staff_id = s.staff_id GROUP BY d.dept_name")
    f = F(sql, "How many staff work in each department?", org)
    assert f and f[0].startswith("Fan-out: staff rows are repeated by the join to timesheet")


def test_i1_must_not_fire_when_counting_the_child_rows_or_when_filters_leave_one_row(org):
    assert F("SELECT s.full_name, COUNT(t.ts_id) FROM staff s JOIN timesheet t ON t.staff_id = s.staff_id GROUP BY s.staff_id",
             "How many timesheets does each staff member have?", org) == []
    # composite key fixed by a filter on a unique column: one staff_skill row per staff member, no fan-out in effect
    assert F("SELECT COUNT(s.full_name) FROM staff s JOIN staff_skill ss ON ss.staff_id = s.staff_id JOIN skill k "
             "ON k.skill_id = ss.skill_id WHERE k.skill_name = 'skill 2'", "How many staff have skill 2?", org) == []
    # the question does not count staff: not this invariant's business
    assert F("SELECT d.dept_name, COUNT(s.full_name) FROM department d JOIN staff s ON s.dept_id = d.dept_id JOIN timesheet t "
             "ON t.staff_id = s.staff_id GROUP BY d.dept_name", "Show timesheet rows per department", org) == []


# ------------------------------------------------------------------------------------------------------------ I2
def test_i2_count_per_group_of_one_row_is_a_finding(org):
    sql = ("SELECT staff_id, COUNT(staff_id) AS n FROM staff WHERE staff_id IN (SELECT mentor_id FROM staff) "
           "GROUP BY staff_id ORDER BY n DESC LIMIT 1")
    f = F(sql, "Who mentors the most people?", org)
    assert any("is 1 in every group" in x for x in f)


def test_i2_must_not_fire_when_a_join_supplies_the_counted_rows(org):
    assert F("SELECT m.staff_id, COUNT(s.staff_id) FROM staff m LEFT JOIN staff s ON s.mentor_id = m.staff_id GROUP BY m.staff_id",
             "How many people does each staff member mentor?", org) == []


# ------------------------------------------------------------------------------------------------------------ I3
def test_i3_repeated_entity_rows_are_confirmed_on_the_result(org):
    _p, eng, schema = org
    sql = ("SELECT d.device_name FROM device d LEFT JOIN timesheet t ON t.device_id = d.device_id "
           "LEFT JOIN staff s ON s.staff_id = t.staff_id WHERE s.hired_on IS NULL OR s.hired_on > '2020-01-10'")
    rows = [dict(zip(["device_name"], r)) for r in sqlite3.connect(org[0]).execute(sql).fetchall()]
    f = G.result_findings(sql, rows, "Which devices were never used by early hires?", schema, eng, "sqlite")
    assert f and "NOT EXISTS" in f[0] and "repeats each device" in f[0]


def test_i3_must_not_fire_for_distinct_not_exists_or_multi_table_listings(org):
    _p, eng, schema = org
    con = sqlite3.connect(org[0])
    for sql, cols in [
        ("SELECT DISTINCT d.device_name FROM device d JOIN timesheet t ON t.device_id = d.device_id", ["device_name"]),
        ("SELECT d.device_name FROM device d WHERE NOT EXISTS (SELECT 1 FROM timesheet t WHERE t.device_id = d.device_id)", ["device_name"]),
        ("SELECT t.ts_id, s.full_name FROM timesheet t JOIN staff s ON s.staff_id = t.staff_id", ["ts_id", "full_name"]),
    ]:
        rows = [dict(zip(cols, r)) for r in con.execute(sql).fetchall()]
        assert G.result_findings(sql, rows, "Which devices ...", schema, eng, "sqlite") == [], sql


# ------------------------------------------------------------------------------------------------------------ I4
@pytest.mark.parametrize("q,plural", [
    ("Which departments have the most staff?", True),
    ("Which devices record the highest hours?", True),
    ("Which department has the most staff?", False),
    ("What is the most common skill?", False),
    ("Which 3 departments have the most staff?", False),
    ("Which staff member's timesheets show the most hours?", False),
    ("Show the department with the highest hours", False),
])
def test_i4_plural_ranking_reading(q, plural):
    assert G.plural_ranking(q) is plural


def test_i4_plural_ranking_cut_to_one_row_is_rewritten_and_singular_is_kept():
    sql = "SELECT dept_id, COUNT(*) n FROM staff GROUP BY dept_id ORDER BY n DESC LIMIT 1"
    assert "LIMIT" not in G.rewrite_plural_ranking(sql, "Which departments have the most staff?", "sqlite").upper()
    assert G.rewrite_plural_ranking(sql, "Which department has the most staff?", "sqlite") == sql


# ------------------------------------------------------------------------------------------------------------ I5
def test_i5_invalid_units_and_measure_mismatch(org):
    assert any("do not form a meaningful measure" in x for x in
               F("SELECT s.full_name, SUM(s.unit_price * t.upload_bytes) FROM staff s JOIN timesheet t ON t.staff_id = s.staff_id "
                 "GROUP BY s.staff_id", "What did each person earn?", org))
    assert any("do not form a meaningful measure" in x for x in F("SELECT dept_id, SUM(staff_id) FROM staff GROUP BY dept_id",
                                                                  "Total per department", org))


def test_i5_must_not_fire_for_money_times_quantity_or_money_times_money(org):
    assert F("SELECT s.staff_id, SUM(s.hourly_price * t.hours) FROM staff s JOIN timesheet t ON t.staff_id = s.staff_id "
             "GROUP BY s.staff_id", "What did each person earn?", org) == []
    assert G.unit(G._parse("SUM(a.amount * a.fx_rate)", "sqlite"), {}, type("S", (), {"tables": {}})()) is None


# ------------------------------------------------------------------------------------------------------------ I6
def test_i6_wrong_explicit_date_unit_and_correct_units(org):
    q = "What were the total hours in each quarter of 2024?"
    f = F("SELECT strftime('%Y-%m', work_date) AS m, SUM(hours) FROM timesheet GROUP BY m", q, org)
    assert f and "per quarter" in f[0] and "groups by month" in f[0]
    assert F("SELECT (CAST(strftime('%m', work_date) AS INTEGER) + 2) / 3 AS qtr, SUM(hours) FROM timesheet GROUP BY qtr", q, org) == []
    assert F("SELECT strftime('%Y-%m', work_date) AS m, SUM(hours) FROM timesheet GROUP BY m", "Total hours per month", org) == []
    assert F("SELECT strftime('%Y', work_date), SUM(hours) FROM timesheet GROUP BY 1", "Total hours per year", org) == []


# ------------------------------------------------------------------------------------------------------------ pipeline
def test_pipeline_fails_closed_when_no_repair_removes_a_certain_finding(org, manager):
    p, _eng, _schema = org
    engine, schema = build_index(manager, p)
    bad = "SELECT strftime('%Y-%m', work_date) AS m, SUM(hours) AS h FROM timesheet GROUP BY m"
    llm = FakeLLM(lambda q, c: bad, repair_fn=lambda q, c, failed, err: bad)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="What were the total hours in each quarter of 2024?",
                                   history=[], manager=manager, llm=llm, narrate=False)
    assert out.status == "blocked" and out.error.startswith(text_to_sql.CERTAIN_FAILURE_PREFIX)
    assert out.result is None and "repair" in llm.calls


def test_pipeline_accepts_the_repair_that_removes_the_finding(org, manager):
    p, _eng, _schema = org
    engine, schema = build_index(manager, p)
    bad = "SELECT strftime('%Y-%m', work_date) AS m, SUM(hours) AS h FROM timesheet GROUP BY m"
    good = "SELECT (CAST(strftime('%m', work_date) AS INTEGER) + 2) / 3 AS qtr, SUM(hours) AS h FROM timesheet GROUP BY qtr"
    llm = FakeLLM(lambda q, c: bad, repair_fn=lambda q, c, failed, err: good)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="What were the total hours in each quarter of 2024?",
                                   history=[], manager=manager, llm=llm, narrate=False)
    assert out.status == "ok" and out.result["row_count"] == 4


def test_checks_are_off_with_semantic_checks_off(org, monkeypatch, manager):
    p, _eng, _schema = org
    engine, schema = build_index(manager, p)
    monkeypatch.setattr(Config, "SQL_SEMANTIC_CHECKS", False)
    bad = "SELECT strftime('%Y-%m', work_date) AS m, SUM(hours) AS h FROM timesheet GROUP BY m"
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="What were the total hours in each quarter of 2024?",
                                   history=[], manager=manager, llm=FakeLLM(lambda q, c: bad), narrate=False)
    assert out.status == "ok"


def test_i2_must_not_fire_when_a_grouping_column_is_only_unique_in_todays_data(tmp_path):
    p = str(tmp_path / "c.db")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE client (client_id INTEGER PRIMARY KEY, country TEXT)")
    con.executemany("INSERT INTO client VALUES (?,?)", [(1, "A"), (2, "B"), (3, "C")])   # one client per country, by chance
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    schema = db_connector.introspect_schema(eng)
    assert G.findings("SELECT country, COUNT(*) AS n FROM client GROUP BY country ORDER BY n DESC", "How many clients per country?",
                      schema, eng, "sqlite") == []
