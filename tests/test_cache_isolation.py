from core import data_protection, db_connector
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore
import os


def test_retrieval_cache_does_not_leak_hidden_columns_between_views(tmp_path):
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample_databases", "demo_company.db")
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    store = VectorStore(str(tmp_path / "v.db"))
    mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    mgr.ensure(1, "k", engine, schema, label="sqlite:k", db_type="sqlite", wait=True)
    index = store.get_index(1, "k")
    full = retriever._bags(store, 1, index, schema)
    hidden = {("employees", "salary")}
    view = data_protection.FilteredStore(store, set(), hidden, hidden)
    assert view.token != getattr(store, "token", id(store))
    filtered = retriever._bags(view, 1, index, schema)
    assert filtered is not full
    assert "monetary" in full["Employees"]
    assert "monetary" not in filtered["Employees"]
