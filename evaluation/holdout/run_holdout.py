"""Runs the frozen holdout family ONCE. Refuses to run again (a burn marker is written next to the results) unless
--allow-rerun is given, in which case the rerun is recorded as such and the numbers must not be used to tune the engine.

    python evaluation/holdout/run_holdout.py --out evaluation/holdout/results"""
import argparse
import hashlib
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
if os.environ.get("DATAPILOT_EVAL_LLM") != "1":
    os.environ["LLM_PROVIDER"] = "none"  # heuristic evaluation is strictly offline; the LLM evaluation keeps the configured keys

from core import db_connector  # noqa: E402
from core.rag import embeddings, indexer, retriever  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402

FROZEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frozen")


def pct(a, b):
    return round(100.0 * a / b, 1) if b else None


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def fin_equivalent(expected, got):
    if got == expected:
        return True
    return expected == "monetary_amount" and bool(got) and got.endswith("_amount") or (expected == "monetary_amount" and got == "monetary_amount")


def _singular_words(text: str) -> str:
    """'Policies' -> 'policy', 'Claims' -> 'claim': plural forms of a truth keyword count as the keyword."""
    out = []
    for w in text.lower().split():
        if len(w) > 4 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return " ".join(out)


def meaning_hit(meaning: str, kws) -> bool:
    """A truth keyword appears in the engine's reading (substring, as before), also when the reading uses its plural."""
    m = meaning.lower()
    return any(k in m for k in kws) or any(_singular_words(k) in _singular_words(m) for k in kws)


def score_db(name, workdir, frozen=FROZEN, truth_dir=None, prebuilt=None):
    """Indexes the database and scores the index against the truth. `prebuilt` = {"store", "engine", "schema", "key", "usage"}
    scores an index that was already built (one connection, one index for every metric: evaluation/banking_cards_full); without it
    the behaviour is unchanged."""
    truth = json.load(open(os.path.join(truth_dir or frozen, f"{name}.truth.json")))
    from core import llm_engine
    if prebuilt:
        engine, schema, store = prebuilt["engine"], prebuilt["schema"], prebuilt["store"]
        index_key = prebuilt["key"]
        idx = store.get_index(1, index_key)
        usage = dict(prebuilt.get("usage") or {})
    else:
        index_key = name
        db_path = os.path.join(frozen, f"{name}.db")
        engine = db_connector.connect("sqlite", sqlite_path=db_path)
        schema = db_connector.introspect_schema(engine)
        store = VectorStore(os.path.join(workdir, f"{name}.vec"))
        use_llm = os.environ.get("DATAPILOT_EVAL_LLM") == "1"
        mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: use_llm)
        before = llm_engine.process_totals()  # process-wide: indexing runs in a worker thread (per-thread usage would read 0)
        mgr.ensure(1, name, engine, schema, label=f"sqlite:{name}", db_type="sqlite", wait=True)
        idx = store.get_index(1, name)
        after = llm_engine.process_totals()
        usage = {k: after[k] - before[k] for k in ("calls", "prompt_tokens", "output_tokens", "reasoning_tokens")}
        usage["providers"] = [k for k, v in after["by_provider"].items() if v["calls"] > before["by_provider"].get(k, {}).get("calls", 0)]
    tdocs = {x["table_name"]: x["payload"] for x in store.get_docs(1, idx["id"], doc_type="table")}
    cdocs = {(x["table_name"], x["column_name"]): x["payload"] for x in store.get_docs(1, idx["id"], doc_type="column")}
    # Proof of which path ran: the indexer's semantic mode and the LLM calls made while indexing (0 in heuristic mode).
    res = {"database": name, "tables": len(schema.tables), "semantic_mode": idx.get("semantic_mode") if idx else None,
           "llm_calls_while_indexing": usage.get("calls", 0), "llm_providers": sorted(set(usage.get("providers") or [])),
           "llm_tokens": {k: usage.get(k, 0) for k in ("prompt_tokens", "output_tokens", "reasoning_tokens")}}

    rows = []
    for t, kws in truth["tables"].items():
        p = tdocs.get(t, {})
        meaning = (p.get("meaning") or "").lower()
        abstained = meaning.startswith("unclear") or not meaning
        hit = (not abstained) and meaning_hit(meaning, kws)
        confident = not abstained and not p.get("uncertain") and not meaning.startswith("possibly")
        conf_state = p.get("state") in ("high", "medium", "verified")
        rows.append({"table": t, "meaning": p.get("meaning"), "state": p.get("state"), "hit": hit, "abstained": abstained,
                     "confidently_wrong": (not hit) and confident, "confident_state": conf_state,
                     "correct_confident": hit and conf_state, "correct_low": hit and not conf_state,
                     "wrong_confident_state": (not hit) and conf_state and not abstained})
    res["table_meaning"] = {"cases": len(rows), "hit_pct": pct(sum(r["hit"] for r in rows), len(rows)),
                            "abstained": sum(r["abstained"] for r in rows), "confidently_wrong": sum(r["confidently_wrong"] for r in rows),
                            "correct_confident": sum(r["correct_confident"] for r in rows), "correct_low_confidence": sum(r["correct_low"] for r in rows),
                            "wrong_in_confident_state": sum(r["wrong_confident_state"] for r in rows), "detail": rows}

    crow = []
    for key, expected in truth["columns"].items():
        t, c = key.split(".")
        p = cdocs.get((t, c), {})
        got = p.get("fin_type")
        state = p.get("fin_state")
        abstained = (not got) or "unresolved" in str(got) or state in ("low", "unknown")
        hit = fin_equivalent(expected, got) and not abstained
        crow.append({"column": key, "expected": expected, "got": got, "state": state, "hit": hit, "abstained": abstained,
                     "confidently_wrong": (not hit) and (not abstained)})
    res["important_columns"] = {"cases": len(crow), "hit_pct": pct(sum(r["hit"] for r in crow), len(crow)), "abstained": sum(r["abstained"] for r in crow),
                                "confidently_wrong": sum(r["confidently_wrong"] for r in crow), "detail": crow}

    truthrels = {tuple(x) for x in truth["relationships"]}
    found = {}
    for x in store.get_docs(1, idx["id"], doc_type="relationship"):
        r = x["payload"]
        found[(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"])] = r.get("tier") or r.get("kind")
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            found.setdefault((t, fk["column"], fk["ref_table"], fk["ref_column"]), "declared")
    tp = truthrels & set(found)
    by_tier = {}
    for k, tier in found.items():
        b = by_tier.setdefault(tier, {"found": 0, "correct": 0})
        b["found"] += 1
        b["correct"] += k in truthrels
    res["relationships"] = {"truth": len(truthrels), "declared_fks": sum(1 for v in found.values() if v == "declared"), "found": len(found),
                            "precision_pct": pct(len(tp), len(found)), "recall_pct": pct(len(tp), len(truthrels)),
                            "by_tier": {k: {**v, "precision_pct": pct(v["correct"], v["found"])} for k, v in by_tier.items()},
                            "missed": sorted(truthrels - set(found)), "extra": sorted(set(found) - truthrels)}

    qrows = []
    for item in truth["questions"]:
        q, gold, difficulty = item[0], [t.lower() for t in item[1]], item[2]  # SQL identifiers: compared case-insensitively
        gold_cols = item[3] if len(item) > 3 else []  # truth v2: required columns "table.column"
        r = retriever.build_context(store, 1, index_key, schema, q)
        got = {t.lower() for t in r.tables} | {t.lower() for t in r.connectors}
        ranked = [t.lower() for t in r.tables] + [t.lower() for t in r.connectors if t not in r.tables]
        rr = next((1 / (i + 1) for i, t in enumerate(ranked) if t in gold), 0.0)
        row = {"question": q, "difficulty": difficulty, "gold": gold, "missing": sorted(set(gold) - got), "retrieved": len(got),
               "irrelevant": len(got - set(gold)), "mrr": rr, "precision": len(set(gold) & got) / max(1, len(got)),
               "recall": len(set(gold) & got) / len(gold), "all_required": set(gold) <= got}
        if gold_cols:
            included = {f"{t}.{c}".lower() for t, cols in (r.columns_included or {}).items() for c in (cols or [])}
            row.update(gold_columns=gold_cols, missing_columns=sorted(c for c in gold_cols if c.lower() not in included),
                       all_required_columns=all(c.lower() in included for c in gold_cols))
        qrows.append(row)
    # --- truth v2 (cycle 2): measured only where the truth carries the labels; a missing label is "not measured", never estimated.
    kinds = truth.get("column_kinds") or {}
    if kinds:
        crows = []
        for key, kind in kinds.items():
            t, c = key.split(".", 1)
            role = (cdocs.get((t, c)) or {}).get("role")
            committed = bool(role) and role != "unknown"
            ok = committed and role in ROLE_ACCEPT.get(kind, ())
            crows.append({"column": key, "kind": kind, "role": role, "committed": committed, "correct": ok})
        n, k, m = len(crows), sum(r["committed"] for r in crows), sum(r["correct"] for r in crows)
        res["column_roles"] = {"cases": n, "committed": k, "correct": m, "accuracy_pct": pct(m, k), "recall_pct": pct(m, n),
                               "errors": [r for r in crows if not r["correct"]][:60]}
    rel_docs = {(x["payload"]["child_table"], x["payload"]["child_column"], x["payload"]["parent_table"], x["payload"]["parent_column"]):
                x["payload"] for x in store.get_docs(1, idx["id"], doc_type="relationship")}
    cls_rows = []
    for key in sorted(truthrels & set(rel_docs)):
        got_card = str(rel_docs[key].get("cardinality") or "").lower().replace("_", "-")
        expected = _true_cardinality(engine, key)
        if expected:
            cls_rows.append({"relationship": list(key), "expected": expected, "got": got_card or None, "correct": got_card == expected})
    res["relationship_classification"] = {"cases": len(cls_rows), "correct": sum(r["correct"] for r in cls_rows),
                                          "accuracy_pct": pct(sum(r["correct"] for r in cls_rows), len(cls_rows)),
                                          "errors": [r for r in cls_rows if not r["correct"]][:40]}
    res["retrieval"] = {"cases": len(qrows), "table_recall": round(sum(r["recall"] for r in qrows) / len(qrows), 3),
                        "table_precision": round(sum(r["precision"] for r in qrows) / len(qrows), 3), "mrr": round(sum(r["mrr"] for r in qrows) / len(qrows), 3),
                        "all_required_pct": pct(sum(r["all_required"] for r in qrows), len(qrows)),
                        "by_difficulty": {d_: pct(sum(r["all_required"] for r in qrows if r["difficulty"] == d_), sum(1 for r in qrows if r["difficulty"] == d_))
                                          for d_ in sorted({r["difficulty"] for r in qrows})}, "detail": qrows}
    col_q = [r for r in qrows if r.get("gold_columns")]
    if col_q:
        res["retrieval"]["required_columns_cases"] = len(col_q)
        res["retrieval"]["all_required_columns_pct"] = pct(sum(r["all_required_columns"] for r in col_q), len(col_q))
    return res


# Acceptable engine column roles per generator column kind (evaluation/universal/specgen.py). Fixed before any engine output on the
# new sets was inspected; the engine's role vocabulary is core/rag/semantics.ROLES.
ROLE_ACCEPT = {
    "pk": {"identifier"}, "fk": {"foreign_key", "identifier"}, "cat": {"category", "status", "flag", "code"}, "name": {"name", "text", "description"},
    "amt": {"monetary_amount", "measure"}, "bal": {"monetary_amount", "measure"}, "pct": {"percentage", "measure"},
    "date": {"date", "datetime"}, "ts": {"datetime", "date"}, "ccy": {"code", "category"}, "int": {"quantity", "count", "measure"},
    "txt": {"text", "description"}, "code": {"code", "identifier"},
    # added 2026-11-18 with the new generator kinds, before any engine output on holdout9: a person's name, a date that follows
    # another date, a line number inside a group (part of a composite key: an identifier or a small count)
    "person": {"name", "text"}, "after": {"date", "datetime"}, "seq": {"identifier", "code", "quantity", "count"},
}


def _true_cardinality(engine, key) -> str | None:
    """Cardinality of a true relationship, computed by the harness directly from the data (independent of the engine): many-to-one
    when a child value repeats, one-to-one when every non-null child value is distinct."""
    child_t, child_c, _parent_t, _parent_c = key
    q = db_connector.quote_ident
    try:
        with engine.connect() as conn:
            dup = conn.exec_driver_sql(f"SELECT 1 FROM {q(engine, child_t)} WHERE {q(engine, child_c)} IS NOT NULL "
                                       f"GROUP BY {q(engine, child_c)} HAVING COUNT(*) > 1 LIMIT 1").first()
    except Exception:  # noqa: BLE001 - not measurable for this pair
        return None
    return "many-to-one" if dup else "one-to-one"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "results"))
    ap.add_argument("--allow-rerun", action="store_true")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    marker = os.path.join(a.out, "BURNED.json")
    rerun = os.path.exists(marker)
    if rerun and not a.allow_rerun:
        sys.exit("Holdout already evaluated (BURNED.json). Results must not be used for tuning; pass --allow-rerun only to re-verify.")
    manifest = json.load(open(os.path.join(FROZEN, "MANIFEST.json")))
    for name, m in manifest.items():
        if sha(os.path.join(FROZEN, f"{name}.db")) != m["db_sha256"] or sha(os.path.join(FROZEN, f"{name}.truth.json")) != m["truth_sha256"]:
            sys.exit(f"Checksum mismatch for {name}: the frozen holdout was modified.")
    work = tempfile.mkdtemp(prefix="holdout_")
    results = {n: score_db(n, work) for n in manifest}
    tot = lambda path, k: sum(results[n][path][k] for n in results)  # noqa: E731
    summary = {
        "rerun": rerun, "manifest": manifest,
        "table_accuracy_pct": pct(sum(round(results[n]["table_meaning"]["hit_pct"] * results[n]["table_meaning"]["cases"] / 100) for n in results), tot("table_meaning", "cases")),
        "table_confidently_wrong": tot("table_meaning", "confidently_wrong"), "table_abstained": tot("table_meaning", "abstained"),
        "important_column_accuracy_pct": pct(sum(round(results[n]["important_columns"]["hit_pct"] * results[n]["important_columns"]["cases"] / 100) for n in results), tot("important_columns", "cases")),
        "important_column_confidently_wrong": tot("important_columns", "confidently_wrong"), "important_column_abstained": tot("important_columns", "abstained"),
        "relationship_precision_pct": pct(sum(round(results[n]["relationships"]["precision_pct"] * results[n]["relationships"]["found"] / 100) for n in results), tot("relationships", "found")),
        "relationship_recall_pct": pct(sum(round(results[n]["relationships"]["recall_pct"] * results[n]["relationships"]["truth"] / 100) for n in results), tot("relationships", "truth")),
        "retrieval_all_required_pct": pct(sum(round(results[n]["retrieval"]["all_required_pct"] * results[n]["retrieval"]["cases"] / 100) for n in results), tot("retrieval", "cases")),
        "note": "Author-built holdout, frozen by checksum, evaluated without a live LLM. Not an independent third-party benchmark.",
    }
    json.dump({"summary": summary, "databases": results}, open(os.path.join(a.out, "holdout_results_rerun.json" if rerun else "holdout_results.json"), "w"), indent=1, default=str)
    if not rerun:
        json.dump({"evaluated": True, "manifest": manifest}, open(marker, "w"), indent=1)
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
