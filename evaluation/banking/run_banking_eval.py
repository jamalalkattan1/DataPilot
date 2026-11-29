"""Independent banking-inspired evaluation against the real DataPilot engine (no LLM).

    python evaluation/banking/run_banking_eval.py --style abbrev --seed 11 --split dev --out <dir>

Measures table understanding, relationship discovery, retrieval, reference-SQL validation/execution and
independent recomputation of two financial results. Natural-language -> SQL accuracy needs a live LLM and is
reported as NOT RUN here. Each (style, seed) is one dataset; `split` is a label recorded in the report."""
import argparse
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("EMBEDDING_PROVIDER", "local")
os.environ["LLM_PROVIDER"] = "none"

from config import Config  # noqa: E402
from core import db_connector, query_executor  # noqa: E402
from core.rag import concepts, embeddings, indexer, retriever  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402
from core.sql_validator import validate_query  # noqa: E402
from evaluation.banking import gen_banking as g  # noqa: E402


def pct(a, b):
    return round(100.0 * a / b, 1) if b else None


def copy_to_server(db_path, kind, conn_args):
    """Loads the generated SQLite database into a real PostgreSQL / MySQL server (all existing tables dropped first)."""
    import sqlite3
    from sqlalchemy import text
    src = sqlite3.connect(db_path)
    eng = db_connector.connect(kind, **conn_args)
    num = {"INTEGER": "BIGINT", "REAL": "DOUBLE PRECISION" if kind == "postgresql" else "DOUBLE", "TEXT": "VARCHAR(255)" if kind != "postgresql" else "TEXT"}
    tables = [r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    with eng.begin() as c:
        if kind == "postgresql":
            c.execute(text("DROP SCHEMA public CASCADE")); c.execute(text("CREATE SCHEMA public"))
        else:
            c.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            for t in [r[0] for r in c.execute(text("SHOW TABLES"))]:
                c.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
            c.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        q = '"' if kind == "postgresql" else "`"
        fks = []
        for t in tables:
            info = list(src.execute(f"PRAGMA table_info({t})"))
            def ctype(r):
                declared = r[2].upper()
                if declared in ("INTEGER", "REAL"):
                    bad = src.execute(f"SELECT 1 FROM {t} WHERE {r[1]} IS NOT NULL AND typeof({r[1]}) = 'text' LIMIT 1").fetchone()
                    if bad:
                        return "VARCHAR(255)" if kind != "postgresql" else "TEXT"
                return num.get(declared, "VARCHAR(255)")
            cols = ", ".join(f"{q}{r[1]}{q} {ctype(r)}" for r in info)
            pk = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]
            if pk:
                cols += ", PRIMARY KEY (" + ", ".join(f"{q}{x}{q}" for x in pk) + ")"
            c.execute(text(f"CREATE TABLE {q}{t}{q} ({cols})"))
            for fk in src.execute(f"PRAGMA foreign_key_list({t})"):
                fks.append((t, fk[3], fk[2], fk[4]))
        for t in tables:
            names = [r[1] for r in src.execute(f"PRAGMA table_info({t})")]
            rows = src.execute(f"SELECT * FROM {t}").fetchall()
            for i in range(0, len(rows), 2000):
                c.execute(text(f"INSERT INTO {q}{t}{q} ({', '.join(q + x + q for x in names)}) VALUES ({', '.join(':' + x for x in names)})"),
                          [dict(zip(names, r)) for r in rows[i:i + 2000]])
        for t, col, rt, rc in fks:
            c.execute(text(f"ALTER TABLE {q}{t}{q} ADD FOREIGN KEY ({q}{col}{q}) REFERENCES {q}{rt}{q} ({q}{rc}{q})"))
    return eng


def run(style, seed, split, out_dir, scale=1.0, server=None):
    work = tempfile.mkdtemp(prefix="bank_eval_")
    db_path = os.path.join(work, "bank.db")
    n = g.build(db_path, style, seed, scale)
    store = VectorStore(os.path.join(work, "vec.db"))
    mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    if server:
        engine = copy_to_server(db_path, server[0], server[1])
    else:
        engine = db_connector.connect("sqlite", sqlite_path=db_path)
    schema = db_connector.introspect_schema(engine)
    t0 = time.time()
    mgr.ensure(1, "bank", engine, schema, label="sqlite:bank", db_type="sqlite", wait=True)
    index_s = round(time.time() - t0, 2)
    idx = store.get_index(1, "bank")
    res = {"engine": server[0] if server else "sqlite", "split": split, "style": style, "seed": seed, "scale": scale, "tables": len(schema.tables),
           "rows": sum(db_connector.row_count(engine, t) for t in schema.tables) if hasattr(db_connector, "row_count") else None,
           "declared_foreign_keys": sum(len(i.get("foreign_keys", [])) for i in schema.tables.values()),
           "embeddings": "local hashing embedder", "llm": "none (not used)", "index_seconds": index_s, "cases": {}}

    docs = {d["table_name"]: d["payload"] for d in store.get_docs(1, idx["id"], doc_type="table")}
    hits, wrong, rows = 0, 0, []
    hyp_hits = 0
    for logical, (kws, excl) in g.MEANING.items():
        phys = n.T(logical)
        p = docs.get(phys, {})
        meaning = (p.get("meaning") or "").lower()
        abstained = meaning.startswith("unclear") or not meaning
        ok = (not abstained) and any(k in meaning for k in kws) and not any(k in meaning for k in excl)
        hyp_hits += ok and meaning.startswith("possibly")
        confident = not p.get("uncertain") and p.get("source") != "unclear" and not meaning.startswith(("unclear", "possibly"))
        hits += ok
        names_other_concept = any(spec["label"].lower() in meaning or meaning in spec["label"].lower() for spec in concepts.CONCEPTS.values()) and bool(meaning)
        is_wrong = (not ok) and confident and names_other_concept
        wrong += is_wrong
        rows.append({"table": phys, "logical": logical, "meaning": p.get("meaning"), "hit": ok, "confidently_wrong": is_wrong,
                     "abstained": abstained, "uninformative": (not ok) and not is_wrong})
    res["table_meaning"] = {"hit_pct": pct(hits, len(g.MEANING)), "cases": len(g.MEANING), "of_which_hypothesis_only": hyp_hits, "confidently_wrong": wrong, "wrong_definition": "confident meaning that names a different known concept", "detail": rows}

    truth = {(n.T(ct), n.C(ct, cc), n.T(pt), n.C(pt, pc)) for ct, cc, pt, pc in g.REL}
    found = set()
    verified = set()
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            verified.add((t, fk["column"], fk["ref_table"], fk["ref_column"]))
    inferred = [d["payload"] for d in store.get_docs(1, idx["id"], doc_type="relationship") if d["payload"].get("kind") == "inferred"]
    for r in inferred:
        found.add((r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]))
    allrel = found | verified
    tp = truth & allrel
    res["relationships"] = {"truth": len(truth), "declared": len(verified), "inferred": len(found), "recall_pct": pct(len(tp), len(truth)),
                            "precision_pct": pct(len(allrel & truth), len(allrel)), "missed": sorted(truth - allrel),
                            "extra": sorted(allrel - truth)}

    qs = g.questions(n)
    r_rows, sql_ok, ctx_chars, rec = [], 0, [], []
    for q in qs:
        gold = {n.T(t) for t in q["gold"]}
        t1 = time.time()
        r = retriever.build_context(store, 1, "bank", schema, q["q"])
        ms = round((time.time() - t1) * 1000, 1)
        got = set(r.tables) | set(r.connectors)
        rec.append(len(gold & got) / len(gold))
        ctx_chars.append(len(r.context))
        r_rows.append({"id": q["id"], "gold": sorted(gold), "retrieved": sorted(got), "missing": sorted(gold - got), "context_chars": len(r.context), "ms": ms})
        try:
            vq = validate_query(q["sql"], schema=schema, dialect=schema.dialect, max_rows=Config.MAX_RESULT_ROWS)
            query_executor.execute_query(engine, vq.sql, 15, Config.MAX_RESULT_ROWS)
            sql_ok += 1
        except Exception as exc:  # noqa: BLE001
            r_rows[-1]["reference_sql_error"] = str(exc)[:200]
    per_table = [x["context_chars"] / max(1, len(x["retrieved"])) for x in r_rows]
    mean_ctx = sum(ctx_chars) / len(ctx_chars)
    est_full_annotated = round(sum(per_table) / len(per_table) * len(schema.tables))
    res["context_cost"] = {"full_ddl_chars_measured": len(schema.schema_text), "rag_context_chars_mean_measured": round(mean_ctx),
                           "annotated_full_schema_chars_ESTIMATE": est_full_annotated,
                           "rag_vs_annotated_full_pct_ESTIMATE": round(100 * mean_ctx / est_full_annotated, 1),
                           "est_input_tokens_rag": round(mean_ctx / 4), "est_input_tokens_annotated_full_ESTIMATE": round(est_full_annotated / 4),
                           "note": "tokens estimated as chars/4; annotated-full is extrapolated from the mean annotated size per retrieved table; "
                                   "price per token is not assumed - multiply by your model's rate"}
    res["retrieval"] = {"cases": len(qs), "table_recall": round(sum(rec) / len(rec), 3),
                        "table_precision": round(sum(len(set(x["gold"]) & set(x["retrieved"])) / max(1, len(x["retrieved"])) for x in r_rows) / len(r_rows), 3),
                        "latency_ms_mean": round(sum(x["ms"] for x in r_rows) / len(r_rows), 1),
                        "all_required_tables_pct": pct(sum(1 for x in rec if x == 1.0), len(rec)),
                        "mean_context_chars": round(sum(ctx_chars) / len(ctx_chars)), "detail": r_rows}
    res["reference_sql"] = {"cases": len(qs), "validated_and_executed": sql_ok}

    import sqlite3
    class _Con:
        def execute(self, sql):
            from sqlalchemy import text as _t
            with engine.connect() as c:
                return type("R", (), {"fetchall": lambda s_, rows=c.execute(_t(sql)).fetchall(): [tuple(r) for r in rows],
                                      "fetchone": lambda s_, rows=None: None})()
    con = _Con() if server else sqlite3.connect(db_path)
    tx, ac = n.T("bank_transaction"), n.T("account")
    c = lambda t, col: n.C(t, col)
    ref = dict(con.execute(qs[2]["sql"]).fetchall())
    py = {}
    for amt, cur, typ, st, pd in (con.execute(f"SELECT {c('bank_transaction','amount')}, {c('bank_transaction','currency_code')}, {c('bank_transaction','txn_type')}, {c('bank_transaction','status')}, {c('bank_transaction','posting_date')} FROM {tx}") if not server else con.execute(f"SELECT {c('bank_transaction','amount')}, {c('bank_transaction','currency_code')}, {c('bank_transaction','txn_type')}, {c('bank_transaction','status')}, {c('bank_transaction','posting_date')} FROM {tx}").fetchall()):
        if typ == "TRANSFER" and st == "COMPLETED" and "2025-03-01" <= pd < "2025-04-01":
            py[cur] = py.get(cur, 0) + amt
    ok3 = all(abs(ref.get(k, 0) - v) < 0.01 for k, v in py.items()) and set(ref) == set(py)
    ref4 = dict(con.execute(qs[3]["sql"]).fetchall())
    py4 = {}
    for cur, bal in (con.execute(f"SELECT {c('account','currency_code')}, {c('account','ledger_balance')} FROM {ac}") if not server else con.execute(f"SELECT {c('account','currency_code')}, {c('account','ledger_balance')} FROM {ac}").fetchall()):
        py4[cur] = py4.get(cur, 0) + bal
    ok4 = all(abs(ref4[k] - py4[k]) < 0.01 for k in py4)
    dup = len(con.execute(f"SELECT {c('bank_transaction','account_id')}, {c('bank_transaction','amount')}, {c('bank_transaction','txn_date')} FROM {tx} GROUP BY 1,2,3 HAVING COUNT(*)>1").fetchall())
    res["financial_recomputation"] = {"completed_transfers_by_currency_matches_independent_calc": ok3,
                                      "ledger_balance_by_currency_matches_independent_calc": ok4,
                                      "duplicate_transaction_groups_present_in_data": dup, "cases": 2,
                                      "note": "validates the reference SQL and data, not an LLM"}
    res["nl_to_sql"] = "NOT RUN (requires live LLM)"
    os.makedirs(out_dir, exist_ok=True)
    suffix = f"_{server[0]}" if server else ""
    with open(os.path.join(out_dir, f"banking_{split}_{style}_{seed}{suffix}.json"), "w") as fh:
        json.dump(res, fh, indent=1, default=str)
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--style", default="abbrev")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--split", default="dev")
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--out", default=os.path.join(ROOT, "evaluation", "banking", "results"))
    ap.add_argument("--server", default="", help="kind:host:port:database:user:password (postgresql or mysql)")
    a = ap.parse_args()
    server = None
    if a.server:
        kind, host, port, database, user, pw = a.server.split(":")
        server = (kind, dict(host=host, port=port, database=database, username=user, password=pw))
    r = run(a.style, a.seed, a.split, a.out, a.scale, server)
    print(json.dumps({k: (v if k not in ("table_meaning", "retrieval", "relationships") else
                          {kk: vv for kk, vv in v.items() if kk not in ("detail",)}) for k, v in r.items() if k != "cases"}, indent=1, default=str))
