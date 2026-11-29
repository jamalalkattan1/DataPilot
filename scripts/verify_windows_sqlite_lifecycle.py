"""Run this on Windows to verify the SQLite file-lock fix on a real NTFS filesystem:

    .\\.venv\\Scripts\\python.exe scripts\\verify_windows_sqlite_lifecycle.py

Repeats connect -> introspect -> query -> index -> disconnect -> delete for many cycles, with the file removed
immediately afterwards. Any WinError 32 / PermissionError is reported and the script exits non-zero."""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["EMBEDDING_PROVIDER"] = "local"

from core import db_connector, query_executor  # noqa: E402
from core.rag import embeddings, indexer  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402
from evaluation import databases  # noqa: E402


def main(cycles=25):
    work = tempfile.mkdtemp(prefix="dp_win_")
    store = VectorStore(os.path.join(work, "v.db"))
    mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    failures = 0
    for i in range(cycles):
        path = databases.build_shop_db(os.path.join(work, f"shop_{i}.db"))
        engine = db_connector.connect("sqlite", sqlite_path=path)
        schema = db_connector.introspect_schema(engine)
        mgr.ensure(1, f"k{i}", engine, schema, label="sqlite:t", db_type="sqlite", wait=True)
        query_executor.execute_query(engine, "SELECT COUNT(*) FROM customers", 5, 10)
        db_connector.dispose_engine(engine)
        for attempt in range(3):
            try:
                os.remove(path)
                break
            except PermissionError as exc:
                time.sleep(0.2)
                if attempt == 2:
                    failures += 1
                    print(f"cycle {i}: could not delete database file: {exc}")
    print(f"{cycles} cycles, {failures} file-lock failures on {sys.platform}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
