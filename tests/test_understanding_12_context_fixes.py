"""Context fixes found by the opaque-name live runs (2026-11-14):
1. an event table whose references happen to form a key (a loan: copy, member, three dates) is not a bridge;
2. with no supported business concept, the table header states what the data shows (kind and contents), not "unclear (...)";
3. stage 10 adds no "(name suggests: <the opaque identifier>)" detail;
4. with opaque names, a model reply that only asks WHICH table / column holds something gets one regeneration (the user cannot
   answer that either); a plain "the database does not record it" and every reply on a named schema are kept."""
import random
import sqlite3

import pytest

from config import Config
from core import db_connector, text_to_sql
from core.understanding import knowledge, names, pipeline
from tests.conftest import FakeLLM, SessionStub, build_index


def _library(path):
    rnd = random.Random(3)
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE qa (k1 INTEGER PRIMARY KEY, n1 TEXT, g1 TEXT);
        CREATE TABLE qb (k2 INTEGER PRIMARY KEY, n2 TEXT, c2 TEXT);
        CREATE TABLE qc (k3 INTEGER PRIMARY KEY, r1 INTEGER, r2 INTEGER, d1 TEXT, d2 TEXT, d3 TEXT);""")
    c.executemany("INSERT INTO qa VALUES (?,?,?)", [(i, f"Title {i}", rnd.choice(["FICTION", "HISTORY", "SCIENCE", "KIDS"])) for i in range(1, 801)])
    c.executemany("INSERT INTO qb VALUES (?,?,?)", [(i, f"M{i:05d}", rnd.choice(["ADULT", "CHILD", "SENIOR"])) for i in range(1, 501)])
    seen, rows = set(), []
    while len(rows) < 3000:
        a, b = rnd.randint(1, 800), rnd.randint(1, 500)
        if (a, b) in seen:
            continue
        seen.add((a, b))
        m, d = rnd.randint(1, 12), rnd.randint(1, 20)
        rows.append((len(rows) + 1, a, b, f"2024-{m:02d}-{d:02d}", f"2024-{m:02d}-{d + 7:02d}", f"2024-{m:02d}-{d + rnd.randint(1, 8):02d}"))
    c.executemany("INSERT INTO qc VALUES (?,?,?,?,?,?)", rows)
    c.commit()
    c.close()
    return path


@pytest.fixture(scope="module")
def lib(tmp_path_factory):
    return _library(str(tmp_path_factory.mktemp("lib") / "lib.db"))


def test_event_table_with_unique_reference_pair_is_not_a_bridge(lib):
    e = db_connector.connect("sqlite", sqlite_path=lib)
    km = pipeline.understand(e, db_connector.introspect_schema(e))
    db_connector.dispose_engine(e)
    assert km["meaning"]["table_kinds"]["qc"]["value"] == "transaction"


def test_header_states_the_data_when_no_concept_is_supported():
    tm = {"kind": "transaction", "columns": {
        "k3": {"role": "identifier", "meaning": "identifier of the record"},
        "r1": {"role": "foreign_key", "meaning": "reference to qa (reference data)"},
        "r2": {"role": "foreign_key", "meaning": "reference to qb"},
        "d1": {"role": "date", "meaning": "date"}, "d2": {"role": "date", "meaning": "date"}}}
    assert knowledge.structural_summary(tm) == "event / transaction records: references qa, qb; 2 date(s)"
    assert knowledge.uninformative("unclear (name fragment 'qc' is not a recognised business term)", "qc")
    assert knowledge.uninformative("qc", "qc") and not knowledge.uninformative("sales order", "qc")
    tm = {**tm, "columns": {c: {**v, "tier": "strong", "confidence": 0.9, "evidence": []} for c, v in tm["columns"].items()}}
    model = {"tables": {"qc": {**tm, "concept": None, "concept_tier": "unknown", "concept_alternatives": [], "card": "x", "rules": []}}}
    states = {"qc": {"semantics": {"table": {"meaning": "unclear (name fragment 'qc')"}, "columns": {}}}}
    knowledge.apply_to_states(model, states)
    tab = states["qc"]["semantics"]["table"]
    assert tab["meaning"].startswith("event / transaction records") and tab["uncertain"] and tab["source"] == "data"
    named = {"qc": {"semantics": {"table": {"meaning": "loans"}, "columns": {}}}}
    knowledge.apply_to_states(model, named)
    assert named["qc"]["semantics"]["table"]["meaning"] == "loans"      # an informative name reading is left to stage 10


def test_stage10_adds_no_detail_from_an_opaque_identifier():
    model = {"tables": {"t": {"concept": None, "columns": {"vm49p": {"role": "monetary_amount", "tier": "strong", "meaning": "monetary amount"},
                                                           "up": {"role": "monetary_amount", "tier": "strong", "meaning": "monetary amount"}}}}}
    states = {"t": {"semantics": {"table": {"meaning": "x", "source": "data"},
                                  "columns": {"vm49p": {"meaning": "monetary amount", "name_reading": "vm49p"},
                                              "up": {"meaning": "monetary amount", "name_reading": "unit price"}}}}}
    names.investigate(model, states)
    cols = states["t"]["semantics"]["columns"]
    assert cols["vm49p"]["meaning"] == "monetary amount"
    assert cols["up"]["meaning"] == "monetary amount (name suggests: unit price)"


@pytest.fixture()
def opaque_state(manager, lib, monkeypatch):
    monkeypatch.setattr(Config, "DATA_FIRST_RETRIEVAL", True)
    engine, schema = build_index(manager, lib)
    return SessionStub(engine, schema)


def _two_step(first, second):
    replies = [first, second]
    return FakeLLM(lambda q, c: replies.pop(0) if replies else second)


def test_location_question_on_opaque_names_is_retried_once(opaque_state, manager):
    llm = _two_step("CLARIFICATION: Which table contains the genre information?",
                    "SELECT qa.g1, COUNT(*) FROM qc JOIN qa ON qa.k1 = qc.r1 GROUP BY qa.g1")
    out = text_to_sql.run_question(user_id=1, state=opaque_state, question="How many loans were made per genre?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "ok" and len(llm.contexts) == 2
    assert "internal codes" in llm.contexts[1] and "internal codes" not in llm.contexts[0]


def test_retry_happens_once_and_a_not_recorded_answer_is_kept(opaque_state, manager):
    llm = _two_step("CLARIFICATION: Which column holds the salary?", "CLARIFICATION: The database does not record salaries.")
    out = text_to_sql.run_question(user_id=1, state=opaque_state, question="What is the average librarian salary?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "clarification" and "does not record" in out.clarification and len(llm.contexts) == 2
    llm = _two_step("CLARIFICATION: The database does not record salaries.", "SELECT 1")
    out = text_to_sql.run_question(user_id=1, state=opaque_state, question="What is the average librarian salary?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "clarification" and len(llm.contexts) == 1          # not a location question: no retry


def test_named_schemas_keep_the_model_clarification(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_FIRST_RETRIEVAL", True)
    engine, schema = build_index(manager, shop_path)
    llm = _two_step("CLARIFICATION: Which column represents the loyalty tier?", "SELECT 1")
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="Revenue per loyalty tier?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "clarification" and len(llm.contexts) == 1


def _cp(child_col, parent="bldg", parent_col="bldg_id"):
    return {"child_table": "unt_mst", "child_column": child_col, "parent_table": parent, "parent_column": parent_col,
            "strength": "supported", "tier": "weak", "financial_use_allowed": False, "coincidence_prone": True, "confidence": 0.7}


@pytest.mark.parametrize("child_col,parent,parent_col,allowed,strength", [
    ("bldg_id", "bldg", "bldg_id", True, "supported"),      # data supports it, the name confirms it
    ("fk59v", "pc58p", "gd13x", False, "supported"),        # opaque names: nothing to confirm with, stays unapproved for money
    ("party_size", "outlet", "outlet_id", False, "weak"),   # the name says a measure: weakened
])
def test_stage10_breaks_the_small_key_range_tie_both_ways(child_col, parent, parent_col, allowed, strength):
    r = _cp(child_col, parent, parent_col)
    out, _info = names.merge_relationships({"relationships": [r]}, [], None, None, None)
    assert out[0]["financial_use_allowed"] is allowed and out[0]["strength"] == strength
