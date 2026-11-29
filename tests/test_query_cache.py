"""Versioned query cache and business-rules registry: reuse, selective invalidation (schema, knowledge, rules, generator), isolation,
and that a cached query is always re-run against current data."""
import sqlite3

import pytest

from config import Config
from core import business_rules, query_cache, text_to_sql
from tests.conftest import FakeLLM, SessionStub, build_index

SQL = "SELECT COUNT(*) FROM customers"


@pytest.fixture()
def cached(monkeypatch, manager, shop_path):
    monkeypatch.setattr(Config, "QUERY_CACHE_ENABLED", True)
    engine, schema = build_index(manager, shop_path)
    state = SessionStub(engine, schema)

    def ask(question="How many customers are there?", history=(), user_id=1, state_=None):
        llm = FakeLLM(lambda q, c: SQL)
        out = text_to_sql.run_question(user_id=user_id, state=state_ or state, question=question, history=list(history),
                                       manager=manager, llm=llm)
        return out, llm
    return ask, engine, schema, state


def test_a_repeated_question_reuses_validated_sql_and_runs_it_on_current_data(cached, shop_path):
    ask, engine, _schema, _state = cached
    first, llm1 = ask()
    assert first.status == "ok" and first.cache.get("stored") and llm1.calls == ["rag_sql"]
    con = sqlite3.connect(shop_path)
    n = con.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    con.execute("INSERT INTO customers (customer_id, first_name) VALUES (99999, 'New')")
    con.commit()
    con.close()
    again, llm2 = ask("how many customers are there")  # same question after normalisation
    assert again.cache.get("hit") and llm2.calls == [] and again.status == "ok"
    assert list(again.result["rows"][0].values() if isinstance(again.result["rows"][0], dict) else again.result["rows"][0])[0] == n + 1


def test_follow_up_questions_are_never_cached(cached):
    ask, *_ = cached
    ask()
    out, llm = ask(history=[{"role": "user", "content": "earlier"}])
    assert not out.cache.get("hit") and llm.calls == ["rag_sql"]


def test_a_changed_business_rule_invalidates_entries_for_its_tables_only(cached):
    ask, *_ = cached
    ask()
    business_rules.get_store().upsert("user:1", "k", "active customer", "has an order in 2025", ["orders"], 1)
    assert ask()[0].cache.get("hit")  # the rule does not concern the cached query's table
    business_rules.get_store().upsert("user:1", "k", "customer", "only customers with a first name", ["customers"], 1)
    out, llm = ask()
    assert not out.cache.get("hit") and llm.calls == ["rag_sql"]


def test_schema_changes_invalidate_only_dependent_entries(cached, manager, shop_path):
    from core import db_connector
    ask, engine, _schema, state = cached
    ask()

    def alter(sql):
        con = sqlite3.connect(shop_path)
        con.execute(sql)
        con.commit()
        con.close()
        live = db_connector.introspect_schema(engine)
        manager.ensure(1, "k", engine, live, label="x", db_type="sqlite", wait=True)
        state.schema = live
    alter("ALTER TABLE suppliers ADD COLUMN note TEXT")      # a table the cached query does not use
    assert ask()[0].cache.get("hit")
    alter("ALTER TABLE customers ADD COLUMN segment TEXT")    # a table it uses
    out, llm = ask()
    assert not out.cache.get("hit") and llm.calls == ["rag_sql"]


def test_a_generator_change_invalidates_the_entry(cached, monkeypatch):
    ask, *_ = cached
    ask()
    monkeypatch.setattr(query_cache, "generator_version", lambda: "a-new-generator")
    out, llm = ask()
    assert not out.cache.get("hit") and llm.calls == ["rag_sql"]


def test_entries_are_isolated_per_user(cached):
    ask, *_ = cached
    ask(user_id=1)
    out, llm = ask(user_id=2)  # another user (here without an index of their own): never served from user 1's entry
    assert not out.cache.get("hit") and len(llm.calls) == 1


def test_business_rules_api_is_permissioned_and_tenant_scoped(manager):
    from core.rag import indexer
    from tests.test_tenancy_security import _bank, _login, _mk_user
    indexer.set_manager(manager)
    try:
        ta, tb = _bank(), _bank()
        steward_a, _ = _mk_user(ta, ["data_engineer", "data_steward"])
        steward_b, _ = _mk_user(tb, ["data_engineer", "data_steward"])
        analyst, _ = _mk_user(ta, ["data_analyst"])
        ca = _login(steward_a)
        rc = ca.post("/api/connect", json={"db_type": "sqlite"}).get_json()
        assert rc["ok"], rc
        r = ca.post("/api/business-rules", json={"name": "active employee", "definition": "has no termination date", "tables": ["Employees"]})
        assert r.status_code == 201 and r.get_json()["rule"]["version"] == 1
        r = ca.post("/api/business-rules", json={"name": "active employee", "definition": "hired before today and not terminated", "tables": ["Employees"]})
        assert r.get_json()["rule"]["version"] == 2
        rules = ca.get("/api/business-rules").get_json()["rules"]
        assert [(x["name"], x["version"]) for x in rules] == [("active employee", 2)]
        cb = _login(steward_b)
        assert cb.post("/api/connect", json={"db_type": "sqlite"}).get_json()["ok"]
        assert cb.get("/api/business-rules").get_json()["rules"] == []  # another organisation sees none of A's rules
        cn = _login(analyst)
        assert cn.post("/api/business-rules", json={"name": "x", "definition": "y"}).status_code == 403
        # terminology with provenance; engine sources cannot be claimed through the API; validation stays in the organisation
        r = ca.post("/api/business-rules", json={"name": "headcount", "definition": "employees without termination date", "kind": "term",
                                                 "source": "data_owner", "evidence": "HR glossary", "owner": "HR"})
        assert r.status_code == 201 and r.get_json()["rule"]["validation"] == "validated"
        assert ca.post("/api/business-rules", json={"name": "z", "definition": "z", "source": "engine"}).status_code == 400
        assert cb.post("/api/business-rules", json={"name": "headcount", "validate": True}).status_code == 404
        r = ca.post("/api/business-rules", json={"name": "headcount", "validate": False})
        assert r.status_code == 200 and r.get_json()["rule"]["validation"] == "rejected"
    finally:
        indexer.set_manager(None)


def test_business_rule_versions_and_history():
    s = business_rules.get_store()
    a = s.upsert(7, "conn", "revenue", "sum of amount for sales", ["orders"], 1)
    b = s.upsert(7, "conn", "revenue", "sum of amount for sales minus refunds", ["orders"], 1)
    assert (a["version"], b["version"]) == (1, 2)
    assert [r["status"] for r in s.history(7, "conn", "revenue")] == ["superseded", "active"]
    assert "minus refunds" in s.prompt_section(7, "conn", ["orders"]) and s.prompt_section(8, "conn", ["orders"]) == ""
    v = s.version_of(7, "conn", ["orders"])
    assert s.retire(7, "conn", "revenue") and s.version_of(7, "conn", ["orders"]) == "none" != v


def test_business_terms_carry_provenance_and_only_validated_ones_are_definitions():
    s = business_rules.get_store()
    s.upsert(9, "conn", "settled", "settled transactions are dated by val_dt (value date)", ["txn"], 1, kind="term",
             source="data_owner", evidence="finance glossary v3", owner="finance")
    p = s.upsert(9, "conn", "region", "region = parent branch (br.par_br_id)", ["branch"], None, kind="term", source="engine",
                 evidence="parent-branch self reference", confidence=0.55)
    assert p["validation"] == "proposed"
    sec = s.prompt_section(9, "conn", ["txn", "branch"])
    approved, unconfirmed = sec.split("Unconfirmed interpretations")
    assert "settled" in approved and "region" not in approved and "region" in unconfirmed
    import pytest
    with pytest.raises(ValueError):
        s.upsert(9, "conn", "x", "y", [], None, source="engine", validation="validated")  # no person: cannot be validated
    v_before = s.version_of(9, "conn", ["branch"])
    r = s.validate(9, "conn", "region", user_id=1)
    assert r["validation"] == "validated" and s.version_of(9, "conn", ["branch"]) != v_before  # cached queries are invalidated
    assert "region" in s.prompt_section(9, "conn", ["branch"]).split("Unconfirmed")[0]
    entry = next(x for x in s.active(9, "conn") if x["name"] == "settled")
    assert (entry["source"], entry["owner"], entry["validation"], entry["kind"]) == ("data_owner", "finance", "validated", "term")


def test_an_old_rules_database_is_migrated_in_place(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE business_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, connection_key TEXT NOT NULL, "
                "name TEXT NOT NULL, definition TEXT NOT NULL, tables TEXT DEFAULT '[]', version INTEGER NOT NULL, status TEXT NOT NULL, "
                "created_by INTEGER, created_at TEXT, previous_id INTEGER)")
    con.execute("INSERT INTO business_rules (tenant, connection_key, name, definition, tables, version, status) "
                "VALUES ('1','k','rev','sum of sales','[]',1,'active')")
    con.commit()
    con.close()
    s = business_rules.RuleStore(str(db))
    r = s.active(1, "k")[0]
    assert r["validation"] == "validated" and r["source"] == "user" and "sum of sales" in s.prompt_section(1, "k", [])
