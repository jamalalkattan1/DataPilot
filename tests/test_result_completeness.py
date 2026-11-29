"""Root cause 2 - result completeness (core/result_completeness.py) and its use in the answer.

Three schemas built here: a vehicle fleet (declared foreign key), a sensor table with 1,500 readings, and course enrolments with no
foreign keys (the relationship is given as an inferred one). Expected values are computed from the data, not typed in."""
import sqlite3
from types import SimpleNamespace

import pytest

from config import Config
from core import data_protection, db_connector, narration_check, query_executor, result_completeness as rc, text_to_sql
from core.rbac import Principal
from core.sql_validator import validate_query
from tests.conftest import FakeLLM, SessionStub, build_index


@pytest.fixture()
def fleet(tmp_path):
    p = str(tmp_path / "fleet.db")
    c = sqlite3.connect(p)
    c.executescript("""
    CREATE TABLE Vehicle (VehicleId INTEGER PRIMARY KEY, Plate TEXT, Depot TEXT);
    CREATE TABLE Trip (TripId INTEGER PRIMARY KEY, VehicleId INTEGER REFERENCES Vehicle(VehicleId), Km REAL, Day TEXT);
    """)
    for v in range(1, 13):
        c.execute("INSERT INTO Vehicle VALUES (?,?,?)", (v, f"P-{v:03d}", "North" if v <= 6 else "South"))
    trips = [(v, 10.0 * v + k, f"2025-01-{k + 1:02d}") for v in range(1, 10) for k in range(v)]   # vehicles 10-12 never drove
    c.executemany("INSERT INTO Trip (VehicleId, Km, Day) VALUES (?,?,?)", trips)
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=p)
    return p, e, db_connector.introspect_schema(e)


@pytest.fixture()
def sensors(tmp_path):
    p = str(tmp_path / "sensors.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE Reading (ReadingId INTEGER PRIMARY KEY, Sensor TEXT, Value REAL)")
    c.executemany("INSERT INTO Reading (Sensor, Value) VALUES (?,?)", [(f"s{i % 5}", float(i % 97)) for i in range(1500)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=p)
    return p, e, db_connector.introspect_schema(e)


def run(engine, sql, question, schema=None, row_cap=500, relationships=None, protection=None):
    vq = validate_query(sql, schema=schema, dialect="sqlite", max_rows=row_cap) if schema is not None else None
    final = vq.sql if vq else sql
    if protection is not None:
        final = protection.enforce(final, "sqlite", engine=engine).sql
    res = query_executor.execute_query(engine, final, 15, row_cap)
    return res, rc.assess(engine, final, res, question, "sqlite", app_limit_added=bool(vq and vq.limit_added), row_cap=row_cap,
                          relationships=relationships, schema=schema, protection=protection)


def total(engine, sql):
    return engine.connect().exec_driver_sql(f"SELECT COUNT(*) FROM ({sql})").scalar()


# ------------------------------------------------------------------ complete / truncated / limited ---
def test_a_full_result_is_complete(sensors):
    _p, e, s = sensors
    res, a = run(e, "SELECT Sensor, COUNT(*) AS n FROM Reading GROUP BY Sensor", "How many readings per sensor?", s)
    assert a["state"] == "complete" and a["notes"] == [] and res["row_count"] == 5


def test_the_application_row_cap_is_reported_with_the_true_total(sensors):
    _p, e, s = sensors
    _res, a = run(e, "SELECT ReadingId, Value FROM Reading", "List all readings.", s)
    assert a["state"] == "truncated" and a["limit_source"] == "application" and a["total"] == 1500 and a["returned"] == 500


def test_a_limit_the_question_did_not_ask_for_is_detected(sensors):
    _p, e, s = sensors
    sql = "SELECT ReadingId, Value FROM Reading WHERE Sensor = 's1' LIMIT 100"
    _res, a = run(e, sql, "List the readings of sensor s1.", s)
    assert a["state"] == "truncated" and a["limit_source"] == "model"
    assert a["total"] == total(e, "SELECT * FROM Reading WHERE Sensor = 's1'") == 300 and "300" in a["notes"][0]


def test_a_requested_top_n_is_limited_not_truncated(sensors):
    _p, e, s = sensors
    _res, a = run(e, "SELECT ReadingId, Value FROM Reading ORDER BY Value DESC LIMIT 5", "Show the 5 highest readings.", s)
    assert a["state"] == "limited" and a["limit_source"] == "question" and a["ties"] is True   # value 96 occurs 15 times
    _res, a = run(e, "SELECT Sensor, SUM(Value) AS t FROM Reading GROUP BY Sensor ORDER BY t DESC LIMIT 2",
                  "Which two sensors have the largest totals?", s)
    assert a["state"] == "limited" and a["ties"] is False and a["notes"] == []


def test_number_words_and_superlatives_count_as_requested(fleet):
    _p, e, s = fleet
    _r, a = run(e, "SELECT VehicleId, SUM(Km) AS km FROM Trip GROUP BY VehicleId ORDER BY km DESC LIMIT 3",
                "Which three vehicles drove the most?", s)
    assert a["limit_source"] == "question" and a["state"] == "limited"
    _r, a = run(e, "SELECT VehicleId, SUM(Km) AS km FROM Trip GROUP BY VehicleId ORDER BY km DESC LIMIT 1",
                "Which vehicle drove the longest distance?", s)
    assert a["limit_source"] == "question" and a["state"] == "limited"


def test_a_ranking_without_a_number_is_disclosed_as_a_ranking(fleet):
    _p, e, s = fleet
    _r, a = run(e, "SELECT VehicleId, SUM(Km) AS km FROM Trip GROUP BY VehicleId ORDER BY km DESC LIMIT 4",
                "Which vehicles drove the most?", s)
    assert a["state"] == "limited" and a["limit_source"] == "model_ranking" and "top 4 of 9" in a["notes"][0]


def test_a_limit_that_is_not_reached_means_complete(fleet):
    _p, e, s = fleet
    _r, a = run(e, "SELECT VehicleId FROM Vehicle LIMIT 50", "List the vehicles.", s)
    assert a["state"] == "complete" and a["notes"] == []


def test_a_page_is_never_presented_as_the_whole_result(sensors):
    _p, e, s = sensors
    _r, a = run(e, "SELECT ReadingId FROM Reading ORDER BY ReadingId LIMIT 10 OFFSET 20", "List readings.", s)
    assert a["state"] == "truncated" and any("one page" in n for n in a["notes"])
    _r, a = run(e, "SELECT ReadingId FROM Reading ORDER BY ReadingId LIMIT 10 OFFSET 20", "Show the next page of 10 readings.", s)
    assert a["state"] == "limited" and any("one page" in n for n in a["notes"])


def test_an_aggregate_over_a_limited_subset_is_not_verified(sensors):
    _p, e, s = sensors
    _r, a = run(e, "SELECT AVG(Value) AS a FROM (SELECT Value FROM Reading LIMIT 10)", "What is the average reading?", s)
    assert a["state"] == "unverified" and "limited subset" in a["notes"][0]


def test_a_failed_count_leaves_completeness_unverified(sensors, monkeypatch):
    _p, e, s = sensors
    monkeypatch.setattr(rc, "_count", lambda *a, **k: None)
    _r, a = run(e, "SELECT ReadingId FROM Reading WHERE Sensor = 's2' LIMIT 100", "List the readings of sensor s2.", s)
    assert a["state"] == "unverified" and "could not be checked" in a["notes"][0]


def test_sql_server_top_is_read_as_a_limit():
    import sqlglot
    tree = sqlglot.parse_one("SELECT TOP 5 a FROM t ORDER BY a DESC", read="tsql")
    assert rc._limit_value(tree) == 5


# ------------------------------------------------------------------ missing groups ---
def _fk(schema):
    return text_to_sql._known_relationships(schema, [], [])


def test_groups_missing_from_a_per_group_count_are_reported(fleet):
    _p, e, s = fleet
    _r, a = run(e, "SELECT VehicleId, COUNT(*) AS trips FROM Trip GROUP BY VehicleId", "How many trips did each vehicle make?", s,
                relationships=_fk(s))
    assert a["state"] == "incomplete_groups" and a["missing_groups"]["missing"] == 3 and a["missing_groups"]["parents"] == 12


def test_no_missing_groups_when_the_parent_is_in_the_query_or_the_result_is_filtered(fleet):
    _p, e, s = fleet
    _r, a = run(e, "SELECT v.VehicleId, COUNT(t.TripId) AS trips FROM Vehicle v LEFT JOIN Trip t ON t.VehicleId = v.VehicleId "
                   "GROUP BY v.VehicleId", "How many trips did each vehicle make?", s, relationships=_fk(s))
    assert a["state"] == "complete"
    _r, a = run(e, "SELECT VehicleId, COUNT(*) AS trips FROM Trip WHERE Km > 50 GROUP BY VehicleId", "Trips over 50 km per vehicle?",
                s, relationships=_fk(s))
    assert a["missing_groups"] is None


def test_missing_groups_use_inferred_relationships_when_no_key_is_declared(tmp_path):
    p = str(tmp_path / "school.db")
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE course (code TEXT PRIMARY KEY, title TEXT); CREATE TABLE enrol (student TEXT, course_code TEXT);")
    c.executemany("INSERT INTO course VALUES (?,?)", [(f"C{i}", f"Course {i}") for i in range(8)])
    c.executemany("INSERT INTO enrol VALUES (?,?)", [(f"st{j}", f"C{j % 5}") for j in range(40)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=p)
    s = db_connector.introspect_schema(e)
    rel = [{"child_table": "enrol", "child_column": "course_code", "parent_table": "course", "parent_column": "code"}]
    _r, a = run(e, "SELECT course_code, COUNT(*) AS n FROM enrol GROUP BY course_code", "How many students in each course?", s,
                relationships=rel)
    assert a["missing_groups"]["missing"] == 3 and a["missing_groups"]["parents"] == 8


def test_row_filters_apply_to_every_completeness_count(fleet):
    _p, e, s = fleet
    north = SimpleNamespace(table_name="Vehicle", column_name=None, role_id=None, classification=None, action=None,
                            row_filter="Depot = 'North'")
    p = Principal(user_id=1, tenant_id=1, roles=("a",), permissions=frozenset({"query:detail"}), clearance="restricted")
    pc = data_protection.ProtectionContext(p, [north], s, {})
    _r, a = run(e, "SELECT VehicleId, COUNT(*) AS trips FROM Trip GROUP BY VehicleId", "How many trips did each vehicle make?", s,
                relationships=_fk(s), protection=pc)
    # only the 6 North vehicles are visible, and all of them have trips: no parent outside the filter is counted
    assert a["missing_groups"] is None
    _r, a = run(e, "SELECT VehicleId FROM Vehicle LIMIT 2", "List vehicles.", s, protection=pc)
    assert a["total"] == 6


# ------------------------------------------------------------------ answer claims ---
def test_a_cut_off_result_presented_as_the_total_is_a_problem():
    rows = [{"Id": i} for i in range(500)]
    comp = {"state": "truncated", "total": 3503, "returned": 500}
    assert narration_check.problems("There are 500 tracks in the result.", "q", ["Id"], rows, 500, completeness=comp)
    assert not narration_check.problems("There are 3,503 tracks in total; the first 500 are shown.", "q", ["Id"], rows, 500,
                                        total_rows=3503, completeness=comp)


def test_distinct_counts_of_the_rows_shown_are_not_facts_about_all_records():
    rows = [{"Album": f"A{i % 40}", "Track": f"T{i}"} for i in range(500)]
    comp = {"state": "truncated", "total": 3503, "returned": 500}
    found = narration_check.problems("The 3,503 tracks span 40 distinct albums.", "q", ["Album", "Track"], rows, 500,
                                     total_rows=3503, completeness=comp)
    assert any("rows shown only" in f for f in found)


def test_each_with_a_number_word_must_hold_for_every_row():
    rows = [{"Customer": i, "Invoices": 7} for i in range(58)] + [{"Customer": 58, "Invoices": 6}]
    assert any("every row" in f for f in narration_check.problems("Each customer has exactly seven invoices.", "q",
                                                                    ["Customer", "Invoices"], rows, 59))
    assert not narration_check.problems("Customers have six or seven invoices.", "q", ["Customer", "Invoices"], rows, 59)


# ------------------------------------------------------------------ end to end ---
def test_pipeline_discloses_a_limit_the_question_did_not_ask_for(manager, sensors, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    path, _e, _s = sensors
    engine, schema = build_index(manager, path)
    llm = FakeLLM(lambda q, c: "SELECT ReadingId, Value FROM Reading WHERE Sensor = 's3' LIMIT 100")
    said = []
    llm.generate_narration = lambda *a, **k: said.append(k) or "There are 100 readings for sensor s3."
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="List the readings of sensor s3.",
                                   history=[], manager=manager, llm=llm)
    comp = out.result["completeness"]
    assert out.status == "ok" and comp["state"] == "truncated" and out.result["total_rows"] == 300 and out.result["truncated"]
    assert said and said[0].get("completeness_notes") and said[0].get("total_rows") == 300
    assert "300" in out.narration and any("300 records match" in w for w in out.warnings)


def test_pipeline_states_missing_groups(manager, fleet, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    path, _e, _s = fleet
    engine, schema = build_index(manager, path)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many trips did each vehicle make?",
                                   history=[], manager=manager, narrate=False,
                                   llm=FakeLLM(lambda q, c: "SELECT VehicleId, COUNT(*) AS trips FROM Trip GROUP BY VehicleId"))
    assert out.result["completeness"]["state"] == "incomplete_groups"
    assert "3 of 12" in out.narration and any("3 of 12" in w for w in out.warnings)


def test_pipeline_complete_result_gets_no_note(manager, fleet, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    path, _e, _s = fleet
    engine, schema = build_index(manager, path)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many vehicles are there?",
                                   history=[], manager=manager, narrate=False,
                                   llm=FakeLLM(lambda q, c: "SELECT COUNT(*) AS n FROM Vehicle"))
    assert out.result["completeness"]["state"] == "complete" and "Note:" not in (out.narration or "")
