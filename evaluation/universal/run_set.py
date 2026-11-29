"""Scores a generated set (dev | validation | holdout2) with the same scorer as the frozen banking holdout.

    python evaluation/universal/run_set.py dev
holdout2 is single-use: a BURNED marker is written and further runs need --allow-rerun."""
import argparse
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from evaluation.holdout import run_holdout as rh  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def aggregate(results):
    def tot(path, k):
        return sum(r[path][k] for r in results.values())

    def hits(path, cases="cases", pct="hit_pct"):
        return sum(round(r[path][pct] * r[path][cases] / 100) for r in results.values())
    nt, nc = tot("table_meaning", "cases"), tot("important_columns", "cases")
    nr, nq = tot("relationships", "found"), tot("retrieval", "cases")
    truth_n = tot("relationships", "truth")
    tp_p = sum(round(r["relationships"]["precision_pct"] * r["relationships"]["found"] / 100) for r in results.values() if r["relationships"]["found"])
    tp_r = sum(round(r["relationships"]["recall_pct"] * r["relationships"]["truth"] / 100) for r in results.values())
    wt = tot("table_meaning", "confidently_wrong")
    ab = tot("table_meaning", "abstained")
    out = {
        "tables": nt, "table_accuracy_pct": rh.pct(hits("table_meaning"), nt), "table_coverage_pct": rh.pct(nt - ab, nt),
        "table_accuracy_when_answered_pct": rh.pct(hits("table_meaning"), nt - ab), "table_confidently_wrong": wt, "table_abstained": ab,
        "table_correct_confident": tot("table_meaning", "correct_confident"), "table_correct_low_confidence": tot("table_meaning", "correct_low_confidence"),
        "table_wrong_in_confident_state": tot("table_meaning", "wrong_in_confident_state"),
        "important_columns": nc, "column_accuracy_pct": rh.pct(hits("important_columns"), nc),
        "column_coverage_pct": rh.pct(nc - tot("important_columns", "abstained"), nc), "column_confidently_wrong": tot("important_columns", "confidently_wrong"),
        "relationship_precision_pct": rh.pct(tp_p, nr), "relationship_recall_pct": rh.pct(tp_r, truth_n),
        "relationships_found": nr, "relationships_truth": truth_n,
        "retrieval_all_required_pct": rh.pct(sum(round(r["retrieval"]["all_required_pct"] * r["retrieval"]["cases"] / 100) for r in results.values()), nq),
        "retrieval_table_recall": round(sum(r["retrieval"]["table_recall"] * r["retrieval"]["cases"] for r in results.values()) / nq, 3),
        "retrieval_table_precision": round(sum(r["retrieval"]["table_precision"] * r["retrieval"]["cases"] for r in results.values()) / nq, 3),
        "semantic_modes": sorted({str(r.get("semantic_mode")) for r in results.values()}),
        "llm_calls_while_indexing": sum(r.get("llm_calls_while_indexing", 0) for r in results.values()),
        "retrieval_mrr": round(sum(r["retrieval"]["mrr"] * r["retrieval"]["cases"] for r in results.values()) / nq, 3),
    }
    # Directive metric names (docs/EVALUATION.md); None = not measured (labels absent), never estimated.
    out["table_semantic_accuracy_pct"] = out["table_accuracy_when_answered_pct"]
    out["table_semantic_recall_pct"] = out["table_accuracy_pct"]
    roles = [r["column_roles"] for r in results.values() if r.get("column_roles")]
    out["column_semantic_accuracy_pct"] = rh.pct(sum(x["correct"] for x in roles), sum(x["committed"] for x in roles)) if roles else None
    out["column_semantic_recall_pct"] = rh.pct(sum(x["correct"] for x in roles), sum(x["cases"] for x in roles)) if roles else None
    out["column_role_cases"] = sum(x["cases"] for x in roles)
    cls = [r["relationship_classification"] for r in results.values() if r.get("relationship_classification", {}).get("cases")]
    out["relationship_classification_accuracy_pct"] = rh.pct(sum(x["correct"] for x in cls), sum(x["cases"] for x in cls)) if cls else None
    out["relationship_classification_cases"] = sum(x["cases"] for x in cls)
    colq = [r["retrieval"] for r in results.values() if r["retrieval"].get("required_columns_cases")]
    out["required_columns_coverage_pct"] = (rh.pct(sum(round(x["all_required_columns_pct"] * x["required_columns_cases"] / 100) for x in colq),
                                                   sum(x["required_columns_cases"] for x in colq)) if colq else None)
    out["required_columns_cases"] = sum(x["required_columns_cases"] for x in colq)
    out["schema_rag_recall_at_k_pct"] = round(100 * out["retrieval_table_recall"], 1)
    out["semantic_retrieval_precision_pct"] = round(100 * out["retrieval_table_precision"], 1)
    out["required_tables_coverage_pct"] = out["retrieval_all_required_pct"]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("set", choices=["dev", "validation", "holdout2"])
    ap.add_argument("--allow-rerun", action="store_true")
    ap.add_argument("--detail", action="store_true")
    a = ap.parse_args()
    d = os.path.join(HERE, "data", a.set)
    res_dir = os.path.join(HERE, "results")
    os.makedirs(res_dir, exist_ok=True)
    marker = os.path.join(res_dir, f"{a.set}.BURNED.json")
    if a.set == "holdout2" and os.path.exists(marker) and not a.allow_rerun:
        sys.exit("holdout2 already evaluated; results must not guide tuning. --allow-rerun only to re-verify.")
    manifest = json.load(open(os.path.join(d, "MANIFEST.json")))
    for n, m in manifest.items():
        if rh.sha(os.path.join(d, f"{n}.db")) != m["db_sha256"] or rh.sha(os.path.join(d, f"{n}.truth.json")) != m["truth_sha256"]:
            sys.exit(f"checksum mismatch for {n}")
    work = tempfile.mkdtemp(prefix="uset_")
    results = {n: rh.score_db(n, work, d) for n in manifest}
    summary = aggregate(results)
    out = {"set": a.set, "summary": summary, "manifest": manifest, "databases": results}
    json.dump(out, open(os.path.join(res_dir, f"{a.set}{'_rerun' if os.path.exists(marker) else ''}.json"), "w"), indent=1, default=str)
    if a.set == "holdout2" and not os.path.exists(marker):
        json.dump({"evaluated": True}, open(marker, "w"))
    print(json.dumps(summary, indent=1))
    if a.detail:
        for n, r in results.items():
            print("##", n)
            for x in r["table_meaning"]["detail"]:
                if not x["hit"]:
                    print("  T", x["table"], "|", x["meaning"], "|", x["state"], "WRONG" if x["confidently_wrong"] else "abstain")
            for x in r["important_columns"]["detail"]:
                if not x["hit"]:
                    print("  C", x["column"], x["expected"], "->", x["got"], x["state"])
            print("  rel extra", r["relationships"]["extra"], "missed", r["relationships"]["missed"])
            for x in r["retrieval"]["detail"]:
                if x["missing"]:
                    print("  R", x["question"], x["missing"])


if __name__ == "__main__":
    main()
