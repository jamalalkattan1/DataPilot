"""Copy the single-file knowledge stores into per-tenant shards (Phase 5.4, ADR-002). The source files are opened read-only
and left unchanged; run it again safely (rows already copied are skipped). Then set STORAGE_LAYOUT=sharded.

    python scripts/migrate_to_shards.py                 # sources from config (VECTOR_STORE_PATH, ...), target SHARD_ROOT
    python scripts/migrate_to_shards.py --dry-run       # only report which shards would receive how many rows
"""
import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import Config  # noqa: E402
from core.storage import shards  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--root", default=Config.SHARD_ROOT)
    args = ap.parse_args(argv)
    from core.business_rules import RuleStore
    from core.feedback import FeedbackStore
    from core.query_cache import QueryCache
    from core.rag.vector_store import VectorStore
    sources = {"vector_index.db": Config.VECTOR_STORE_PATH, "query_cache.db": Config.QUERY_CACHE_PATH,
               "feedback_memory.db": Config.FEEDBACK_DB_PATH, "business_rules.db": Config.BUSINESS_RULES_DB_PATH}
    if args.dry_run:
        out = {}
        for name, path in sources.items():
            if not os.path.isfile(path):
                out[name] = "missing"
                continue
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                table, col = {"vector_index.db": ("vs_indexes", "user_id"), "query_cache.db": ("qcache", "tenant"),
                              "feedback_memory.db": ("fb_memory", "user_id"), "business_rules.db": ("business_rules", "tenant")}[name]
                try:
                    keys = [r[0] for r in con.execute(f"SELECT {col} FROM {table}")]
                except sqlite3.OperationalError:
                    keys = []
            finally:
                con.close()
            fn = shards.shard_for_user if col == "user_id" else shards.shard_for_tenant
            counts = {}
            for k in keys:
                s = fn(k) if k is not None else "x_none"
                counts[s] = counts.get(s, 0) + 1
            out[name] = counts
        print(json.dumps(out, indent=1))
        return 0
    report = shards.migrate_single_files(sources, args.root, {"vector_index.db": VectorStore, "query_cache.db": QueryCache,
                                                              "feedback_memory.db": FeedbackStore, "business_rules.db": RuleStore})
    print(json.dumps({"root": args.root, "rows_copied": report}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
