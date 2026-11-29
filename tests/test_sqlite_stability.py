"""SQLite production stability for the knowledge added on 2026-11-14: the understanding index, history knowledge and company
documents survive a restart (new store objects on the same files, nothing recomputed), and concurrent writers and readers neither
lock each other out nor lose or mix records."""
import threading

import pytest

from config import Config
from core import db_connector
from core.rag import company_docs, embeddings, history_knowledge, indexer
from core.rag.vector_store import VectorStore
from tests.test_understanding_9_10_integration import OPAQUE, _db


def test_understanding_index_survives_a_restart_without_reindexing(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", True)
    _db(tmp_path / "k.db", OPAQUE)
    eng = db_connector.connect("sqlite", sqlite_path=str(tmp_path / "k.db"))
    schema = db_connector.introspect_schema(eng)
    m1 = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    m1.ensure(1, "k", eng, schema, label="x", db_type="sqlite", force=True, wait=True)
    row1 = m1.store.get_index(1, "k")
    meanings1 = {t: s["semantics"]["table"].get("meaning") for t, s in m1.store.load_table_states(1, row1["id"]).items()}
    # "restart": new objects on the same files; the index is reused as it is (same id, same data meanings, ready)
    m2 = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    st = m2.ensure(1, "k", eng, schema, label="x", db_type="sqlite", wait=True)
    row2 = m2.store.get_index(1, "k")
    assert st.get("state") == "ready" and row2["id"] == row1["id"]
    meanings2 = {t: s["semantics"]["table"].get("meaning") for t, s in m2.store.load_table_states(1, row2["id"]).items()}
    assert meanings2 == meanings1 and meanings1["t_b"].startswith("sales order")
    db_connector.dispose_engine(eng)


def test_history_and_documents_survive_a_restart(tmp_path):
    hp, dp = str(tmp_path / "h.db"), str(tmp_path / "d.db")
    h1 = history_knowledge.HistoryStore(hp)
    h1.record(1, "k", 7, question="What is the total revenue by country?", sql="SELECT 1", status="ok")
    d1 = company_docs.DocStore(dp)
    d1.ingest(1, "policy.md", b"Net revenue is the payment amount minus refunds.", connection_key="k")
    h2, d2 = history_knowledge.HistoryStore(hp), company_docs.DocStore(dp)
    assert h2.search(1, "k", "revenue by country")[0]["question"] == "What is the total revenue by country?"
    assert d2.search(1, "k", "how is net revenue defined")[0]["filename"] == "policy.md"


@pytest.mark.parametrize("threads,per_thread", [(8, 25)])
def test_concurrent_writers_and_readers_lose_and_mix_nothing(tmp_path, threads, per_thread):
    hs = history_knowledge.HistoryStore(str(tmp_path / "h.db"))
    ds = company_docs.DocStore(str(tmp_path / "d.db"))
    errors = []

    def work(n):
        try:
            for i in range(per_thread):
                hs.record(n, "k", n, question=f"tenant {n} question number {i} about revenue", sql=f"SELECT {i}", status="ok", embed=False)
                hs.search(n, "k", "revenue question")
            ds.ingest(n, f"doc{n}.md", f"Tenant {n} glossary: key account means more than {n} orders.".encode(), connection_key="k")
            ds.search(n, "k", "what is a key account")
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    ts = [threading.Thread(target=work, args=(n,)) for n in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not errors, errors[:3]
    for n in range(threads):
        rows = hs.list(n, "k", limit=1000)
        assert len(rows) == per_thread and all(r["question"].startswith(f"tenant {n} ") for r in rows)
        docs = ds.search(n, "k", "what is a key account")
        assert docs and all(f"Tenant {n} " in d["text"] for d in docs)
