"""Security regression tests for the owner's decisions of 2026-11-14:
D1 - whether one person's masked value is recorded (IS NULL / IS NOT NULL / COUNT(col)) must not be revealed; totals over at least
     5 records (privacy_min_group_size) stay possible.
D2 - database-structure row counts respect the user's row-level filters.
Role clearance 'confidential': e-mail and phone are 'sensitive', hence masked."""
import sqlite3
from types import SimpleNamespace

import pytest

from config import Config
from core import catalog_answer, data_protection, db_connector, query_executor, text_to_sql
from core.rbac import Principal
from tests.conftest import FakeLLM, SessionStub, build_index

COUNTRIES = ["Brazil"] * 3 + ["Norway"] * 12 + ["Spain"] * 15          # Brazil is a group of 3 (< 5)


@pytest.fixture()
def crm(tmp_path):
    path = str(tmp_path / "crm.db")
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE Person (PersonId INTEGER PRIMARY KEY, Email TEXT, Phone TEXT, Country TEXT, City TEXT, Tier TEXT);
    CREATE TABLE Ticket (TicketId INTEGER PRIMARY KEY, PersonId INTEGER REFERENCES Person(PersonId), Channel TEXT);
    """)
    for i, country in enumerate(COUNTRIES, 1):
        c.execute("INSERT INTO Person VALUES (?,?,?,?,?,?)",
                  (i, None if i % 4 == 0 else f"p{i}@x.test", None if i % 3 == 0 else f"+1 555 {i:04d}", country, f"City{i}",
                   "gold" if i % 2 else "basic"))
    # person 7 has 9 tickets on the 'fax' channel, everyone else uses 'web': a filter on 'fax' singles out one person
    for _ in range(9):
        c.execute("INSERT INTO Ticket (PersonId, Channel) VALUES (7, 'fax')")
    for i in range(1, 31):
        c.execute("INSERT INTO Ticket (PersonId, Channel) VALUES (?, 'web')", (i,))
    c.commit()
    c.close()
    return path


def ctx(path, policies=(), settings=None):
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    p = Principal(user_id=1, tenant_id=1, roles=("analyst",), role_ids=(1,), permissions=frozenset({"query:detail"}),
                  clearance="confidential")
    return engine, schema, data_protection.ProtectionContext(p, list(policies), schema, settings or {})


def run(engine, pc, sql):
    r = pc.enforce(sql, "sqlite", engine=engine)
    return query_executor.execute_query(engine, r.sql, 5, 100)["rows"]


def refused(engine, pc, sql):
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce(sql, "sqlite", engine=engine)


# ------------------------------------------------------------------ D1: totals over enough records stay possible ---
def test_presence_totals_over_large_populations_are_allowed(crm):
    engine, _s, pc = ctx(crm)
    assert run(engine, pc, "SELECT COUNT(*) AS n FROM Person WHERE Email IS NULL") == [{"n": 7}]
    assert run(engine, pc, "SELECT COUNT(*) AS n FROM Person WHERE Email IS NOT NULL") == [{"n": 23}]
    assert run(engine, pc, "SELECT COUNT(Email) AS n, COUNT(DISTINCT Phone) AS m FROM Person") == [{"n": 23, "m": 20}]
    rows = run(engine, pc, "SELECT Country, COUNT(*) AS n FROM Person WHERE Email IS NULL AND Country <> 'Brazil' GROUP BY Country")
    assert {r["Country"]: r["n"] for r in rows} == {"Norway": 3, "Spain": 4}


# ------------------------------------------------------------------ D1: one person's presence is never revealed ---
@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) AS n FROM Person WHERE PersonId = 5 AND Email IS NULL",                    # key filter
    "SELECT COUNT(*) AS n FROM Person WHERE PersonId IN (5) AND Email IS NOT NULL",
    "SELECT COUNT(Email) AS n FROM Person WHERE PersonId = 5",                                   # per-person COUNT(col)
    "SELECT PersonId, COUNT(Email) AS n FROM Person GROUP BY PersonId",                          # one group per person
    "SELECT COUNT(*) AS n FROM Person WHERE City = 'City5' AND Email IS NULL",                   # near-unique column
    "SELECT COUNT(*) AS n FROM Person WHERE Country = 'Spain' AND PersonId <> 20 AND Email IS NULL",   # differencing
    "SELECT COUNT(*) AS n FROM Person WHERE Country = 'Brazil' AND Email IS NULL",               # group of 3 < 5
    "SELECT Country, COUNT(Email) AS n FROM Person GROUP BY Country",                           # Brazil group of 3
    "SELECT PersonId FROM Person WHERE Email IS NULL",                                           # lists the people
    "SELECT PersonId, CASE WHEN Email IS NULL THEN 'none' ELSE 'some' END AS e FROM Person",    # per-row presence
    "SELECT COUNT(*) AS n FROM Person WHERE PersonId IN (SELECT PersonId FROM Person WHERE Email IS NULL) AND PersonId = 4",
    "SELECT COUNT(*) AS n FROM Person WHERE Email IS NULL UNION ALL SELECT 1",                   # compound statement
])
def test_one_persons_presence_is_not_revealed(crm, sql):
    engine, _s, pc = ctx(crm)
    refused(engine, pc, sql)


def test_a_join_cannot_make_one_person_look_like_many(crm):
    # person 7 has 9 'fax' tickets: the joined rows are 9, but the population is one person
    engine, _s, pc = ctx(crm)
    refused(engine, pc, "SELECT COUNT(*) AS n FROM Person p JOIN Ticket t ON t.PersonId = p.PersonId "
                        "WHERE t.Channel = 'fax' AND p.Email IS NULL")


def test_presence_check_fails_closed_without_the_database(crm):
    _e, _s, pc = ctx(crm)
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce("SELECT COUNT(*) AS n FROM Person WHERE Email IS NULL", "sqlite")


def test_the_minimum_group_size_is_an_organisation_setting(crm):
    engine, _s, pc = ctx(crm, settings={"privacy_min_group_size": 40})
    refused(engine, pc, "SELECT COUNT(*) AS n FROM Person WHERE Email IS NULL")      # 30 people < 40


def test_row_filters_also_bound_the_presence_population(crm):
    pol = SimpleNamespace(table_name="Person", column_name=None, role_id=None, classification=None, action=None,
                          row_filter="Country = 'Brazil'")
    engine, _s, pc = ctx(crm, [pol])
    refused(engine, pc, "SELECT COUNT(*) AS n FROM Person WHERE Email IS NULL")      # the user sees 3 people


def test_the_pipeline_answers_a_population_question_and_refuses_a_personal_one(manager, crm, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, crm)
    _e, _s, pc = ctx(crm)
    ok = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many Person records have no Email?",
                                  history=[], manager=manager, narrate=False, protection=pc,
                                  llm=FakeLLM(lambda q, c: "SELECT COUNT(*) AS n FROM Person WHERE Email IS NULL"))
    assert ok.status == "ok" and ok.result["rows"] == [{"n": 7}]
    bad = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="Does Person 5 have an Email?",
                                   history=[], manager=manager, narrate=False, protection=pc,
                                   llm=FakeLLM(lambda q, c: "SELECT COUNT(*) AS n FROM Person WHERE PersonId = 5 AND Email IS NULL",
                                               repair_fn=lambda *a: "SELECT COUNT(*) AS n FROM Person WHERE PersonId = 5 AND Email IS NULL"))
    assert bad.status == "blocked" and "at least 5 records" in bad.error and bad.result is None


# ------------------------------------------------------------------ D2: structure row counts respect row filters ---
BRAZIL = SimpleNamespace(table_name="Person", column_name=None, role_id=None, classification=None, action=None,
                         row_filter="Country = 'Brazil'")


@pytest.mark.parametrize("kind", ["count_tables", "list_tables", "overview"])
def test_structure_row_counts_respect_row_filters(crm, kind):
    engine, schema, pc = ctx(crm, [BRAZIL])
    res = catalog_answer.answer(kind, "How many tables are there?", pc.visible_schema(), engine=engine, protection=pc)
    counts = {r["Table"]: r["Rows"] for r in res["rows"]}
    assert counts["Person"] == 3 and counts["Ticket"] == 39
    assert "30" not in res["narration"].replace("39", "")


def test_cached_catalog_counts_are_not_used_for_filtered_tables(crm):
    engine, schema, pc = ctx(crm, [BRAZIL])
    vis = pc.visible_schema()
    vis.tables["Person"] = {**vis.tables["Person"], "row_count": 30, "row_count_exact": True}   # the full-table count
    res = catalog_answer.answer("count_tables", "How many tables?", vis, engine=engine, protection=pc)
    assert {r["Table"]: r["Rows"] for r in res["rows"]}["Person"] == 3


def test_unfiltered_users_see_the_table_totals(crm):
    engine, _s, pc = ctx(crm)
    res = catalog_answer.answer("count_tables", "How many tables?", pc.visible_schema(), engine=engine, protection=pc)
    assert {r["Table"]: r["Rows"] for r in res["rows"]} == {"Person": 30, "Ticket": 39}


def test_filtered_counts_are_hidden_when_they_cannot_be_counted_under_the_filter(crm):
    _e, _schema, pc = ctx(crm, [BRAZIL])
    vis = pc.visible_schema()
    vis.tables["Person"] = {**vis.tables["Person"], "row_count": 30}
    res = catalog_answer.answer("count_tables", "How many tables?", vis, engine=None, protection=pc)
    assert {r["Table"]: r["Rows"] for r in res["rows"]}["Person"] is None


def test_the_pipeline_structure_answer_uses_the_filtered_count(manager, crm):
    engine, schema = build_index(manager, crm)
    _e, _s, pc = ctx(crm, [BRAZIL])
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many tables are in the database?",
                                   history=[], manager=manager, narrate=False, protection=pc, llm=FakeLLM())
    assert out.status == "ok" and {r["Table"]: r["Rows"] for r in out.result["rows"]}["Person"] == 3
