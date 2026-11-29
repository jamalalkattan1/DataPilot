"""Regression tests for the root causes found in the owner's 26-question test on a downloaded database (2026-11-14). Every fixture is
built here; nothing depends on that database's table names."""
import sqlite3
from types import SimpleNamespace

import pytest

from config import Config
from core import answer_summary, catalog_answer, data_protection, db_connector, financial_checks, narration_check, text_to_sql
from core.planning import decompose
from core.rag import retriever
from core.rbac import Principal
from core.sql_semantics_check import (label_grouping_findings, order_first_n, requested_entity_findings, wrap_compound_arms)
from core.sql_validator import FixableSQLError, validate_query
from tests.conftest import FakeLLM, SessionStub, build_index


@pytest.fixture()
def store_db(tmp_path):
    """A small shop: AUTOINCREMENT keys (so SQLite creates its internal sqlite_sequence table), billing address columns, products
    that share names, and a status column with lifecycle values."""
    path = str(tmp_path / "store.db")
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE Client (ClientId INTEGER PRIMARY KEY AUTOINCREMENT, FirstName TEXT, LastName TEXT, Email TEXT, Country TEXT);
    CREATE TABLE Maker (MakerId INTEGER PRIMARY KEY AUTOINCREMENT, Name TEXT);
    CREATE TABLE Item (ItemId INTEGER PRIMARY KEY AUTOINCREMENT, Name TEXT, MakerId INTEGER REFERENCES Maker(MakerId), Price REAL);
    CREATE TABLE Bill (BillId INTEGER PRIMARY KEY AUTOINCREMENT, ClientId INTEGER REFERENCES Client(ClientId), BillingCity TEXT,
                       BillingState TEXT, BillingCountry TEXT, Total REAL);
    CREATE TABLE Payment (PaymentId INTEGER PRIMARY KEY AUTOINCREMENT, BillId INTEGER REFERENCES Bill(BillId), State TEXT, Amount REAL);
    """)
    c.executemany("INSERT INTO Client (FirstName, LastName, Email, Country) VALUES (?,?,?,?)",
                  [("Ana", "Lima", "a@x.test", "Brazil"), ("Bo", "Berg", None, "Sweden"), ("Cy", "Cole", "c@x.test", "USA")])
    c.executemany("INSERT INTO Maker (Name) VALUES (?)", [("Acme",), ("Bolt",)])
    c.executemany("INSERT INTO Item (Name, MakerId, Price) VALUES (?,?,?)",
                  [("Widget", 1, 1.0), ("Widget", 2, 2.0), ("Gadget", 1, 3.0), ("Bolt", 2, 0.5)])
    c.executemany("INSERT INTO Bill (ClientId, BillingCity, BillingState, BillingCountry, Total) VALUES (?,?,?,?,?)",
                  [(1, "Sao Paulo", "SP", "Brazil", 10.0), (2, "Malmo", None, "Sweden", 5.0), (3, "Austin", "TX", "USA", 7.5)])
    c.executemany("INSERT INTO Payment (BillId, State, Amount) VALUES (?,?,?)", [(1, "paid", 10.0), (2, "pending", 5.0), (3, "paid", 7.5)])
    c.commit()
    assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='sqlite_sequence'").fetchone()[0] == 1
    c.close()
    return path


def connect(path):
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return engine, db_connector.introspect_schema(engine)


# ------------------------------------------------------------------ database-structure questions (catalog) ---
@pytest.mark.parametrize("q,kind", [
    ("How many tables are in the connected database?", "count_tables"),
    ("List all table names in the connected database and explain what each table stores.", "list_tables"),
    ("Show me the column names of the customers table.", "columns"),
    ("What is the purpose of this database? Analyze its structure and data.", "overview"),
    ("Analyze the entire database independently and explain the overall purpose of the database.", "overview"),
    ("How many customers are in the database?", None),
    ("Count the total number of customers, employees and invoices in the database.", None),
    ("Show each customer with their total number of invoices and total amount spent.", None),
])
def test_structure_questions_are_recognised_and_data_questions_are_not(q, kind):
    assert catalog_answer.classify(q) == kind


def test_table_count_excludes_engine_internal_tables(store_db):
    engine, schema = connect(store_db)
    res = catalog_answer.answer("count_tables", "How many tables are there?", schema, engine=engine)
    assert res["row_count"] == 5 and res["narration"].startswith("The database has 5 tables")
    assert "sqlite_sequence" not in res["narration"]
    assert {r["Table"]: r["Rows"] for r in res["rows"]}["Client"] == 3


def test_column_listing_names_every_column(store_db):
    engine, schema = connect(store_db)
    res = catalog_answer.answer("columns", "Show me the column names of the clients table.", schema, engine=engine)
    assert [r["Column"] for r in res["rows"]] == ["ClientId", "FirstName", "LastName", "Email", "Country"]
    assert all(c in res["narration"] for c in ["ClientId", "FirstName", "LastName", "Email", "Country"])
    assert res["rows"][0]["Key"] == "primary key"


def test_catalog_answer_never_names_hidden_columns(store_db):
    engine, schema = connect(store_db)
    pol = SimpleNamespace(table_name="Client", column_name="Email", role_id=None, classification=None, action="deny", row_filter=None)
    p = Principal(user_id=1, tenant_id=1, permissions=frozenset({"query:detail"}), clearance="restricted")
    vis = data_protection.ProtectionContext(p, [pol], schema, {}).visible_schema()
    res = catalog_answer.answer("columns", "Show me the column names of the clients table.", vis, engine=engine)
    assert "Email" not in res["narration"] and "Email" not in [r["Column"] for r in res["rows"]]


def test_structure_question_goes_through_the_catalog_not_the_model(manager, store_db):
    engine, schema = build_index(manager, store_db)
    llm = FakeLLM(lambda q, c: "SELECT COUNT(*) FROM sqlite_master WHERE type='table'")
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many tables are in the database?",
                                   history=[], manager=manager, llm=llm, narrate=False)
    assert out.status == "ok" and out.result["source"] == "catalog" and out.result["row_count"] == 5
    assert "rag_sql" not in llm.calls and out.sql == ""


def test_engine_catalog_functions_are_refused():
    with pytest.raises(FixableSQLError, match="catalog functions"):
        validate_query("SELECT name FROM pragma_table_info('Client')", dialect="sqlite")


# ------------------------------------------------------------------ SQL shape ---
def test_compound_select_with_per_arm_order_and_limit_runs(store_db):
    sql = "SELECT Name, Price FROM Item ORDER BY Price ASC LIMIT 2 UNION ALL SELECT Name, Price FROM Item ORDER BY Price DESC LIMIT 2"
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(store_db).execute(sql)
    rows = sqlite3.connect(store_db).execute(wrap_compound_arms(sql, "sqlite")).fetchall()
    assert [r[1] for r in rows] == [0.5, 1.0, 3.0, 2.0]
    plain = "SELECT Name FROM Item UNION SELECT Name FROM Maker ORDER BY 1 LIMIT 3"
    assert wrap_compound_arms(plain, "sqlite") == plain


def test_first_n_records_are_taken_in_key_order(store_db):
    _e, schema = connect(store_db)
    assert order_first_n("SELECT FirstName FROM Client LIMIT 2", "Show the first 2 clients", schema, "sqlite").endswith(
        "ORDER BY ClientId LIMIT 2")
    assert order_first_n("SELECT FirstName FROM Client LIMIT 2", "Show 2 clients", schema, "sqlite") == \
        "SELECT FirstName FROM Client LIMIT 2"


def test_grouping_by_a_repeated_name_without_the_key_is_found(store_db):
    engine, schema = connect(store_db)
    found = label_grouping_findings("SELECT Name, COUNT(*) FROM Item GROUP BY Name", schema, engine, "sqlite")
    assert found and "Item.ItemId" in found[0]
    assert label_grouping_findings("SELECT Name, COUNT(*) FROM Maker GROUP BY Name", schema, engine, "sqlite") == []
    assert label_grouping_findings("SELECT Country, COUNT(*) FROM Client GROUP BY Country", schema, engine, "sqlite") == []


def test_requested_entity_attribute_missing_from_the_query_is_found(store_db):
    _e, schema = connect(store_db)
    q = "List each item with its price and maker name."
    assert requested_entity_findings("SELECT Name, Price FROM Item", q, schema, "sqlite")
    assert requested_entity_findings("SELECT i.Name, m.Name FROM Item i JOIN Maker m ON m.MakerId = i.MakerId", q, schema, "sqlite") == []


# ------------------------------------------------------------------ warnings ---
def test_billing_state_next_to_address_columns_is_not_a_status(store_db):
    engine, schema = connect(store_db)
    res = financial_checks.check("SELECT SUM(Total) FROM Bill", schema, engine, "sqlite")
    assert not any("status column" in w for w in res["warnings"])
    res = financial_checks.check("SELECT SUM(Amount) FROM Payment", schema, engine, "sqlite")
    assert any("status column (State)" in w for w in res["warnings"])


def test_words_about_the_database_are_not_undefined_business_terms():
    analysis = SimpleNamespace(keywords=["database", "tables", "columns", "connected", "exposure"])
    assert retriever._undefined_terms(analysis, {}, {}) == ["exposure"]


# ------------------------------------------------------------------ data protection ---
def _protection(schema):
    p = Principal(user_id=1, tenant_id=1, roles=("analyst",), permissions=frozenset({"query:detail"}), clearance="confidential")
    return data_protection.ProtectionContext(p, [], schema, {})


def test_presence_check_on_a_masked_column_needs_a_large_enough_population(store_db):
    # D1 (owner's decision, 2026-11-14): presence of a masked value only as a total over >= 5 records; this table has 3 clients
    engine, schema = connect(store_db)
    pc = _protection(schema)
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce("SELECT COUNT(*) FROM Client WHERE Email IS NULL", "sqlite", engine=engine)
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce("SELECT COUNT(*) FROM Client WHERE Email IS NULL", "sqlite")      # no engine: fails closed
    with pytest.raises(data_protection.PolicyDenied):
        pc.enforce("SELECT COUNT(*) FROM Client WHERE Email = 'a@x.test'", "sqlite", engine=engine)


def test_names_joined_into_one_output_column_are_refused(store_db):
    # the combined-column masking rule was reverted (data-leak risk S1, 2026-11-14 audit): combining masked columns is refused
    _e, schema = connect(store_db)
    with pytest.raises(data_protection.PolicyDenied):
        _protection(schema).enforce("SELECT FirstName || ' ' || LastName AS Who, Country FROM Client", "sqlite")
    with pytest.raises(data_protection.PolicyDenied):
        _protection(schema).enforce("SELECT UPPER(FirstName) FROM Client", "sqlite")


# ------------------------------------------------------------------ narration ---
ROWS = [{"Country": c, "N": n} for c, n in [("USA", 13), ("Canada", 8), ("France", 5), ("Brazil", 5), ("Germany", 4), ("Chile", 1)]]


def test_narration_problems_are_found():
    cols = ["Country", "N"]
    assert any("scale word" in p for p in narration_check.problems("Brazil had 5 million customers.", "q", cols, ROWS, 6))
    assert any("not the real range" in p for p in narration_check.problems("Counts range from 4 to 13.", "q", cols, ROWS, 6))
    assert any("every row" in p for p in narration_check.problems("Each country has 5 customers.", "q", cols, ROWS, 6))
    assert any("names 3 of the 6" in p for p in narration_check.problems("USA 13, Canada 8, France 5.", "q", cols, ROWS, 6))
    assert any("does not occur" in p for p in narration_check.problems("USA has 31 customers.", "q", cols, ROWS, 6))


def test_a_correct_narration_has_no_problems():
    cols = ["Country", "N"]
    good = ["The top countries are USA (13) and Canada (8), out of 6 countries.", "Counts range from 1 to 13 customers.",
            "USA 13, Canada 8, France 5, Brazil 5, Germany 4 and Chile 1."]
    for g in good:
        assert narration_check.problems(g, "q", cols, ROWS, 6) == [], g


def test_wrong_narration_is_rewritten_once_then_replaced_by_the_computed_summary(manager, store_db, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, store_db)
    llm = FakeLLM(lambda q, c: "SELECT Country, COUNT(*) AS N FROM Client GROUP BY Country")
    said = []
    llm.generate_narration = lambda *a, **k: said.append(k.get("problems")) or "There are 3 million clients in Brazil."
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many clients per country?",
                                   history=[], manager=manager, llm=llm)
    assert out.status == "ok" and len(said) == 2 and said[1] and "million" not in out.narration
    assert "Brazil" in out.narration and "Sweden" in out.narration and "USA" in out.narration


def test_narration_prompt_gets_every_row_of_a_small_result_and_statistics(monkeypatch):
    from core import llm_engine
    seen = []
    monkeypatch.setattr(llm_engine, "_generate", lambda p: seen.append(p) or "ok")
    llm_engine.generate_narration("How many per country?", ["Country", "N"], ROWS, 6)
    assert "All rows (JSON)" in seen[0] and "Chile" in seen[0] and '"min": 1' in seen[0] and "name every one" in seen[0]


def test_summary_does_not_compare_rows_of_different_series():
    rows = [{"Country": "A", "Month": "2021-01", "Rev": 1.0}, {"Country": "B", "Month": "2021-01", "Rev": 3.0},
            {"Country": "A", "Month": "2021-02", "Rev": 2.0}, {"Country": "B", "Month": "2021-02", "Rev": 6.0}]
    text = answer_summary.summarize("q", ["Country", "Month", "Rev"], rows, 4)
    assert "from 4 (2021-01) to 8 (2021-02)" in text and "+100.0%" in text


# ------------------------------------------------------------------ multi-result questions ---
def test_multi_result_gate():
    assert decompose.may_be_multi("Find the top 5 makers with the most items and the top 5 makers with the highest revenue.")
    assert decompose.may_be_multi("Show the number of clients in each country and the number of items per maker.")
    assert not decompose.may_be_multi("How many clients do not have an email address?")
    assert not decompose.may_be_multi("List each item with its maker name.")


def test_split_parts_must_come_from_the_question():
    q = "Show the number of clients in each country and the number of items per maker."
    assert decompose.accept(q, ["Show the number of clients in each country", "Show the number of items per maker"], 4)
    assert decompose.accept(q, ["Show the number of clients in each country", "Show the weather forecast for tomorrow"], 4) is None
    assert decompose.accept(q, ["Show the number of clients in each country"], 4) is None


def test_multi_result_question_is_answered_part_by_part(manager, store_db, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, store_db)
    sql = {"Show the number of clients in each country": "SELECT Country, COUNT(*) AS N FROM Client GROUP BY Country",
           "Show the number of items per maker": "SELECT m.Name, COUNT(*) AS N FROM Item i JOIN Maker m ON m.MakerId = i.MakerId GROUP BY m.MakerId, m.Name"}
    llm = FakeLLM(lambda q, c: sql[q])
    llm.generate_json = lambda prompt, max_tokens=None: {"parts": list(sql)}
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema),
                                   question="Show the number of clients in each country and the number of items per maker.",
                                   history=[], manager=manager, llm=llm, narrate=False)
    assert out.status == "ok" and [p["row_count"] for p in out.parts] == [3, 2]
    assert out.result["columns"] == ["Country", "N"] and "2 separate results" in out.narration


def test_several_statements_from_the_model_become_parts(manager, store_db, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, store_db)
    parts = {"List the clients without an email": "SELECT FirstName FROM Client WHERE Email IS NULL",
             "List the most expensive item": "SELECT Name FROM Item ORDER BY Price DESC LIMIT 1"}
    question = "List the clients without an email; and the most expensive item"
    llm = FakeLLM(lambda q, c: parts.get(q, "SELECT 1; SELECT 2"))
    llm.generate_json = lambda prompt, max_tokens=None: {"parts": list(parts)} if "split" in prompt else {}
    monkeypatch.setattr(decompose, "may_be_multi", lambda q: False)   # the gate missed it; the refused statements trigger the split
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=question, history=[], manager=manager,
                                   llm=llm, narrate=False)
    assert out.status == "ok" and len(out.parts) == 2 and out.parts[0]["row_count"] == 1
