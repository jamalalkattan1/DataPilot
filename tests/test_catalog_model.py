"""Phase 5.2: unified catalog model, derived SchemaInfo, versions (ADR-013 basics, N-06)."""
import os
import sqlite3
import threading
import time

import pytest

from core import db_connector
from core.catalog import model, versioning


def _sqlite(path, ddl):
    con = sqlite3.connect(path)
    con.executescript(ddl)
    con.commit()
    con.close()
    return db_connector.connect("sqlite", sqlite_path=path)


BASE = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), total REAL CHECK (total >= 0));
CREATE INDEX ix_orders_customer ON orders(customer_id);
CREATE VIEW big_orders AS SELECT * FROM orders WHERE total > 100;
"""


@pytest.fixture
def engine(tmp_path):
    eng = _sqlite(str(tmp_path / "c.db"), BASE)
    yield eng
    eng.dispose()


def _eq(a, b):
    assert a.dbms == b.dbms and a.dialect == b.dialect
    assert a.tables == b.tables
    assert list(a.tables) == list(b.tables)
    assert a.schema_text == b.schema_text
    assert a.default_schema == b.default_schema and list(a.schema_names) == list(b.schema_names)
    assert a.fingerprint == b.fingerprint and a.table_fingerprints == b.table_fingerprints


# UT-CAT-01: derived SchemaInfo is identical to the introspected one (round trip), for the test fixture databases too
def test_round_trip_is_exact(engine):
    s = db_connector.introspect_schema(engine)
    cat = model.from_schema_info(s)
    _eq(model.to_schema_info(cat), s)
    assert set(cat.objects) == {"customers", "orders", "big_orders"}
    assert cat.objects["big_orders"].kind == "view"
    assert cat.objects["orders"].relationships[0].ref_object == "customers"
    assert cat.namespaces == [s.default_schema]


@pytest.mark.parametrize("fixture", ["shop_path", "obf_path", "obf_bare_path"])
def test_round_trip_on_fixture_databases(fixture, request):
    eng = db_connector.connect("sqlite", sqlite_path=request.getfixturevalue(fixture))
    try:
        s = db_connector.introspect_schema(eng)
        _eq(model.to_schema_info(model.from_schema_info(s)), s)
        _eq(model.to_schema_info(model.from_json(model.to_json(model.from_schema_info(s)))), s)
    finally:
        eng.dispose()


def test_derived_schema_info_is_independent_of_the_catalog(engine):
    cat = model.from_schema_info(db_connector.introspect_schema(engine))
    derived = model.to_schema_info(cat)
    derived.tables["orders"]["row_count"] = 42          # the profiler mutates SchemaInfo like this
    assert cat.objects["orders"].info["row_count"] is None


def test_overall_fingerprint_formula_matches_introspection(engine):
    s = db_connector.introspect_schema(engine)
    assert model.overall_fingerprint(s.table_fingerprints) == s.fingerprint


# UT-CAT-02: versions — unchanged catalog keeps its version; a change creates v+1 and supersedes v
def test_versions_and_atomic_switch(tmp_path, engine):
    store = versioning.CatalogStore(str(tmp_path / "cat.db"))
    cat, marker = versioning.snapshot(engine)
    assert marker and marker.startswith("sqlite_schema_version:")
    v1, d1 = store.commit("k", cat, marker)
    assert v1 == 1 and set(d1["added"]) == {"customers", "orders", "big_orders"}
    v1b, d = store.commit("k", versioning.snapshot(engine)[0])
    assert v1b == 1 and not any(d.values())
    with engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE customers ADD COLUMN phone TEXT")
        c.exec_driver_sql("CREATE TABLE refunds (id INTEGER PRIMARY KEY)")
    v2, d2 = store.commit("k", versioning.snapshot(engine)[0])
    assert v2 == 2 and d2["changed"] == ["customers"] and d2["added"] == ["refunds"]
    assert [r["status"] for r in store.versions("k")] == ["superseded", "active"]
    assert store.active("k").version == 2 and "refunds" in store.active("k").objects
    assert model.to_schema_info(store.active("k")).catalog_version == 2
    assert db_connector.introspect_schema(engine).catalog_version is None
    assert "refunds" not in store.get("k", 1).objects       # previous version stays readable
    _eq(model.to_schema_info(store.active("k")), db_connector.introspect_schema(engine))


def test_versions_are_per_connection(tmp_path, engine):
    store = versioning.CatalogStore(str(tmp_path / "cat.db"))
    store.commit("a", versioning.snapshot(engine)[0])
    assert store.active("b") is None and store.versions("b") == []


# UT-CAT-03: rename / drop detection without engine identity (SQLite) uses the name-free fingerprint
def test_diff_rename_drop_without_identity(tmp_path, engine):
    old = versioning.snapshot(engine)[0]
    with engine.begin() as c:
        c.exec_driver_sql("DROP VIEW big_orders")
        c.exec_driver_sql("ALTER TABLE customers RENAME TO clients")
    new = versioning.snapshot(engine)[0]
    d = versioning.diff(old, new)
    assert d["dropped"] == ["big_orders"]
    assert d["renamed"] == [{"from": "customers", "to": "clients", "basis": "fingerprint", "changed": False}]
    assert d["added"] == []


def test_diff_rename_by_identity_even_when_changed():
    def cat(objs):
        s = db_connector.SchemaInfo(dbms="postgresql", dialect="postgresql", default_schema="public",
                                    tables={n: {"kind": "table", "schema": "public", "columns": cols, "primary_key": [],
                                                "foreign_keys": []} for n, cols in objs.items()})
        s.table_fingerprints = {n: db_connector.table_fingerprint(i) for n, i in s.tables.items()}
        return s
    col = {"name": "id", "type": "INTEGER", "nullable": False, "primary_key": True}
    old = model.from_schema_info(cat({"t_old": [col]}), {"t_old": "pg:1001"})
    new = model.from_schema_info(cat({"t_new": [col, dict(col, name="x", primary_key=False)]}), {"t_new": "pg:1001"})
    d = versioning.diff(old, new)
    assert d["renamed"] == [{"from": "t_old", "to": "t_new", "basis": "identity", "changed": True}]
    assert d["added"] == [] and d["dropped"] == []


def test_ambiguous_fingerprint_is_not_called_a_rename(tmp_path):
    eng = _sqlite(str(tmp_path / "a.db"), "CREATE TABLE a1 (id INTEGER); CREATE TABLE a2 (id INTEGER);")
    old = versioning.snapshot(eng)[0]
    with eng.begin() as c:
        c.exec_driver_sql("ALTER TABLE a1 RENAME TO b1")
        c.exec_driver_sql("ALTER TABLE a2 RENAME TO b2")
    d = versioning.diff(old, versioning.snapshot(eng)[0])
    eng.dispose()
    assert d["renamed"] == [] and sorted(d["added"]) == ["b1", "b2"] and sorted(d["dropped"]) == ["a1", "a2"]


# UT-CAT-04: retention — pinned versions survive pruning; crashed builds are cleaned
def test_prune_respects_pins_and_cleans_abandoned_builds(tmp_path, engine):
    store = versioning.CatalogStore(str(tmp_path / "cat.db"))
    for i in range(4):
        with engine.begin() as c:
            c.exec_driver_sql(f"CREATE TABLE t{i} (id INTEGER)")
        store.commit("k", versioning.snapshot(engine)[0])
    store.pin("k", 1)
    with sqlite3.connect(store.path) as c:   # simulate a build that crashed before its switch
        c.execute("INSERT INTO catalog_versions VALUES ('k', 9, 'building', 'x', NULL, ?, '{}')", (time.time() - 3600,))
    deleted = store.prune("k", keep=2)
    assert sorted(deleted) == [2, 9]
    assert [r["version"] for r in store.versions("k")] == [1, 3, 4]
    store.release("k", 1)
    assert store.prune("k", keep=2) == [1]
    assert store.active("k").version == 4


def test_building_rows_are_never_served(tmp_path, engine):
    store = versioning.CatalogStore(str(tmp_path / "cat.db"))
    store.commit("k", versioning.snapshot(engine)[0])
    with sqlite3.connect(store.path) as c:
        c.execute("INSERT INTO catalog_versions VALUES ('k', 2, 'building', 'x', NULL, ?, '{}')", (time.time(),))
    assert store.active("k").version == 1 and store.get("k", 2) is None


def test_concurrent_commits_produce_consecutive_versions(tmp_path, engine):
    store = versioning.CatalogStore(str(tmp_path / "cat.db"))
    base = versioning.snapshot(engine)[0]
    errors = []

    def worker(i):
        try:
            cat = model.from_json(model.to_json(base))
            cat.fingerprint = f"fp{i}"
            cat.objects["orders"].fingerprint = f"o{i}"
            store.commit("k", cat)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    rows = store.versions("k")
    assert [r["version"] for r in rows] == list(range(1, 9))
    assert sum(r["status"] == "active" for r in rows) == 1


def test_identity_lookup_never_raises(tmp_path):
    class Broken:
        class dialect:
            name = "postgresql"

        def connect(self):
            raise RuntimeError("no permission")
    assert versioning.object_identities(Broken()) == ({}, None)


def test_default_store_path_is_isolated_in_tests(tmp_path):
    from config import Config
    assert os.path.dirname(os.path.abspath(Config.CATALOG_DB_PATH)) == str(tmp_path)
    assert versioning.CatalogStore().path == Config.CATALOG_DB_PATH


# UT-CAT-05: pipeline compatibility — a SchemaInfo derived from a stored catalog version indexes, retrieves and validates exactly
# like the live introspection (the catalog can replace introspection as the SchemaInfo source without behaviour change)
QUESTIONS = ["Which customers spent the most money last year?", "How many orders per month?", "show me the X17 values"]


@pytest.mark.parametrize("fixture", ["shop_path", "obf_bare_path"])
def test_derived_schema_behaves_like_live_schema_in_the_pipeline(fixture, request, tmp_path):
    from core import sql_validator
    from core.rag import embeddings, indexer, retriever
    from core.rag.vector_store import VectorStore
    path = request.getfixturevalue(fixture)
    eng = db_connector.connect("sqlite", sqlite_path=path)
    try:
        live = db_connector.introspect_schema(eng)
        store_cat = versioning.CatalogStore(str(tmp_path / "cat.db"))
        version, _ = store_cat.commit("k", versioning.snapshot(eng, live)[0])
        derived = model.to_schema_info(store_cat.get("k", version))
        out = {}
        for name, schema in (("live", live), ("derived", derived)):
            store = VectorStore(str(tmp_path / f"{name}.db"))
            mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
            mgr.ensure(1, "k", eng, schema, label="sqlite:test", db_type="sqlite", wait=True)
            st = mgr.status(1, "k", schema.fingerprint)
            idx = store.get_index(1, "k")
            res = []
            for q in QUESTIONS:
                r = retriever.build_context(store, 1, "k", schema, q)
                res.append((r.context, r.tables, r.connectors, r.insufficient, r.columns_included, r.relationships_included))
            t0 = next(iter(schema.tables))
            v = sql_validator.validate_query(f'SELECT * FROM "{t0}"', schema, "sqlite")
            bad = None
            try:
                sql_validator.validate_query('SELECT no_such_col FROM "%s"' % t0, schema, "sqlite")
            except Exception as exc:  # noqa: BLE001
                bad = type(exc).__name__
            out[name] = (st.get("state") or st.get("status"), idx["schema_fingerprint"] if idx else None, res, v.sql, bad,
                         sorted(store.load_table_states(1, idx["id"])) if idx else None)
            mgr.shutdown() if hasattr(mgr, "shutdown") else None
        assert out["live"] == out["derived"]
        assert out["live"][4] is not None        # the unknown column really was rejected
    finally:
        eng.dispose()
