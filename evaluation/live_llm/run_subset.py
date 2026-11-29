"""Re-run a named subset of benchmark questions with the current code, under the same conditions as a full run (seeded, query cache
off, optional documentation import), and compare with a previous full run's rows for the same questions.

    python evaluation/live_llm/run_subset.py --fresh-dir evaluation/external/bird_dev --ids q1531,q128 --compare c5_13_candidate3_bird_dev --out <dir>

Used when a code change provably affects only some questions (e.g. it changes a function's output only for them): the other
questions' results are unchanged because seeded, cache-free generation is deterministic for identical inputs."""
import argparse
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from config import Config  # noqa: E402
from core import db_connector, llm_engine  # noqa: E402
from core.rag import embeddings, indexer  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402
from evaluation.live_llm import run_live_eval as R, suites as S  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh-dir", required=True)
    ap.add_argument("--ids", required=True)
    ap.add_argument("--compare", required=True)
    ap.add_argument("--provider", default="ollama:qwen2.5-coder:3b")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    Config.LLM_PROVIDER = a.provider
    Config.LLM_FALLBACK_PROVIDERS = ""
    Config.QUERY_CACHE_ENABLED = False
    os.environ["DATAPILOT_DISABLE_INDUSTRY_PACKS"] = "1"
    ids = set(a.ids.split(","))
    prev = {}
    for line in open(os.path.join(ROOT, "evaluation", "live_llm", "results", a.compare, "cases.jsonl"), encoding="utf-8"):
        c = json.loads(line)
        prev[(c["suite"].rsplit(":", 1)[-1], c["id"])] = c
    rows = []
    for suite in S.fresh_suites(os.path.abspath(a.fresh_dir)):
        path, qs = S.build(suite, tempfile.mkdtemp(), 11)
        qs = [q for q in qs if q["id"] in ids]
        if not qs:
            continue
        work = tempfile.mkdtemp(prefix="sub_")
        store = VectorStore(os.path.join(work, "vec.db"))
        mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
        engine = db_connector.connect("sqlite", sqlite_path=path)
        schema = db_connector.introspect_schema(engine)
        docs = os.path.join(os.path.dirname(path), "database_description")
        if os.environ.get("DATAPILOT_EVAL_DOCS") == "1" and os.path.isdir(docs):
            from core import doc_import
            doc_import.import_description_dir(store, 1, "bank", schema, docs)
        mgr.ensure(1, "bank", engine, schema, label=suite, db_type="sqlite", wait=True)
        for q in qs:
            r = R._case(q, path, engine, schema, mgr, {})
            p = prev.get((suite.rsplit(":", 1)[-1], q["id"]), {})
            rows.append({"suite": suite.rsplit(":", 1)[-1], "id": q["id"], "before_correct": bool(p.get("correct")),
                         "after_correct": bool(r.get("correct")), "before_sql": p.get("sql"), "after_sql": r.get("sql"),
                         "model_calls": (r.get("tokens") or {}).get("calls")})
        db_connector.dispose_engine(engine)
    os.makedirs(a.out, exist_ok=True)
    summary = {"questions": len(rows), "before_correct": sum(r["before_correct"] for r in rows),
               "after_correct": sum(r["after_correct"] for r in rows), "compared_with": a.compare, "code_version": R.code_version()}
    json.dump({"summary": summary, "rows": rows}, open(os.path.join(a.out, "subset.json"), "w"), indent=1, default=str)
    print(json.dumps(summary))
    for r in rows:
        print(r["suite"], r["id"], "before", r["before_correct"], "after", r["after_correct"])


if __name__ == "__main__":
    main()
