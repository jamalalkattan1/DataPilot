import time

import pytest

from config import Config
from core import db_connector
from core.rag import embeddings, indexer, profiler
from tests.conftest import build_index, connect


def test_full_build_reports_ready_with_stats(manager, shop_path):
    engine, schema = connect(shop_path)
    status = manager.ensure(1, "k", engine, schema, label="sqlite:shop", db_type="sqlite", wait=True)
    assert status["state"] == "ready" and status["progress"] == 1.0 and status["doc_count"] > 50
    assert status["stats"]["verified_relationships"] == 8 and status["stats"]["incremental"] is False
    assert status["semantic_mode"] == "heuristic-only" and not status["degraded"]


def test_unchanged_schema_is_a_noop(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    calls = []
    monkeypatch.setattr(profiler, "profile_table", lambda *a, **k: calls.append(1))
    status = manager.ensure(1, "k", engine, schema, label="sqlite:test", db_type="sqlite", wait=True)
    assert status["state"] == "ready" and not calls


def test_progress_is_recorded_during_build(manager, shop_path, store, monkeypatch):
    seen = []
    original = store.update_index
    monkeypatch.setattr(store, "update_index", lambda *a, **k: (seen.append(k.get("phase")), original(*a, **k))[1])
    build_index(manager, shop_path)
    assert {"extracting", "profiling", "relationships", "semantics", "documents", "embedding", "storing"} <= set(seen)


def test_incremental_update_only_touches_changed_tables(manager, fresh_db, store, monkeypatch):
    engine, schema = build_index(manager, fresh_db)
    before = store.doc_state(1, store.get_index(1, "k")["id"])
    with engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE customers ADD COLUMN loyalty_tier TEXT")
        c.exec_driver_sql("UPDATE customers SET loyalty_tier = 'gold'")
    live = db_connector.introspect_schema(engine)
    profiled, embedded = [], []
    real_profile = profiler.profile_table
    monkeypatch.setattr(profiler, "profile_table", lambda e, t, *a, **k: (profiled.append(t), real_profile(e, t, *a, **k))[1])
    real_embed = embeddings.LocalHashEmbeddings.embed_documents
    monkeypatch.setattr(embeddings.LocalHashEmbeddings, "embed_documents",
                        lambda self, texts, progress=None: (embedded.append(len(texts)), real_embed(self, texts, progress))[1])
    status = manager.ensure(1, "k", engine, live, label="sqlite:test", db_type="sqlite", wait=True)
    after = store.doc_state(1, store.get_index(1, "k")["id"])
    assert status["state"] == "ready" and status["stats"]["incremental"] is True
    assert profiled == ["customers"] and status["stats"]["changed_tables"] == 1
    assert "column:customers.loyalty_tier" in after and "column:customers.loyalty_tier" not in before
    assert 0 < embedded[0] < len(after) / 2
    unchanged = [k for k in before if k.startswith("column:orders.")]
    assert unchanged and all(after[k] == before[k] for k in unchanged)


def test_removed_and_renamed_objects_are_deleted(manager, fresh_db, store):
    engine, schema = build_index(manager, fresh_db)
    with engine.begin() as c:
        c.exec_driver_sql("DROP TABLE shipments")
        c.exec_driver_sql("ALTER TABLE departments RENAME TO divisions")
    live = db_connector.introspect_schema(engine)
    manager.ensure(1, "k", engine, live, label="x", db_type="sqlite", wait=True)
    idx = store.get_index(1, "k")
    keys = set(store.doc_state(1, idx["id"]))
    assert not [k for k in keys if "shipments" in k or "departments" in k.split(".")[0].split(":")[-1]]
    assert "table:divisions" in keys and idx["table_count"] == len(live.tables)
    assert "shipments" not in store.load_table_states(1, idx["id"])
    assert not store.search_keywords(1, idx["id"], "carrier")


def test_stale_schema_detected_and_refreshed(manager, fresh_db):
    engine, schema = build_index(manager, fresh_db)
    assert manager.status(1, "k", schema.fingerprint)["state"] == "ready"
    with engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE orders ADD COLUMN note TEXT")
    live, status = manager.refresh_if_stale(1, "k", engine, schema, label="x", db_type="sqlite")
    assert live.fingerprint != schema.fingerprint and status["state"] in ("running", "ready", "stale")
    manager.wait(1, "k")
    assert manager.status(1, "k", live.fingerprint)["state"] == "ready"
    assert manager.status(1, "k", schema.fingerprint)["state"] == "stale"


def test_freshness_check_is_throttled(manager, fresh_db, monkeypatch):
    engine, schema = build_index(manager, fresh_db)
    monkeypatch.setattr(Config, "SCHEMA_CHECK_INTERVAL_SECONDS", 3600)
    manager.refresh_if_stale(1, "k", engine, schema, label="x", db_type="sqlite")
    calls = []
    monkeypatch.setattr(db_connector, "introspect_schema", lambda e: calls.append(1))
    same, _ = manager.refresh_if_stale(1, "k", engine, schema, label="x", db_type="sqlite")
    assert same is schema and not calls


def test_failure_is_reported_and_retry_succeeds(manager, fresh_db, monkeypatch, store):
    engine, schema = connect(fresh_db)
    monkeypatch.setattr(profiler, "profile_table", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk exploded at /tmp/x.db")))
    status = manager.ensure(1, "k", engine, schema, label="x", db_type="sqlite", wait=True)
    assert status["state"] == "failed" and "RuntimeError" in status["error"] and "/tmp/x.db" not in status["error"]
    assert store.get_docs(1, store.get_index(1, "k")["id"]) == []
    monkeypatch.undo()
    status = manager.ensure(1, "k", engine, schema, label="x", db_type="sqlite", wait=True)
    assert status["state"] == "ready" and status["error"] == ""


def test_failed_incremental_keeps_previous_docs_but_is_not_ready(manager, fresh_db, monkeypatch, store):
    engine, schema = build_index(manager, fresh_db)
    count = store.get_index(1, "k")["doc_count"]
    with engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE orders ADD COLUMN note TEXT")
    live = db_connector.introspect_schema(engine)
    monkeypatch.setattr(embeddings.LocalHashEmbeddings, "embed_documents",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    status = manager.ensure(1, "k", engine, live, label="x", db_type="sqlite", wait=True)
    assert status["state"] == "failed"
    assert len(store.doc_state(1, store.get_index(1, "k")["id"])) == count


def test_index_built_with_external_embeddings_is_reembedded_locally(store, fresh_db):
    # An index from an earlier release (external embedding service) must not be searched with vectors the engine can no longer
    # produce: the next indexing re-embeds every document with the local embedder.
    engine, schema = connect(fresh_db)
    m1 = indexer.IndexManager(store, provider_factory=lambda: embeddings.LocalHashEmbeddings(64), llm_enabled=lambda: False)
    m1.ensure(1, "k", engine, schema, label="x", db_type="sqlite", wait=True)
    conn = store._connect()  # noqa: SLF001 - simulate the record an earlier release wrote
    conn.execute("UPDATE vs_indexes SET embedder_id = ? WHERE user_id = 1", ("gemini:gemini-embedding-001:768",))
    conn.close()
    m2 = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    status = m2.ensure(1, "k", engine, schema, label="x", db_type="sqlite", wait=True, force=True)
    assert status["state"] == "ready" and status["embedder"].startswith("local-hash")


def test_embedder_change_triggers_reembedding(store, fresh_db):
    engine, schema = connect(fresh_db)
    m1 = indexer.IndexManager(store, provider_factory=lambda: embeddings.LocalHashEmbeddings(256), llm_enabled=lambda: False)
    m1.ensure(1, "k", engine, schema, label="x", db_type="sqlite", wait=True)
    m2 = indexer.IndexManager(store, provider_factory=lambda: embeddings.LocalHashEmbeddings(128), llm_enabled=lambda: False)
    status = m2.ensure(1, "k", engine, schema, label="x", db_type="sqlite", wait=True)
    assert status["embedder"] == "local-hash-v1:128" and status["stats"]["embedded_documents"] == status["doc_count"]


def test_interrupted_job_recovery_on_startup(store, fresh_db):
    row = store.ensure_index(1, "k")
    store.update_index(1, row["id"], status="running", progress=0.4)
    mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    assert mgr.status(1, "k")["state"] == "failed"
    engine, schema = connect(fresh_db)
    assert mgr.ensure(1, "k", engine, schema, label="x", db_type="sqlite", wait=True)["state"] == "ready"


def test_indexes_are_isolated_per_user_and_connection(manager, shop_path, obf_path, store):
    build_index(manager, shop_path, user_id=1, key="a")
    build_index(manager, obf_path, user_id=2, key="a")
    build_index(manager, obf_path, user_id=1, key="b")
    s1 = {d["table_name"] for d in store.get_docs(1, store.get_index(1, "a")["id"], doc_type="table")}
    s2 = {d["table_name"] for d in store.get_docs(2, store.get_index(2, "a")["id"], doc_type="table")}
    s3 = {d["table_name"] for d in store.get_docs(1, store.get_index(1, "b")["id"], doc_type="table")}
    assert "customers" in s1 and "TBL_CST_MST" not in s1
    assert s2 == s3 and "customers" not in s2
    assert manager.status(3, "a")["state"] == "none"


def test_connection_keys_and_labels_hold_no_secrets():
    k1 = indexer.make_connection_key(1, "postgresql", host="db", port="5432", database="x")
    assert k1 == indexer.make_connection_key(1, "postgresql", host="db", port="5432", database="x")
    assert k1 != indexer.make_connection_key(2, "postgresql", host="db", port="5432", database="x")
    assert indexer.make_connection_key(1, "sqlite", saved_id=7) == "saved:7"
    label = indexer.make_label("postgresql", "db.internal", "sales")
    assert label == "postgresql://db.internal/sales"


def test_user_definitions_enter_the_index_and_survive_rebuilds(manager, obf_path, store):
    engine, schema = build_index(manager, obf_path)
    store.put_definition(1, "k", "column:TBL_MISC_01.X17", "Warehouse bin code")
    status = manager.ensure(1, "k", engine, schema, label="x", db_type="sqlite", rebuild=True, wait=True)
    idx = store.get_index(1, "k")
    doc = store.get_docs(1, idx["id"], keys=["def:column:TBL_MISC_01.X17"])[0]
    assert doc["verification"] == "user_confirmed" and "Warehouse bin code" in doc["text"]
    manager.ensure(1, "k", engine, schema, label="x", db_type="sqlite", force=True, wait=True)
    assert store.get_docs(1, idx["id"], keys=["def:column:TBL_MISC_01.X17"])
    assert status["state"] == "ready"


def test_summary_exposes_meanings_and_uncertainty(manager, obf_bare_path):
    build_index(manager, obf_bare_path)
    summary = manager.summary(1, "k")
    assert "customer" in summary["tables"]["TBL_CST_MST"]["meaning"]
    assert {u["column"] for u in summary["uncertain"]} >= {"X17", "Y03", "Z99"}
    assert len(summary["inferred_relationships"]) == 5



def test_status_separates_indexed_from_understood_and_validated():
    from core.rag.indexer import IndexManager
    row = {"status": "ready", "phase": "", "progress": 1.0, "table_count": 10, "semantic_mode": "heuristic-only",
           "stats": {"uncertain_tables": 4, "confirmed_meanings": 0}}
    r = IndexManager.readiness(row, "ready", False)
    done = {s["stage"]: s["done"] for s in r["stages"]}
    assert done["indexed"] and not done["semantically_understood"] and not done["validated"] and done["ready_for_use"]
    assert r["completion"] < 1.0 and r["tables_unclear"] == 4  # never "100 %" while meanings are guesses
    running = IndexManager.readiness({"status": "running", "phase": "relationships", "progress": 0.45, "table_count": 0}, "running", False)
    rdone = {s["stage"]: s["done"] for s in running["stages"]}
    assert rdone["profiled"] and not rdone["relationships_discovered"] and not rdone["indexed"]
    full = IndexManager.readiness({"status": "ready", "table_count": 3, "stats": {"uncertain_tables": 0, "confirmed_meanings": 3}},
                                  "ready", False)
    assert full["completion"] == 1.0


def test_incremental_reindex_encodes_only_changed_semantic_cards(manager, shop_path, monkeypatch):
    import sqlite3
    from core.rag import sentence_encoder
    from tests.conftest import build_index
    if not sentence_encoder.available():
        import pytest
        pytest.skip("sentence model not installed")
    engine, schema = build_index(manager, shop_path)
    encoded = []
    real = sentence_encoder.encode
    monkeypatch.setattr(sentence_encoder, "encode", lambda texts, *a, **k: (encoded.append(list(texts)), real(texts, *a, **k))[1])
    con = sqlite3.connect(shop_path)
    con.execute("ALTER TABLE customers ADD COLUMN loyalty_tier TEXT")
    con.commit()
    con.close()
    engine, schema = build_index(manager, shop_path)
    cards = [c for batch in encoded for c in batch]
    assert cards and all("customers" in c.lower() or "customer" in c.lower() for c in cards), cards
    assert len(cards) < len(schema.tables)


def test_an_unreadable_database_fails_indexing_instead_of_reporting_ready(tmp_path, monkeypatch):
    import sqlite3
    from core import db_connector
    from core.rag import embeddings, indexer, profiler
    from core.rag.vector_store import VectorStore
    p = tmp_path / "t.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE a (id INTEGER PRIMARY KEY, v TEXT); CREATE TABLE b (id INTEGER PRIMARY KEY, a_id INTEGER);"
                      "INSERT INTO a VALUES (1,'x'); INSERT INTO b VALUES (1,1);")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    schema = db_connector.introspect_schema(engine)
    mgr = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    real = profiler.profile_table
    monkeypatch.setattr(profiler, "profile_table", lambda *a, **k: {"sampled_rows": 0, "error": "file is not a database", "columns": {}})
    st = mgr.ensure(1, "k", engine, schema, label="t", db_type="sqlite", wait=True)
    assert st["state"] == "failed" and "could not be read" in st["error"]
    # one unreadable table of two: ready, but degraded and saying so
    monkeypatch.setattr(profiler, "profile_table", lambda eng, t, *a, **k: real(eng, t, *a, **k) if t == "a" else
                        {"sampled_rows": 0, "error": "permission denied", "columns": {}})
    st = mgr.ensure(1, "k", engine, schema, label="t", db_type="sqlite", wait=True, force=True)
    assert st["state"] == "ready" and st["degraded"] and "could not be read" in st["message"]
    db_connector.dispose_engine(engine)
