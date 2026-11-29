"""Acceptance report for the 13 mandatory metrics, computed from ONE independent evaluation result (a sealed holdout's
results/<name>.json written by its run_holdoutN.py evaluate), per dataset and overall.

    python evaluation/acceptance_report.py evaluation/holdout7/results/holdout7.json [--min-n 15] [--out docs/evidence/...md]

Rules (no metric is ever reported as passing without evidence):
  * every metric is computed per database from counts, with a Wilson 95 % confidence interval;
  * a metric PASSES only if EVERY database is >= 90 % AND has at least --min-n cases; otherwise FAIL, or INSUFFICIENT SAMPLE when
    the values are >= 90 % but a database has too few cases; a metric without data is NOT MEASURED;
  * the overall value is the micro average (all cases pooled); the macro average and the weakest database are shown too, so a
    failing database cannot hide behind the average.

Definitions (denominators):
  1 Relationship Recall            true relationships found / true relationships
  2 Relationship Precision         true relationships found / relationships the engine reported
  3 Relationship Classification    relationships with the correct cardinality / true relationships classified
  4 Table Semantic Accuracy        tables whose reading contains a truth keyword (plural-aware) / tables
  5 Table Semantic Recall          same numerator / all tables (abstentions count as misses)
  6 Column Semantic Accuracy       correct column roles / committed column roles
  7 Column Semantic Recall         correct column roles / labelled columns
  8 Schema RAG Recall@K            required tables retrieved / required tables (summed over questions)
  9 Required Tables Coverage       questions whose context contains every required table / answerable questions
 10 Required Columns Coverage      questions whose context contains every required column / answerable questions
 11 Semantic Retrieval Precision   retrieved tables that are required / retrieved tables
 12 NL-to-SQL Execution Success    answerable questions whose SQL executed / answerable questions
 13 SQL Result Correctness         answerable questions whose result equals the reference result (strict) / answerable questions"""
import argparse
import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

MIN_REQUIRED, TARGET = 90.0, 95.0
# Per-metric minimum: the STRICTER of the original master directive (every metric >= 90 %) and the later cycle-5 table
# (relationship recall >= 85 %, relationship precision >= 95 %, table semantics >= 85 %, RAG recall >= 90 %, required tables
# >= 90 %). Criteria are never weakened: 85 % targets stay at 90 %, relationship precision rises to 95 %.
METRIC_MIN = {2: 95.0}


def wilson(k: float, n: int, z: float = 1.96) -> tuple:
    if n <= 0:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(100 * max(0.0, c - h), 1), round(100 * min(1.0, c + h), 1))


def _pct_counts(pct, n):
    return (None, 0) if pct is None or not n else (round(pct * n / 100.0), int(n))


def _from_cases(path: str) -> dict:
    """Metrics 8-13 from the per-question records (exact counts, no rounding)."""
    m = {i: {} for i in range(8, 14)}

    def add(i, db, k, n):
        a, b = m[i].get(db, (0, 0))
        m[i][db] = (a + k, b + n)
    for line in open(path, encoding="utf-8"):
        c = json.loads(line)
        gold = {t.lower() for t in (c.get("gold_tables") or [])}
        if not gold:
            continue  # unanswerable question
        db = str(c.get("suite", "")).rsplit(":", 1)[-1]
        got = {t.lower() for t in (c.get("retrieved_tables") or [])}
        gcols = {x.lower() for x in (c.get("gold_columns") or [])}
        rcols = {x.lower() for x in (c.get("retrieved_columns") or [])}
        add(8, db, len(gold & got), len(gold))
        add(9, db, int(gold <= got), 1)
        if gcols:
            add(10, db, int(gcols <= rcols), 1)
        add(11, db, len(gold & got), len(got))
        add(12, db, int(bool(c.get("executed"))), 1)
        add(13, db, int(bool(c.get("correct"))), 1)
    return m


def collect(result: dict, holdout_dir: str, cases_path: str | None = None) -> dict:
    """{metric: {db: (k, n)}}"""
    from evaluation.holdout.run_holdout import meaning_hit
    m = {i: {} for i in range(1, 14)}
    for db, d in (result.get("databases") or {}).items():
        rel = d.get("relationships") or {}
        if rel.get("truth"):
            m[1][db] = _pct_counts(rel.get("recall_pct"), rel["truth"])
        if rel.get("found"):
            m[2][db] = _pct_counts(rel.get("precision_pct"), rel["found"])
        rc = d.get("relationship_classification") or {}
        if rc.get("cases"):
            m[3][db] = (rc.get("correct", 0), rc["cases"])
        tm = d.get("table_meaning") or {}
        detail = tm.get("detail") or []
        if detail:
            truth_path = os.path.join(holdout_dir, "truth", f"{db}.truth.json")
            truth = json.load(open(truth_path))["tables"] if os.path.exists(truth_path) else {}
            hits = 0
            for x in detail:
                meaning = (x.get("meaning") or "").lower()
                kws = truth.get(x["table"]) or truth.get(x["table"].lower()) or []
                hits += int(bool(meaning) and not meaning.startswith("unclear") and meaning_hit(meaning, kws)) if kws else int(bool(x.get("hit")))
            m[4][db] = (hits, len(detail))
            m[5][db] = (hits, len(detail))
        cr = d.get("column_roles") or {}
        if cr.get("committed"):
            m[6][db] = (cr.get("correct", 0), cr["committed"])
        if cr.get("cases"):
            m[7][db] = (cr.get("correct", 0), cr["cases"])
    for db, v in (result.get("nl2sql_by_db") or {}).items():
        r = v.get("retrieval") or {}
        q = r.get("questions") or 0
        if q:
            m[8][db] = (r.get("_req_tables_found"), r.get("_req_tables_total")) if r.get("_req_tables_total") else _pct_counts(r.get("rag_table_recall_pct"), q)
            m[9][db] = _pct_counts(r.get("required_tables_coverage_pct"), q)
            m[10][db] = _pct_counts(r.get("required_columns_coverage_pct"), r.get("required_columns_questions") or q)
            m[11][db] = _pct_counts(r.get("retrieval_table_precision_pct"), q)
        ans = v.get("answerable") or 0
        if ans:
            m[12][db] = _pct_counts(v.get("execution_accuracy_pct"), ans)
            m[13][db] = _pct_counts(v.get("result_set_accuracy_pct"), ans)
    if cases_path and os.path.exists(cases_path):
        m.update(_from_cases(cases_path))
    return m


NAMES = {1: "Relationship Recall", 2: "Relationship Precision", 3: "Relationship Classification Accuracy",
         4: "Table Semantic Accuracy", 5: "Table Semantic Recall", 6: "Column Semantic Accuracy", 7: "Column Semantic Recall",
         8: "Schema RAG Recall@K", 9: "Required Tables Coverage", 10: "Required Columns Coverage",
         11: "Semantic Retrieval Precision", 12: "NL-to-SQL Execution Success", 13: "SQL Result Correctness"}
# Metrics 8-13 are computed from the per-question records (<tag>_nl2sql/cases.jsonl) when present: exact counts.


def report(result_path: str, min_n: int) -> tuple[str, dict]:
    result = json.load(open(result_path))
    holdout_dir = os.path.dirname(os.path.dirname(os.path.abspath(result_path)))
    tag = os.path.basename(result_path)[:-5]
    cases = os.path.join(os.path.dirname(os.path.abspath(result_path)), f"{tag}_nl2sql", "cases.jsonl")
    m = collect(result, holdout_dir, cases)
    rows, statuses = [], {}
    for i in range(1, 14):
        per = {db: kn for db, kn in m[i].items() if kn[0] is not None and kn[1]}
        if not per:
            statuses[i] = "NOT MEASURED"
            rows.append(f"| {i}. {NAMES[i]} | - | - | {METRIC_MIN.get(i, MIN_REQUIRED):.0f} % | {TARGET:.0f} % | 0 | - | - | NOT MEASURED |")
            continue
        k = sum(x[0] for x in per.values())
        n = sum(x[1] for x in per.values())
        micro = 100.0 * k / n
        pcts = {db: 100.0 * a / b for db, (a, b) in per.items()}
        macro = sum(pcts.values()) / len(pcts)
        worst_db = min(pcts, key=pcts.get)
        lo, hi = wilson(k, n)
        need = METRIC_MIN.get(i, MIN_REQUIRED)
        all_ok = all(p >= need for p in pcts.values())
        enough = all(b >= min_n for _a, b in per.values())
        status = "PASS" if all_ok and enough else ("INSUFFICIENT SAMPLE" if all_ok else "FAIL")
        statuses[i] = status
        rows.append(f"| {i}. {NAMES[i]} | {micro:.1f} % (macro {macro:.1f} %) | {worst_db} {pcts[worst_db]:.1f} % (n={per[worst_db][1]}) | "
                    f"{need:.0f} % | {TARGET:.0f} % | {n} | {lo}-{hi} % | {os.path.basename(result_path)} | {status} |")
    head = [f"# Acceptance report: {result.get('holdout') or os.path.basename(result_path)}", "",
            f"Evaluated at {result.get('evaluated_at')}; engine {str(result.get('engine_source_sha256'))[:12]}; model {result.get('llm')}; "
            f"rerun: {result.get('rerun')}; minimum cases per dataset for PASS: {min_n}.", "",
            "| Metric | Final result (micro) | Weakest dataset | Minimum | Target | Sample size | 95 % CI (Wilson) | Independent evidence | Status |",
            "|---|---:|---|---:|---:|---:|---|---|---|"]
    detail = ["", "Per dataset (exact numerator / denominator):", "", "| Metric | " + " | ".join(sorted({db for i in m for db in m[i]})) + " |",
              "|---|" + "---|" * len(sorted({db for i in m for db in m[i]}))]
    dbs = sorted({db for i in m for db in m[i]})
    for i in range(1, 14):
        cells = []
        for db in dbs:
            kn = m[i].get(db)
            cells.append(f"{kn[0]}/{kn[1]} ({100.0 * kn[0] / kn[1]:.1f} %)" if kn and kn[0] is not None and kn[1] else "-")
        detail.append(f"| {i}. {NAMES[i]} | " + " | ".join(cells) + " |")
    rows += detail
    passed = sum(1 for s in statuses.values() if s == "PASS")
    tail = ["", f"**{passed} of 13 metrics pass.** " + ("All mandatory metrics pass on this evaluation." if passed == 13 else
                                                        "Status: INCOMPLETE - MANDATORY ACCEPTANCE CRITERIA NOT YET MET.")]
    return "\n".join(head + rows + tail) + "\n", statuses


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("result")
    ap.add_argument("--min-n", type=int, default=15)
    ap.add_argument("--out")
    a = ap.parse_args()
    text, _ = report(a.result, a.min_n)
    if a.out:
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        open(a.out, "w", encoding="utf-8").write(text)
    print(text)
