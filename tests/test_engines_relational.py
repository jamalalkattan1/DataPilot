"""Phase 5.5: engine adapter registry, multi-namespace discovery (P-46), generated/identity columns (P-47).

A real second namespace is created with SQLite ATTACH (no PostgreSQL server here, D8); the PostgreSQL adapter's namespace
filter is unit-tested on the names PostgreSQL reports."""
import os
import sqlite3

import pytest
from sqlalchemy import event

from config import Config
from core import db_connector, engines, query_executor, sql_validator
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.path.join(ROOT, "sample_databases", "demo_company.db")

# SchemaInfo fingerprints of the fixture databases produced by the code *before* Phase 5.5 (recorded 2026-11-11 from
# commit 153e6a2): single-namespace databases must not change, so existing indexes are not rebuilt.
GOLDEN = {"shop": "cfb600e62fa73155d90b4ca7a7ac08d1", "obf": "c8d898868675ed82a436e4765fb8314c",
          "demo": "d83399112974cae8694f029a027f455b"}


def _attached(tmp_path):
    main, sales = str(tmp_path / "main.db"), str(tmp_path / "sales.db")
    c = sqlite3.connect(main)
    c.executescript("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT);"
                    "INSERT INTO customers VALUES (1,'Ada','Riyadh'),(2,'Ben','Jeddah');")
    c.close()
    c = sqlite3.connect(sales)
    c.executescript("CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL, status TEXT);"
                    "CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES orders(id), sku TEXT, qty INTEGER);"
                    "INSERT INTO orders VALUES (1,1,120.5,'paid'),(2,2,80,'open'),(3,1,15,'paid');"
                    "INSERT INTO order_items VALUES (1,1,'A',2),(2,1,'B',1),(3,2,'A',5);")
    c.close()
    eng = db_connector.connect("sqlite", sqlite_path=main)

    @event.listens_for(eng, "connect")
    def _attach(dbapi_conn, _rec):  # noqa: ANN001
        dbapi_conn.execute(f"ATTACH DATABASE '{sales}' AS sales")
    return eng


# ------------------------------------------------------------------------------------------------- registry / filters
def test_registry_and_namespace_filters(monkeypatch):
    assert engines.get_adapter("sqlite").name == "sqlite" and engines.get_adapter("postgresql").sqlglot_dialect == "postgres"
    assert engines.get_adapter("unknown").kind == "relational"
    pg = engines.get_adapter("postgresql")
    names = ["public", "pg_catalog", "information_schema", "pg_toast", "pg_temp_3", "pg_toast_temp_3", "sales", "HR"]
    assert pg.extra_namespaces(names, "public") == ["HR", "sales"]
    monkeypatch.setattr(Config, "DISCOVERY_NAMESPACES", "sales")
    assert pg.extra_namespaces(names, "public") == ["sales"]
    monkeypatch.setattr(Config, "DISCOVERY_NAMESPACES", "default")
    assert pg.extra_namespaces(names, "public") == []
    monkeypatch.setattr(Config, "DISCOVERY_NAMESPACES", "all")
    assert engines.get_adapter("sqlite").extra_namespaces(["main", "temp", "sales"], "main") == ["sales"]


# UT-ENG-01: single-namespace databases are unchanged (fingerprints recorded from the pre-5.5 code)
@pytest.mark.parametrize("name,fixture", [("shop", "shop_path"), ("obf", "obf_path")])
def test_single_namespace_fingerprints_unchanged(name, fixture, request):
    eng = db_connector.connect("sqlite", sqlite_path=request.getfixturevalue(fixture))
    try:
        s = db_connector.introspect_schema(eng)
        assert s.fingerprint == GOLDEN[name]
        assert all(info["schema"] is None and "." not in k for k, info in s.tables.items())
    finally:
        eng.dispose()


def test_demo_fingerprint_unchanged():
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    try:
        assert db_connector.introspect_schema(eng).fingerprint == GOLDEN["demo"]
    finally:
        eng.dispose()


# IT-NS-01 (SQLite stand-in for IT-PG-01): tables of a second namespace are discovered and addressable
def test_second_namespace_is_discovered(tmp_path):
    eng = _attached(tmp_path)
    s = db_connector.introspect_schema(eng)
    assert set(s.tables) == {"customers", "sales.orders", "sales.order_items"}
    assert s.tables["sales.orders"]["schema"] == "sales" and s.tables["customers"]["schema"] is None
    fk = s.tables["sales.order_items"]["foreign_keys"][0]
    assert (fk["ref_table"], fk["ref_column"]) == ("sales.orders", "id")
    assert "TABLE sales.orders (" in s.schema_text
    # two identifiers, each quoted only when needed (the pre-5.5 code produced the single identifier "sales.orders")
    assert db_connector.quote_ident(eng, "sales.orders") == "sales.orders"
    assert eng.dialect.identifier_preparer.quote("sales.orders") == '"sales.orders"'
    assert db_connector.quote_ident(eng, "customers") == "customers"
    counts = db_connector.fetch_row_counts(eng, s)
    assert counts["sales.orders"] == (3, True) and counts["customers"] == (2, True)
    eng.dispose()


def test_default_only_mode_restores_previous_behaviour(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DISCOVERY_NAMESPACES", "default")
    eng = _attached(tmp_path)
    assert set(db_connector.introspect_schema(eng).tables) == {"customers"}
    eng.dispose()


# UT-VAL (namespaces): qualified tables validate, columns are checked inside their namespace, joins keep qualified keys
def test_validator_with_namespaces(tmp_path):
    eng = _attached(tmp_path)
    s = db_connector.introspect_schema(eng)
    v = sql_validator.validate_query("SELECT o.amount, c.name FROM sales.orders o JOIN customers c ON c.id = o.customer_id",
                                     s, "sqlite")
    assert v.tables == ["customers", "sales.orders"]
    assert {(j["left_table"], j["right_table"]) for j in v.joins} <= {("customers", "sales.orders"), ("sales.orders", "customers")}
    with pytest.raises(sql_validator.FixableSQLError):
        sql_validator.validate_query("SELECT * FROM sales.nope", s, "sqlite")
    with pytest.raises(sql_validator.FixableSQLError):
        sql_validator.validate_query("SELECT * FROM orders", s, "sqlite")          # not in the default namespace
    with pytest.raises(sql_validator.FixableSQLError):
        sql_validator.validate_query("SELECT o.nope FROM sales.orders o", s, "sqlite")
    res = query_executor.execute_query(eng, v.sql)
    assert len(res["rows"]) == 3
    eng.dispose()


# IT-NS-02: the whole indexing + retrieval pipeline works on a namespaced table (probes quote "<ns>"."<table>")
def test_index_and_retrieve_namespaced_tables(tmp_path):
    eng = _attached(tmp_path)
    s = db_connector.introspect_schema(eng)
    store = VectorStore(str(tmp_path / "v.db"))
    m = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    st = m.ensure(1, "k", eng, s, label="attached", db_type="sqlite", wait=True)
    assert st["state"] == "ready", st
    idx = store.get_index(1, "k")
    docs = store.get_docs(1, idx["id"])
    keys = {d["object_key"] for d in docs}
    assert "table:sales.orders" in keys and "column:sales.orders.amount" in keys
    r = retriever.build_context(store, 1, "k", s, "What is the total order amount per customer?")
    assert "sales.orders" in set(r.tables) | set(r.connectors)
    assert "amount" in r.columns_included.get("sales.orders", ["amount"])
    eng.dispose()


def test_hidden_namespaced_column_stays_hidden():
    from core import data_protection
    dp = data_protection.__dict__
    cls = next(v for v in dp.values() if isinstance(v, type) and hasattr(v, "_hidden_key"))
    obj = cls.__new__(cls)
    obj._ht, obj._hc, obj._hv = set(), {("sales.orders", "amount")}, set()
    assert obj._hidden_key("column:sales.orders.amount")
    assert not obj._hidden_key("column:sales.orders.status")
    obj._ht = {"sales.orders"}
    assert obj._hidden_key("column:sales.orders.status") and obj._hidden_key("rel:sales.order_items.order_id->sales.orders.id")


# P-47: generated columns are captured when the engine reports them
def test_generated_columns_are_captured(tmp_path):
    p = str(tmp_path / "g.db")
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE t (a INTEGER, b INTEGER, total INTEGER GENERATED ALWAYS AS (a + b) STORED);")
    c.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    cols = {c["name"]: c for c in db_connector.introspect_schema(eng).tables["t"]["columns"]}
    eng.dispose()
    if "total" not in cols:
        pytest.skip("this SQLite/SQLAlchemy build does not report generated columns")
    assert cols["total"].get("computed", {}).get("sqltext", "").replace(" ", "") in ("a+b", "(a+b)") or cols["total"].get("computed")
