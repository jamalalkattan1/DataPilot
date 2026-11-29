"""Manual 27-question findings R1-R4 (2026-11-17): question split, split gate, compound ranking SQL, missing requested entity.
All databases are built in the tests; the manual-test database and the sealed question sets are not used."""
import sqlite3

import pytest
from sqlalchemy import create_engine

from config import Config
from core import db_connector, sql_semantics_check as S
from core.planning import decompose as D


# ------------------------------------------------------------------ R1: deterministic forms, SQL parts rejected
@pytest.mark.parametrize("q, parts", [
    ("Count customers by country and tracks by genre", ["Count customers by country", "Count tracks by genre"]),
    ("Show the number of clients in each country and the number of items per maker.",
     ["Show the number of clients in each country", "Show the number of items per maker"]),
    ("Show the 10 most expensive and the 10 cheapest tracks", ["Show the 10 most expensive tracks", "Show the 10 cheapest tracks"]),
    ("List the ten priciest songs and the ten least expensive songs", ["List the ten priciest songs", "List the ten least expensive songs"]),
    ("Give me the 5 largest orders and 5 smallest orders", ["Give me the 5 largest orders", "Give me the 5 smallest orders"]),
])
def test_certain_multi_result_forms_split_without_the_model(q, parts, monkeypatch):
    monkeypatch.setattr(Config, "MULTI_PART_RULES", True)
    assert D.rule_split(q) == parts
    assert D.split(q, llm=None) == parts            # no model call needed (llm=None would fail if it were called)


@pytest.mark.parametrize("q", [
    "Show total and average order value by country",          # several figures of the same rows: one result
    "Which employees have the highest salary and the longest tenure?",
    "Show revenue by country and by year",
    "List each item with its maker name.",
    "Find the top 5 makers with the most items and the top 5 makers with the highest revenue.",   # same direction: left to the model
])
def test_one_result_questions_are_not_split_by_rule(q):
    assert D.rule_split(q) is None


def test_parts_written_as_sql_are_rejected(monkeypatch):
    monkeypatch.setattr(Config, "MULTI_PART_RULES", True)
    q = "Count customers by country and tracks by genre"
    sql_parts = ["SELECT COUNT(*) AS customer_count, country FROM customers GROUP BY country",
                 "SELECT COUNT(*) AS track_count, genre FROM tracks GROUP BY genre"]
    assert D.accept(q, sql_parts, 4) is None
    assert D.accept(q, ["Count customers by country", "Count tracks by genre"], 4)


def test_model_split_with_sql_parts_falls_back_to_one_question(monkeypatch):
    monkeypatch.setattr(Config, "MULTI_PART_RULES", True)
    class LLM:
        @staticmethod
        def generate_json(prompt):
            return {"parts": ["SELECT name FROM a ORDER BY x DESC LIMIT 5", "SELECT name FROM b ORDER BY y DESC LIMIT 5"]}
    q = "Find the top 5 makers with the most items and the top 5 makers with the highest revenue."
    assert D.split(q, LLM) is None


def test_rules_flag_off_restores_model_only_split(monkeypatch):
    monkeypatch.setattr(Config, "MULTI_PART_RULES", False)

    class LLM:
        @staticmethod
        def generate_json(prompt):
            return {"parts": ["Count customers by country"]}
    assert D.split("Count customers by country and tracks by genre", LLM) is None


# ------------------------------------------------------------------ R2: the gate
@pytest.mark.parametrize("q, multi", [
    ("List the ten priciest songs and the ten least expensive songs", True),
    ("Show the five longest and the five shortest films", True),
    ("Count customers by country and tracks by genre", True),
    ("How many clients do not have an email address?", False),
    ("List each item with its maker name.", False),
    ("Show the latest invoice of each customer", False),
])
def test_gate_reads_number_words_and_superlatives(q, multi):
    assert D.may_be_multi(q) is multi


# ------------------------------------------------------------------ R3: compound ranking SQL
@pytest.fixture
def tracks():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE track (name TEXT, price REAL)")
    con.executemany("INSERT INTO track VALUES (?, ?)", [(f"t{i}", i) for i in range(30)])
    return con


@pytest.mark.parametrize("sql", [
    "SELECT name FROM track ORDER BY price DESC LIMIT 10 UNION ALL SELECT name FROM track ORDER BY price ASC LIMIT 10",
    "(SELECT name FROM track ORDER BY price DESC LIMIT 10) UNION ALL (SELECT name FROM track ORDER BY price ASC LIMIT 10)",
])
def test_per_arm_rankings_run_in_sqlite(tracks, sql):
    with pytest.raises(sqlite3.OperationalError):
        tracks.execute(sql)
    rows = tracks.execute(S.wrap_compound_arms(sql, "sqlite")).fetchall()
    assert len(rows) == 20 and {r[0] for r in rows} == {f"t{i}" for i in list(range(20, 30)) + list(range(10))}


def test_plain_compound_is_unchanged():
    sql = "SELECT name FROM track UNION SELECT name FROM track ORDER BY name"
    assert S.wrap_compound_arms(sql, "sqlite") == sql


# ------------------------------------------------------------------ R4: the requested entity is a certain finding
def _schema(tmp_path, denormalised=False):
    p = tmp_path / "m.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE artist (artist_id INTEGER PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE album (album_id INTEGER PRIMARY KEY, title TEXT, artist_id INTEGER REFERENCES artist(artist_id)"
                + (", artist_name TEXT" if denormalised else "") + ")")
    con.commit()
    con.close()
    return db_connector.introspect_schema(create_engine(f"sqlite:///{p.as_posix()}"))


def test_missing_entity_table_is_certain(tmp_path):
    schema = _schema(tmp_path)
    q = "List each album title with its artist name"
    assert S.requested_entity_certain_findings("SELECT title, artist_id FROM album", q, schema, "sqlite")
    ok = "SELECT al.title, ar.name FROM album al JOIN artist ar ON ar.artist_id = al.artist_id"
    assert S.requested_entity_certain_findings(ok, q, schema, "sqlite") == []


def test_denormalised_copy_is_not_certain(tmp_path):
    schema = _schema(tmp_path, denormalised=True)
    q = "List each album title with its artist name"
    assert S.requested_entity_certain_findings("SELECT title, artist_name FROM album", q, schema, "sqlite") == []


def test_strict_entity_flag_default_on():
    import config as cfg
    src = open(cfg.__file__, encoding="utf-8").read()
    assert 'REQUESTED_ENTITY_STRICT = _env_bool("REQUESTED_ENTITY_STRICT", True)' in src
    assert 'MULTI_PART_RULES = _env_bool("MULTI_PART_RULES", True)' in src
