import numpy as np
import pytest

from core import llm_engine
from core.rag import documents, embeddings
from core.rag.vector_store import VectorStore, VectorStoreError
from tests.conftest import build_index


# ---------------------------------------------------------------- embeddings
def test_local_embeddings_are_deterministic_normalised_and_lexical():
    p = embeddings.local_provider()
    a = p.embed_documents(["customer master table", "order header amount"])
    b = p.embed_documents(["customer master table", "order header amount"])
    assert np.allclose(a, b) and np.allclose(np.linalg.norm(a, axis=1), 1.0, atol=1e-5)
    q = p.embed_query("which customers")
    assert (a @ q)[0] > (a @ q)[1]
    assert (p.embed_query("cst") @ p.embed_documents(["customer"])[0]) > 0.3


def test_provider_selection_is_always_local(monkeypatch, caplog):
    from config import Config
    for mode in ("auto", "local", ""):
        monkeypatch.setattr(Config, "EMBEDDING_PROVIDER", mode)
        assert embeddings.get_provider().kind == "local"
    monkeypatch.setattr(Config, "EMBEDDING_PROVIDER", "gemini")  # an older .env: ignored, never an external call
    with caplog.at_level("WARNING"):
        assert embeddings.get_provider().kind == "local"
    assert "not supported" in caplog.text
    assert embeddings.provider_from_id(embeddings.get_provider().id).id == embeddings.get_provider().id
    assert embeddings.provider_from_id("local-hash-v1:512").dim == 512


def test_an_index_id_from_an_external_embedding_service_is_not_used(monkeypatch):
    with pytest.raises(embeddings.EmbeddingError) as e:
        embeddings.provider_from_id("gemini:gemini-embedding-001:768")
    assert "rebuilt with local embeddings" in str(e.value)


# -------------------------------------------------------------- vector store
def _doc(key, text, vec, table="t"):
    return {"object_key": key, "doc_type": "table", "table_name": table, "text": text, "content_hash": key + text,
            "embedding": np.asarray(vec, dtype=np.float32)}


def test_store_isolation_between_users_and_connections(store):
    a = store.ensure_index(1, "conn", "A")
    b = store.ensure_index(2, "conn", "B")
    c = store.ensure_index(1, "other", "C")
    store.commit_build(1, a["id"], [_doc("table:secret", "salary confidential", [1, 0])], [], {}, [], {"status": "ready"})
    store.commit_build(2, b["id"], [_doc("table:public", "salary", [1, 0])], [], {}, [], {"status": "ready"})
    store.commit_build(1, c["id"], [_doc("table:c", "salary", [1, 0])], [], {}, [], {"status": "ready"})
    q = np.array([1, 0], dtype=np.float32)
    assert [k for k, _ in store.search_vectors(2, b["id"], q)] == ["table:public"]
    assert [k for k, _ in store.search_keywords(1, a["id"], "salary")] == ["table:secret"]
    for fn in (lambda: store.search_vectors(2, a["id"], q), lambda: store.search_keywords(2, a["id"], "salary"),
               lambda: store.get_docs(2, a["id"]), lambda: store.get_docs_for_tables(2, a["id"], ["t"]),
               lambda: store.commit_build(2, a["id"], [], [], {}, [], {})):
        with pytest.raises(VectorStoreError):
            fn()
    assert store.get_index(2, "other") is None
    store.put_definition(1, "conn", "table:x", "mine")
    assert store.list_definitions(2, "conn") == {}
    assert store.delete_index(1, "conn") and store.get_index(2, "conn") is not None


def test_commit_is_atomic(store):
    idx = store.ensure_index(1, "k")
    store.commit_build(1, idx["id"], [_doc("table:a", "alpha", [1, 0])], [], {}, [], {"status": "ready", "doc_count": 1})
    with pytest.raises(VectorStoreError):
        store.commit_build(1, idx["id"], [_doc("table:b", "beta", [0, 1])], ["table:a"], {}, [], {"nonsense_field": 1})
    assert set(store.doc_state(1, idx["id"])) == {"table:a"}
    assert store.get_index(1, "k")["doc_count"] == 1
    assert store.search_keywords(1, idx["id"], "alpha") and not store.search_keywords(1, idx["id"], "beta")


def test_upsert_delete_and_search_stay_in_sync(store):
    idx = store.ensure_index(1, "k")
    store.commit_build(1, idx["id"], [_doc("table:a", "alpha", [1, 0]), _doc("table:b", "beta", [0, 1])], [], {}, [], {})
    store.commit_build(1, idx["id"], [_doc("table:a", "gamma", [0, 1])], ["table:b"], {}, [], {})
    assert not store.search_keywords(1, idx["id"], "alpha") and store.search_keywords(1, idx["id"], "gamma")
    assert [k for k, _ in store.search_vectors(1, idx["id"], np.array([0, 1], dtype=np.float32))] == ["table:a"]


def test_interrupted_jobs_are_marked_failed(store):
    idx = store.ensure_index(1, "k")
    store.update_index(1, idx["id"], status="running")
    assert store.mark_interrupted() == 1
    row = store.get_index(1, "k")
    assert row["status"] == "failed" and "interrupted" in row["error"]


# ----------------------------------------------------------------- documents
def test_documents_cover_levels_and_label_evidence(manager, obf_path, store):
    engine, schema = build_index(manager, obf_path)
    idx = store.get_index(1, "k")
    docs = store.get_docs(1, idx["id"])
    types = {d["doc_type"] for d in docs}
    assert {"database", "table", "column", "relationship", "value_profile"} <= types
    keys = {d["object_key"] for d in docs}
    assert "table:TBL_CST_MST" in keys and "column:TBL_ORD_HDR.AMT_01" in keys
    assert any(k.startswith("rel:TBL_ORD_HDR.CST_NO->TBL_CST_MST.CST_NO") for k in keys)
    assert len(docs) > 30 and max(len(d["text"]) for d in docs) < 2500
    rel = next(d for d in docs if d["object_key"].startswith("rel:TBL_ORD_HDR"))
    assert rel["verification"] == "verified" and "declared foreign key" in rel["text"]
    col = next(d for d in docs if d["object_key"] == "column:TBL_ORD_HDR.AMT_01")
    assert col["verification"] == "mixed" and "inferred" in col["text"] and col["payload"]["table"] == "TBL_ORD_HDR"
    assert all(d["table_name"] in schema.tables or d["doc_type"] == "database" for d in docs)


def test_inferred_relationship_docs_say_not_verified(manager, obf_bare_path, store):
    build_index(manager, obf_bare_path)
    docs = store.get_docs(1, store.get_index(1, "k")["id"], doc_type="relationship")
    assert docs and all(d["verification"] == "inferred" and "not a declared foreign key" in d["text"] for d in docs)


def test_sensitive_values_and_credentials_never_reach_documents(manager, shop_path, store, tmp_path):
    build_index(manager, shop_path)
    blob = " ".join(d["text"] for d in store.get_docs(1, store.get_index(1, "k")["id"]))
    for secret in ("@example.com", "Haddad", "Omar", shop_path, "sqlite:///", "password"):
        assert secret not in blob


def test_document_hashes_are_stable(manager, shop_path, store):
    build_index(manager, shop_path)
    first = store.doc_state(1, store.get_index(1, "k")["id"])
    build_index(manager, shop_path, force=True)
    assert store.doc_state(1, store.get_index(1, "k")["id"]) == first
    assert documents.BUILDER_VERSION >= 1


def test_keyword_search_fallback_without_fts(manager, shop_path, store):
    build_index(manager, shop_path)
    idx = store.get_index(1, "k")
    store.fts_available = False
    hits = [k for k, _ in store.search_keywords(1, idx["id"], "carrier shipment")]
    assert "table:shipments" in hits[:3]
    with pytest.raises(VectorStoreError):
        store.search_keywords(2, idx["id"], "carrier")


def test_constraints_appear_in_table_documents(tmp_path, manager):
    import sqlite3
    path = str(tmp_path / "c.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, code TEXT UNIQUE, qty INTEGER CHECK (qty >= 0))")
    con.executemany("INSERT INTO t VALUES (?,?,?)", [(i, f"c{i}", i) for i in range(5)])
    con.commit()
    con.close()
    build_index(manager, path)
    text = manager.store.get_docs(1, manager.store.get_index(1, "k")["id"], keys=["table:t"])[0]["text"]
    assert "Unique constraints: code" in text and "Check constraints: qty >= 0" in text
