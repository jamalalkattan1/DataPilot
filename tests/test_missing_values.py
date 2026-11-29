"""Root cause 1 - NULL versus empty text (core/sql_missing_values.py).

A missing-value test in generated SQL must match how the column actually stores missing values. The schema below is built here (a
support-desk table); expected counts are computed from the data itself, never typed in from a benchmark."""
import sqlite3

import pytest
import sqlglot

from config import Config
from core import data_protection, db_connector, query_executor, sql_missing_values, text_to_sql
from core.rbac import Principal
from tests.conftest import FakeLLM, SessionStub, build_index

N = 20


def _value(i):
    return {
        "Team": None if i % 5 == 0 else "blue",                         # missing stored as NULL only
        "Nickname": "" if i % 4 == 0 else f"n{i}",                      # missing stored as empty text only
        "Notes": None if i % 6 == 0 else ("" if i % 7 == 0 else "ok"),  # both
        "Region": f"r{i % 3}",                                          # never missing
        "Email": None if i % 3 == 0 else f"a{i}@x.test",                # masked for the role below; NULL only
        "Phone": None if i % 6 == 0 else ("  " if i % 7 == 0 else f"+1 {i}"),   # masked; NULL and blank text
        "Score": None if i % 2 == 0 else i,                             # not a text column
    }


@pytest.fixture()
def desk(tmp_path):
    sql_missing_values._cache.clear()
    path = str(tmp_path / "desk.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE Agent (AgentId INTEGER PRIMARY KEY, Team TEXT, Nickname TEXT, Notes TEXT, Region TEXT, Email TEXT, "
              "Phone TEXT, Score INTEGER)")
    for i in range(1, N + 1):
        v = _value(i)
        c.execute("INSERT INTO Agent VALUES (?,?,?,?,?,?,?,?)", (i, v["Team"], v["Nickname"], v["Notes"], v["Region"], v["Email"],
                                                                  v["Phone"], v["Score"]))
    c.commit()
    c.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return path, engine, db_connector.introspect_schema(engine)


def truth(column, kind):
    vals = [_value(i)[column] for i in range(1, N + 1)]
    missing = [v is None or (isinstance(v, str) and v.strip() == "") for v in vals]
    return sum(missing) if kind == "missing" else len(vals) - sum(missing)


def count(engine, sql):
    return query_executor.execute_query(engine, sql, 5, 5)["rows"][0]["n"]


def rewritten(engine, schema, where, protected=None):
    sql, notes = sql_missing_values.rewrite(f"SELECT COUNT(*) AS n FROM Agent WHERE {where}", schema, engine, "sqlite",
                                            protected=protected)
    return sql, notes


# ------------------------------------------------------------------ "has no X recorded" ---
@pytest.mark.parametrize("column", ["Team", "Nickname", "Notes"])
@pytest.mark.parametrize("test", ["{c} = ''", "{c} IS NULL", "TRIM({c}) = ''"])
def test_every_missing_value_test_counts_all_missing_records(desk, column, test):
    _p, engine, schema = desk
    sql, _notes = rewritten(engine, schema, test.format(c=column))
    assert count(engine, sql) == truth(column, "missing"), sql


@pytest.mark.parametrize("column", ["Team", "Nickname", "Notes"])
@pytest.mark.parametrize("test", ["{c} IS NOT NULL", "{c} <> ''", "{c} != ''"])
def test_every_has_a_value_test_counts_only_records_with_a_value(desk, column, test):
    _p, engine, schema = desk
    sql, _notes = rewritten(engine, schema, test.format(c=column))
    assert count(engine, sql) == truth(column, "present"), sql


def test_the_rewrite_matches_how_each_column_stores_missing_values(desk):
    _p, engine, schema = desk
    sql, notes = rewritten(engine, schema, "Team = ''")                 # NULL only
    assert "Team IS NULL" in sql and "= ''" not in sql and any("NULL" in n for n in notes)
    sql, notes = rewritten(engine, schema, "Nickname = ''")             # empty text only: already right
    assert sql.endswith("Nickname = ''") and notes == []
    sql, notes = rewritten(engine, schema, "Notes = ''")                # both
    assert "Notes IS NULL OR Notes = ''" in sql and notes
    sql, notes = rewritten(engine, schema, "Team IS NULL")              # NULL only: already right
    assert sql.endswith("Team IS NULL") and notes == []
    sql, _notes = rewritten(engine, schema, "Nickname IS NULL")         # empty text only: widened
    assert "TRIM(Nickname) = ''" in sql


def test_columns_that_are_never_missing_and_non_text_columns_are_left_alone(desk):
    _p, engine, schema = desk
    for where in ("Region IS NULL", "Score IS NULL", "Score IS NOT NULL", "Region = 'r1'", "Team = 'blue'"):
        sql, notes = rewritten(engine, schema, where)
        assert sql == f"SELECT COUNT(*) AS n FROM Agent WHERE {where}" and notes == [], where


def test_empty_text_test_on_a_column_with_nothing_missing_selects_the_same_records(desk):
    # Region has no NULL and no empty text: "Region = ''" becomes the equivalent presence test (same 0 records, no note)
    _p, engine, schema = desk
    before = count(engine, "SELECT COUNT(*) AS n FROM Agent WHERE Region = ''")
    sql, notes = rewritten(engine, schema, "Region = ''")
    assert sql.endswith("Region IS NULL") and notes == [] and count(engine, sql) == before == 0


def test_ordinary_text_comparisons_are_unchanged(desk):
    _p, engine, schema = desk
    for where in ("Notes = 'ok'", "Notes LIKE 'o%'", "Nickname IN ('n1', 'n2')", "Notes <> 'ok'"):
        assert rewritten(engine, schema, where) == (f"SELECT COUNT(*) AS n FROM Agent WHERE {where}", [])


def test_joined_and_aliased_columns_are_resolved(tmp_path, desk):
    path, engine, schema = desk
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE Ticket (TicketId INTEGER PRIMARY KEY, AgentId INTEGER REFERENCES Agent(AgentId), Topic TEXT)")
    c.executemany("INSERT INTO Ticket (AgentId, Topic) VALUES (?, ?)", [(i, "x") for i in range(1, N + 1)])
    c.commit()
    c.close()
    schema = db_connector.introspect_schema(engine)
    sql, _n = sql_missing_values.rewrite("SELECT COUNT(*) AS n FROM Ticket t JOIN Agent a ON a.AgentId = t.AgentId "
                                         "WHERE a.Team = ''", schema, engine, "sqlite")
    assert "a.Team IS NULL" in sql and count(engine, sql) == truth("Team", "missing")


# ------------------------------------------------------------------ masked (protected) columns ---
def _role(schema):
    p = Principal(user_id=1, tenant_id=1, roles=("analyst",), permissions=frozenset({"query:detail"}), clearance="confidential")
    return data_protection.ProtectionContext(p, [], schema, {})


def test_no_value_comparison_is_added_to_a_masked_column(desk):
    _p, engine, schema = desk
    pc = _role(schema)

    def protected(t, c):
        return pc.resolver.decide(t, c).action != "allow"
    assert protected("Agent", "Phone") and protected("Agent", "Email") and not protected("Agent", "Notes")
    sql, notes = rewritten(engine, schema, "Phone IS NULL", protected)   # blank texts exist, but Phone is masked
    assert sql.endswith("Phone IS NULL") and "TRIM" not in sql and any("cannot be compared" in n for n in notes)
    sql, _n = rewritten(engine, schema, "Phone IS NOT NULL", protected)
    assert sql.endswith("NOT Phone IS NULL") or sql.endswith("Phone IS NOT NULL")


def test_masked_column_with_nothing_missing_is_answered_as_a_presence_count(desk, tmp_path):
    # a masked column that holds no NULL and no empty text: "= ''" becomes a presence test (governed by D1), not a refused comparison
    path, engine, schema = desk
    c = sqlite3.connect(path)
    c.execute("UPDATE Agent SET Email = 'x' || AgentId || '@x.test' WHERE Email IS NULL")
    c.commit()
    c.close()
    sql_missing_values._cache.clear()
    pc = _role(schema)
    sql, _n = rewritten(engine, schema, "Email = ''", lambda t, col: pc.resolver.decide(t, col).action != "allow")
    assert "Email IS NULL" in sql
    assert count(engine, pc.enforce(sql, "sqlite", engine=engine).sql) == 0


def test_masked_column_policy_decisions_are_unchanged_by_the_rewrite(desk):
    """Every rewritten query gets exactly the same policy decision as a hand-written query of the same shape."""
    _p, engine, schema = desk
    pc = _role(schema)

    def protected(t, c):
        return pc.resolver.decide(t, c).action != "allow"
    # Email (NULL only): "= ''" becomes a presence test, which D1 allows over 20 records
    sql, _n = rewritten(engine, schema, "Email = ''", protected)
    assert "Email IS NULL" in sql and "''" not in sql
    r = pc.enforce(sql, "sqlite", engine=engine)
    assert count(engine, r.sql) == truth("Email", "missing")
    # Phone (NULL + blank): the rewrite keeps the value comparison the model wrote, which the masking rule refuses, as before
    sql, _n = rewritten(engine, schema, "Phone = ''", protected)
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce(sql, "sqlite", engine=engine)
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce("SELECT COUNT(*) AS n FROM Agent WHERE Phone = ''", "sqlite", engine=engine)


# ------------------------------------------------------------------ the pipeline: the SQL actually executed ---
def _run(manager, path, sql, question, protection=None, monkeypatch=None):
    engine, schema = build_index(manager, path)
    executed = []
    orig = query_executor.execute_query

    def spy(engine_, sql_, *a, **k):
        executed.append(sql_)
        return orig(engine_, sql_, *a, **k)
    monkeypatch.setattr(query_executor, "execute_query", spy)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=question, history=[], manager=manager,
                                   llm=FakeLLM(lambda q, c: sql, repair_fn=lambda *a: sql), narrate=False,
                                   protection=protection)
    return out, executed


def test_pipeline_executes_the_aligned_sql_and_reports_it(manager, desk, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    path, _e, _s = desk
    out, executed = _run(manager, path, "SELECT COUNT(*) AS n FROM Agent WHERE Team = ''", "How many Agent records have no Team?",
                         monkeypatch=monkeypatch)
    assert out.status == "ok" and out.result["rows"] == [{"n": truth("Team", "missing")}]
    final = [s for s in executed if "FROM Agent" in s and "COUNT(*) AS n" in s][-1]
    assert "Team IS NULL" in final and "Team = ''" not in final
    assert any("stores missing values as NULL" in w for w in out.warnings)


def test_pipeline_with_a_masked_column_respects_the_policy(manager, desk, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    path, engine, schema = desk
    pc = _role(schema)
    out, executed = _run(manager, path, "SELECT COUNT(*) AS n FROM Agent WHERE Email = ''", "How many Agent records have no Email?",
                         protection=pc, monkeypatch=monkeypatch)
    assert out.status == "ok" and out.result["rows"] == [{"n": truth("Email", "missing")}]
    final = [s for s in executed if "FROM Agent" in s and "COUNT(*) AS n" in s][-1]
    assert "IS NULL" in final and "''" not in final
    out2, _ex = _run(manager, path, "SELECT COUNT(*) AS n FROM Agent WHERE Phone = ''", "How many Agent records have no Phone?",
                     protection=pc, monkeypatch=monkeypatch)
    assert out2.status == "blocked" and "masked" in out2.error


# ------------------------------------------------------------------ other engines (SQL rendering only) ---
@pytest.mark.parametrize("dialect", ["postgres", "tsql", "mysql"])
def test_rewritten_sql_is_valid_in_other_dialects(desk, monkeypatch, dialect):
    """No live PostgreSQL / SQL Server / MySQL server is available here: the probe counts are supplied and only the rendering of the
    rewritten SQL in each dialect is checked (it must parse back and keep the intended predicate)."""
    _p, _engine, schema = desk
    counts = {"team": (4, 0), "notes": (3, 2)}
    monkeypatch.setattr(sql_missing_values, "_counts", lambda e, s, t, c: counts.get(c.lower()))
    for where, expect in (("Team = ''", "IS NULL"), ("Notes = ''", "OR"), ("Notes IS NULL", "TRIM")):
        src = sqlglot.transpile(f"SELECT COUNT(*) AS n FROM Agent WHERE {where}", read="sqlite", write=dialect)[0]
        sql, _n = sql_missing_values.rewrite(src, schema, object(), dialect)
        assert expect in sql.upper(), (dialect, sql)
        sqlglot.parse_one(sql, read=dialect)


def test_mongodb_is_not_rewritten(desk):
    _p, engine, schema = desk
    schema.dialect = "mongodb"
    try:
        assert sql_missing_values.rewrite("SELECT 1", schema, engine, "mongodb") == ("SELECT 1", [])
    finally:
        schema.dialect = "sqlite"


def test_an_unreadable_column_leaves_the_sql_unchanged(desk, monkeypatch):
    _p, engine, schema = desk
    monkeypatch.setattr(sql_missing_values, "_counts", lambda *a: None)
    assert rewritten(engine, schema, "Team = ''") == ("SELECT COUNT(*) AS n FROM Agent WHERE Team = ''", [])
