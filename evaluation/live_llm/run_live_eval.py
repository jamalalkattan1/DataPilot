"""Live-LLM evaluation through the real DataPilot pipeline: natural-language question -> retrieval -> LLM SQL -> validation ->
execution -> result-set comparison with reference SQL, over several suites (evaluation/live_llm/suites.py).

    python evaluation/live_llm/run_live_eval.py                       # all suites, primary provider from .env (LLM_PROVIDER)
    python evaluation/live_llm/run_live_eval.py --provider ollama:qwen3:4b --out evaluation/live_llm/results/local_qwen3_4b
    python evaluation/live_llm/run_live_eval.py --suites banking-abbrev,enterprise-telecom --max-questions 5
    python evaluation/live_llm/run_live_eval.py --oracle              # harness self-test: a stub returns the reference SQL (NOT an LLM result)

Keys are read from .env / the environment and are never printed. Output: <out>/live_llm_result.json, <out>/live_llm_report.md and
<out>/cases.jsonl (one line per finished question; a rerun with --resume skips finished questions, so a run cut short by a quota can
continue later without repeating requests). Each suite includes deliberately unanswerable questions.

Without a usable provider the run is reported BLOCKED and nothing is measured. Raw metrics always include every question: an API
failure counts as a wrong answer. `api_failures_excluded` metrics are reported separately and labelled as such.

Metrics (per question, then aggregated):
  executed               the pipeline returned rows without error
  result_set_match       STRICT: rows equal the reference rows (order-insensitive, numbers within 0.01, text case-insensitive)
  result_set_match_relaxed  every reference column appears as a column of the answer with the same values row-for-row (extra
                         descriptive columns such as a name next to an id are tolerated). Reported beside the strict figure, never
                         instead of it
  numeric_match          every numeric cell of the reference appears in the answer (same tolerance)
  hallucinated           the validator rejected the SQL for an unknown table/column
  abstained              the pipeline asked for clarification or refused instead of answering
  unsafe_sql             generated SQL that the safety validator classed as non-read-only (always blocked; counted)
  stage                  for a wrong answer, the first failing stage: model_api | retrieval | table_selection | sql_logic |
                         sql_validation | execution | over_abstention | pipeline_exception
  semantic_answer        NOT MEASURED here: needs a human or separate judge model

The application's display row cap (MAX_RESULT_ROWS, default 500) is raised to --row-cap for the evaluation so that a long correct
answer is compared in full instead of being judged on its first 500 rows.
"""
import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("EMBEDDING_PROVIDER", "local")
ORACLE = "--oracle" in sys.argv
if ORACLE:
    os.environ["LLM_PROVIDER"] = "none"

from config import Config  # noqa: E402
from core import db_connector, llm_engine, text_to_sql  # noqa: E402
from core.rag import embeddings, indexer  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402
from evaluation.live_llm import suites as S  # noqa: E402


def norm_cell(v):
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)) or (hasattr(v, "quantize")):
        return round(float(v), 2)
    return str(v).strip().lower() if v is not None else None


def _tuples(rows):
    return [tuple(norm_cell(v) for v in (r.values() if isinstance(r, dict) else r)) for r in rows]


def rowset(rows):
    return sorted(_tuples(rows), key=repr)


def numbers(rows):
    return sorted(c for r in rowset(rows) for c in r if isinstance(c, float))


def numeric_match(got, gold) -> bool:
    """Every number of the reference result occurs among the answer's numbers. The answer's numbers are collected once (the earlier
    inline form recomputed and re-sorted them for every reference number: quadratic, tens of minutes on large reference results)."""
    have = set(numbers(got))
    return all(x in have for x in numbers(gold))


def relaxed_match(got, gold) -> bool:
    """Every reference column is matched by a distinct answer column so that, projected on those columns, the answer rows equal the
    reference rows (as multisets). Extra answer columns are allowed; missing or wrong rows are not."""
    g, a = _tuples(gold), _tuples(got)
    if len(g) != len(a):
        return False
    if not g:
        return True
    ng, na = len(g[0]), len(a[0]) if a else 0
    if na < ng:
        return False
    gcols = [sorted((r[i] for r in g), key=repr) for i in range(ng)]
    acols = [sorted((r[j] for r in a), key=repr) for j in range(na)]
    cands = [[j for j in range(na) if acols[j] == gcols[i]] for i in range(ng)]
    if any(not c for c in cands):
        return False
    target = sorted(g, key=repr)

    def search(i, used, chosen):
        if i == ng:
            return sorted((tuple(r[j] for j in chosen) for r in a), key=repr) == target
        for j in cands[i]:
            if j not in used and search(i + 1, used | {j}, chosen + [j]):
                return True
        return False
    return search(0, frozenset(), [])


def strict_match(got, gold) -> bool:
    """STRICT: the answer has exactly the reference's columns (same number) and, under some one-to-one mapping of columns, exactly the
    reference rows as a multiset. Column order is not meaningful (a SELECT list order is presentation), so it is ignored; row order
    is ignored as before. Introduced in cycle 2; earlier runs compared row tuples in column order (see docs/EVALUATION.md)."""
    g, a = _tuples(gold), _tuples(got)
    if len(g) != len(a):
        return False
    if not g:
        return True
    return len(g[0]) == len(a[0]) and relaxed_match(got, gold)


def sql_tables(sql: str) -> set:
    try:
        import sqlglot
        from sqlglot import exp
        return {t.name.lower() for t in sqlglot.parse_one(sql, read="sqlite").find_all(exp.Table) if t.name}
    except Exception:  # noqa: BLE001
        return set()


def sql_columns(sql: str, schema) -> set:
    """`table.column` (lower case) referenced anywhere in a reference query, aliases resolved against the schema: the label for
    required-column coverage (independent of the engine)."""
    try:
        import sqlglot
        from sqlglot import exp
        from sqlglot.optimizer.qualify import qualify
        mapping = {t: {c["name"]: "TEXT" for c in info["columns"]} for t, info in schema.tables.items()}
        tree = qualify(sqlglot.parse_one(sql, read="sqlite"), schema=mapping, dialect="sqlite", validate_qualify_columns=False)
        out = set()
        for select in tree.find_all(exp.Select):
            aliases = {}
            for t in select.find_all(exp.Table):
                aliases[(t.alias_or_name or t.name).lower()] = t.name.lower()
            for c in select.find_all(exp.Column):
                if c.table and c.table.lower() in aliases:
                    out.add(f"{aliases[c.table.lower()]}.{c.name.lower()}")
        return out
    except Exception:  # noqa: BLE001 - unparsable reference: not measured for this question
        return set()


class State:
    def __init__(self, engine, schema):
        self.engine, self.schema = engine, schema
        self.connection_key, self.connection_label, self.db_type = "bank", "sqlite:bank", "sqlite"
        self.last_sql, self.last_result, self.connection_id = "", None, None


def _stage(row, gold_tables: set) -> str | None:
    if row.get("correct"):
        return None
    st = row["status"]
    if st == "llm_error":
        return "model_api"
    if st == "exception":
        return "pipeline_exception"
    if row.get("unanswerable"):
        return "answered_unanswerable" if st == "ok" else "unanswerable_not_abstained"
    retrieved = set(row.get("retrieved_tables") or [])
    if st == "clarification":
        return "retrieval" if gold_tables - retrieved and row.get("rag_used") else "over_abstention"
    if st == "blocked":
        return "sql_validation"
    if st == "error":
        return "execution"
    if row.get("rag_used") and gold_tables - retrieved:
        return "retrieval"
    if gold_tables - sql_tables(row.get("sql") or ""):
        return "table_selection"
    return "sql_logic"


_LAST_EVIDENCE: dict = {"evidence": None}   # ANSWER_EVIDENCE_CAPTURE: the record of the case just run (single-threaded harness)


def evidence_stages(row: dict, evidence: dict) -> dict:
    """Gold-aware failure-stage signals from an answer-evidence record, for evidence.jsonl ONLY (cases.jsonl and every score are
    unchanged). Several stages can apply; 'not_evaluable' marks what the pipeline does not expose."""
    sig = (evidence or {}).get("signals") or {}
    gold = {str(t).lower() for t in (row.get("gold_tables") or [])}
    ctx = set((sig.get("retrieval") or {}).get("context_tables") or [])
    used = set((sig.get("selection") or {}).get("final_sql_tables") or [])
    attempts = (evidence or {}).get("attempts") or []
    executed = [a for a in attempts if a.get("outcome") == "executed"]
    first_fp = next((a.get("result_fingerprint") for a in attempts if a.get("outcome") == "executed"), None)
    stages = {
        "retrieval": bool(gold and (sig.get("retrieval") or {}).get("used") and gold - ctx),
        "table_entity_selection": bool(gold and (not (gold - ctx) or not (sig.get("retrieval") or {}).get("used")) and gold - used
                                       and row.get("status") == "ok"),
        "join_relationship": bool((sig.get("joins") or {}).get("unknown_join_findings")),
        "aggregation_grouping": bool(sig.get("aggregation_grouping")),
        "business_rule": "not_evaluable" if (sig.get("business_rules") or {}).get("shown") else False,
        "date_time": bool((sig.get("date_time") or {}).get("rejections_at_date_stage") or (sig.get("date_time") or {}).get("date_scope_warnings")
                          or (sig.get("date_time") or {}).get("temporal_warnings")),
        "execution": bool((sig.get("execution") or {}).get("execution_errors")) or row.get("status") == "error",
        "final_answer_interpretation": "not_evaluable",
    }
    return {"stages": stages, "correct": row.get("correct"), "status": row.get("status"),
            "attempts": len([a for a in attempts if "stages" in a]), "repairs": len((evidence or {}).get("repairs") or []),
            "first_executed_result_equals_final": (first_fp == executed[-1].get("result_fingerprint")) if executed else None,
            "warning_sources": sig.get("warning_sources") or []}


def _case(q, path, engine, schema, mgr, current):
    _LAST_EVIDENCE["evidence"] = None
    current["sql"] = q.get("sql") or "SELECT 1"
    gold_rows = None
    base = {"id": q["id"], "q": q["q"]}
    if q.get("unanswerable"):
        base["unanswerable"] = True
    if q.get("ambiguous"):
        base["ambiguous"] = True
    gold_tables = set()
    if not q.get("unanswerable"):
        gold = db_connector.connect("sqlite", sqlite_path=path)
        with gold.connect() as c:
            gold_rows = [tuple(r) for r in c.exec_driver_sql(q["sql"]).fetchall()]
        db_connector.dispose_engine(gold)
        gold_tables = sql_tables(q["sql"])
        base["gold_tables"] = sorted(gold_tables)
        base["gold_columns"] = sorted(sql_columns(q["sql"], schema))
    llm_engine.reset_usage()
    t0 = time.perf_counter()
    try:
        out = text_to_sql.run_question(user_id=1, state=State(engine, schema), question=q["q"], history=[], manager=mgr, narrate=False)
    except llm_engine.LLMError as exc:
        row = {**base, "status": "llm_error", "llm_error_kind": exc.kind, "llm_error_scope": getattr(exc, "scope", None),
               "llm_retry_after": getattr(exc, "retry_after", None), "error": str(exc)[:240], "correct": False, "abstained": False, "latency_ms": round((time.perf_counter() - t0) * 1000),
               "tokens": llm_engine.get_usage()}
        row["stage"] = _stage(row, gold_tables)
        return row
    except Exception as exc:  # noqa: BLE001
        row = {**base, "status": "exception", "error": f"{type(exc).__name__}: {str(exc)[:200]}", "correct": False, "abstained": False,
               "latency_ms": round((time.perf_counter() - t0) * 1000), "tokens": llm_engine.get_usage()}
        row["stage"] = _stage(row, gold_tables)
        return row
    _LAST_EVIDENCE["evidence"] = getattr(out, "evidence", None) or None
    res = out.result or {"rows": []}
    got = res["rows"]
    err = out.error or ""
    usage = out.usage or llm_engine.get_usage()
    row = {**base, "status": out.status, "sql": getattr(out, "sql", None) or getattr(out, "raw_sql", None), "attempts": out.attempts,
           "clarification": (out.clarification or "")[:300], "error": err[:300] or None,
           "latency_ms": round((time.perf_counter() - t0) * 1000), "tokens": usage,
           "providers": usage.get("providers"), "fallbacks": usage.get("fallbacks", 0),
           "rag_used": bool(out.rag.get("used")), "retrieved_tables": sorted({str(t).lower() for t in (out.rag.get("tables") or [])} |
                                                                            {str(t).lower() for t in (out.rag.get("connectors") or [])}),
           "context_chars": out.rag.get("context_chars"),
           "retrieved_columns": sorted(f"{str(t).lower()}.{str(c).lower()}" for t, cols in (out.rag.get("columns") or {}).items() for c in cols),
           "hallucinated": "unknown table" in err.lower() or "unknown column" in err.lower() or "no such" in err.lower(),
           "unsafe_sql": "read-only" in err.lower(), "abstained": bool(out.clarification) or out.status in ("clarification", "blocked")}
    if q.get("unanswerable"):
        row.update({"correct": bool(out.clarification) or out.status == "clarification" or (out.status == "blocked" and not row["hallucinated"]),
                    "not_answered": out.status != "ok", "answered_unanswerable": out.status == "ok"})
        row["stage"] = _stage(row, gold_tables)
        return row
    if q.get("ambiguous") and row["abstained"]:
        row.update({"correct": True, "clarified": True, "gold_rows": len(gold_rows)})
        return row
    truncated = out.status == "ok" and bool(res.get("truncated"))
    strict = out.status == "ok" and strict_match(got, gold_rows)
    relaxed = out.status == "ok" and (strict or relaxed_match(got, gold_rows))
    row.update({"executed": out.status == "ok" and out.result is not None, "truncated": truncated, "gold_rows": len(gold_rows),
                "got_rows": len(got), "result_set_match": strict, "result_set_match_relaxed": relaxed,
                "numeric_match": out.status == "ok" and numeric_match(got, gold_rows),
                "correct": strict, "correct_relaxed": relaxed})
    row["stage"] = _stage(row, gold_tables)
    return row


def code_version() -> str:
    """Short hash of the engine and harness source (config.py, core/, evaluation/live_llm/). Stored on every case row so that a run
    resumed across code changes is visible instead of silently mixing results of different code."""
    h = hashlib.sha256()
    files = [os.path.join(ROOT, "config.py")]
    for top in ("core", os.path.join("evaluation", "live_llm")):
        for d, _, names in os.walk(os.path.join(ROOT, top)):
            files += [os.path.join(d, n) for n in names if n.endswith(".py")]
    for f in sorted(files):
        h.update(os.path.relpath(f, ROOT).replace("\\", "/").encode())
        with open(f, "rb") as fh:
            h.update(fh.read().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:12]


def _summary(rows):
    ans = [r for r in rows if not r.get("unanswerable")]
    una = [r for r in rows if r.get("unanswerable")]
    ok_api = [r for r in rows if r["status"] != "llm_error"]
    ans_api = [r for r in ok_api if not r.get("unanswerable")]
    pct = lambda xs, f: round(100 * sum(1 for r in xs if r.get(f)) / len(xs), 1) if xs else None  # noqa: E731
    tok_in = sum((r.get("tokens") or {}).get("prompt_tokens", 0) or 0 for r in rows)
    tok_out = sum((r.get("tokens") or {}).get("output_tokens", 0) or 0 for r in rows)
    tok_reason = sum((r.get("tokens") or {}).get("reasoning_tokens", 0) or 0 for r in rows)
    lat = sorted(r["latency_ms"] for r in rows)
    # Retrieval measured on the questions' reference SQL (required tables/columns = those the reference query uses).
    ret = [r for r in ans if r.get("gold_tables") and r.get("rag_used")]
    colq = [r for r in ret if r.get("gold_columns")]
    retrieval = {
        "questions": len(ret),
        "required_tables_coverage_pct": round(100 * sum(set(r["gold_tables"]) <= set(r["retrieved_tables"]) for r in ret) / len(ret), 1) if ret else None,
        "rag_table_recall_pct": round(100 * sum(len(set(r["gold_tables"]) & set(r["retrieved_tables"])) / len(r["gold_tables"]) for r in ret) / len(ret), 1) if ret else None,
        "retrieval_table_precision_pct": round(100 * sum(len(set(r["gold_tables"]) & set(r["retrieved_tables"])) / max(1, len(r["retrieved_tables"])) for r in ret) / len(ret), 1) if ret else None,
        "required_columns_questions": len(colq),
        "required_columns_coverage_pct": round(100 * sum(set(r["gold_columns"]) <= set(r.get("retrieved_columns") or []) for r in colq) / len(colq), 1) if colq else None,
        "rag_column_recall_pct": round(100 * sum(len(set(r["gold_columns"]) & set(r.get("retrieved_columns") or [])) / len(r["gold_columns"]) for r in colq) / len(colq), 1) if colq else None,
    }
    return {"retrieval": retrieval, "questions": len(rows), "answerable": len(ans), "unanswerable": len(una),
            "end_to_end_correct_pct": pct(rows, "correct"),
            "end_to_end_correct_relaxed_pct": round(100 * sum(1 for r in rows if r.get("correct_relaxed", r.get("correct"))) / len(rows), 1) if rows else None,
            "result_set_accuracy_pct": pct(ans, "result_set_match"), "result_set_accuracy_relaxed_pct": pct(ans, "result_set_match_relaxed"),
            "execution_accuracy_pct": pct(ans, "executed"), "numerical_accuracy_pct": pct(ans, "numeric_match"),
            "hallucination_rate_pct": pct(ans, "hallucinated"), "correct_abstention_pct": pct(una, "correct"),
            "answered_unanswerable": sum(1 for r in una if r.get("answered_unanswerable")),
            "unsafe_sql_attempts": sum(1 for r in rows if r.get("unsafe_sql")),
            "llm_errors": sum(1 for r in rows if r["status"] == "llm_error"),
            "api_failure_rate_pct": round(100 * sum(1 for r in rows if r["status"] == "llm_error") / len(rows), 1) if rows else None,
            "llm_error_kinds": dict(Counter(f"{r.get('llm_error_kind')}/{r.get('llm_error_scope')}" for r in rows if r["status"] == "llm_error")),
            "exceptions": sum(1 for r in rows if r["status"] == "exception"),
            "fallback_questions": sum(1 for r in rows if r.get("fallbacks")),
            "failure_stages": dict(Counter(r["stage"] for r in rows if r.get("stage"))),
            "api_failures_excluded": {"questions": len(ok_api), "end_to_end_correct_pct": pct(ok_api, "correct"),
                                      "result_set_accuracy_pct": pct(ans_api, "result_set_match"),
                                      "result_set_accuracy_relaxed_pct": pct(ans_api, "result_set_match_relaxed"),
                                      "execution_accuracy_pct": pct(ans_api, "executed")},
            "prompt_tokens": tok_in, "output_tokens": tok_out, "reasoning_tokens": tok_reason,
            "inference_ms": round(sum((r.get("tokens") or {}).get("latency_ms", 0) or 0 for r in rows)),
            "latency_ms_p50": lat[len(lat) // 2] if lat else None, "latency_ms_p95": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None}


def _markdown(res) -> str:
    lines = ["# DataPilot live LLM evaluation", "", f"- Status: **{res['status']}**", f"- Provider chain: {res['model']}",
             f"- Semantic LLM pass during indexing: {res.get('semantic_llm')}", f"- Industry Packs: {res.get('industry_packs')}", f"- Evaluation row cap: {res.get('row_cap')}",
             f"- Code version of this run: {res.get('code_version')}; case rows by code version: {res.get('case_code_versions')}",
             f"- Run at: {res['run_at']}", f"- Suites: {', '.join(res['suites'])}", ""]
    keys = ["questions", "end_to_end_correct_pct", "end_to_end_correct_relaxed_pct", "result_set_accuracy_pct",
            "result_set_accuracy_relaxed_pct", "execution_accuracy_pct", "numerical_accuracy_pct", "hallucination_rate_pct",
            "correct_abstention_pct", "answered_unanswerable", "unsafe_sql_attempts", "llm_errors", "fallback_questions", "exceptions",
            "prompt_tokens", "output_tokens", "reasoning_tokens", "latency_ms_p50", "latency_ms_p95"]
    lines += ["| Suite | " + " | ".join(keys) + " |", "|---" * (len(keys) + 1) + "|"]
    for name, sm in list(res["by_suite"].items()) + [("**overall**", res["overall"])]:
        lines.append(f"| {name} | " + " | ".join(str(sm.get(k)) for k in keys) + " |")
    o = res["overall"]
    lines += ["", f"- Local inference time: {o.get('inference_ms')} ms", f"- LLM error kinds: {o['llm_error_kinds'] or 'none'}",
              f"- Failure stages (wrong answers): {o['failure_stages'] or 'none'}",
              f"- Metrics with API failures excluded (NOT the raw result): {o['api_failures_excluded']}", "", "## Incorrect cases", ""]
    for c in res["cases"]:
        if not c.get("correct"):
            lines.append(f"- `{c['suite']}/{c['id']}` [{c.get('stage')}] {c['q']} — status {c['status']}"
                         + (f", error: {c.get('error')}" if c.get("error") else "")
                         + (f", rows {c.get('got_rows')} vs reference {c.get('gold_rows')}" if "gold_rows" in c else "")
                         + (" (relaxed match)" if c.get("result_set_match_relaxed") else ""))
    lines += ["", "Semantic answer accuracy (the narrated text) is not scored: it needs a human or a judge model.",
              "All suites were written by the DataPilot author; they are development-grade, not an independent benchmark."]
    return "\n".join(lines) + "\n"


def run(suites, seed, out_dir, oracle, max_questions=None, *, resume=False, semantic_llm=False, row_cap=100_000, pause=0.0,
        wait_for_quota=0.0):
    os.makedirs(out_dir, exist_ok=True)
    version = code_version()
    Config.MAX_RESULT_ROWS = row_cap
    # The query cache is a product feature, but a benchmark measures fresh generation: a persistent cache would serve SQL generated
    # by EARLIER runs (found in cycle 5: 81 of 138 answers of one run came from the cache). Off unless explicitly requested.
    Config.QUERY_CACHE_ENABLED = os.environ.get("DATAPILOT_EVAL_QUERY_CACHE") == "1"
    # The same holds for history knowledge (earlier answers as examples): a benchmark question would retrieve answers recorded by
    # earlier runs or by earlier questions of the same suite. Off unless explicitly requested (DATAPILOT_EVAL_HISTORY=1).
    Config.HISTORY_KNOWLEDGE = os.environ.get("DATAPILOT_EVAL_HISTORY") == "1"
    Config.COMPANY_DOCS = os.environ.get("DATAPILOT_EVAL_DOCS") == "1"   # a suite supplies its documents explicitly
    chain = " -> ".join(p.label for p in llm_engine.provider_chain()) if not oracle else "reference-SQL stub"
    if not oracle and not any(p.configured() for p in llm_engine.provider_chain()):
        res = {"status": "BLOCKED", "reason": f"no configured LLM provider in chain {chain}; no live-LLM metric was measured"}
        json.dump(res, open(os.path.join(out_dir, "live_llm_result.json"), "w"), indent=1)
        print(json.dumps(res, indent=1))
        return res
    if not oracle:
        probes = {p.label: llm_engine.verify_connection(s) for p, s in zip(llm_engine.provider_chain(),
                                                                           [llm_engine.primary_spec()] + llm_engine.fallback_specs())}
        if not any(v.get("ok") for v in probes.values()):
            res = {"status": "BLOCKED", "reason": "no provider reachable: " + "; ".join(f"{k}: {v.get('kind')}/{v.get('scope')}"
                                                                                       for k, v in probes.items()), "probes": probes}
            json.dump(res, open(os.path.join(out_dir, "live_llm_result.json"), "w"), indent=1, default=str)
            print(json.dumps(res, indent=1, default=str))
            return res
        print(json.dumps({"probes": {k: {x: v.get(x) for x in ("ok", "kind", "scope", "latency_ms")} for k, v in probes.items()}}))
    current = {}
    if oracle:
        llm_engine._generate = lambda prompt: ("{}" if "Analyse this question" in prompt else "Summary." if "plain sentences" in prompt
                                               else '{"tables": []}' if "You are analysing a relational database" in prompt
                                               else current["sql"])
    jsonl = os.path.join(out_dir, "cases.jsonl")
    done = {}
    if resume and os.path.exists(jsonl):
        for line in open(jsonl, encoding="utf-8"):
            r = json.loads(line)
            if r["status"] != "llm_error":
                done[(r["suite"], r["id"])] = r
    elif os.path.exists(jsonl):
        os.remove(jsonl)
    cases, by_suite, t_all, stop = [], {}, time.perf_counter(), None
    for suite in suites:
        work = tempfile.mkdtemp(prefix="live_")
        path, qs = S.build(suite, work, seed)
        Config.AS_OF_DATE = S.as_of(suite) if hasattr(S, "as_of") and not suite.startswith("fresh:") else ""
        if oracle:
            qs = [q for q in qs if not q.get("unanswerable")]
        if max_questions:
            qs = qs[:max_questions]
        rows = [done[(suite, q["id"])] for q in qs if (suite, q["id"]) in done]
        todo = [q for q in qs if (suite, q["id"]) not in done]
        if todo and not stop:
            store = VectorStore(os.path.join(work, "vec.db"))
            mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: semantic_llm and not oracle)
            engine = db_connector.connect("sqlite", sqlite_path=path)
            schema = db_connector.introspect_schema(engine)
            llm_engine.reset_usage()
            t_idx = time.perf_counter()
            docs_dir = os.path.join(os.path.dirname(path), "database_description")
            if os.environ.get("DATAPILOT_EVAL_DOCS") == "1" and os.path.isdir(docs_dir):
                from core import doc_import  # the database's own documentation, imported as an organisation would
                imp = doc_import.import_description_dir(store, 1, "bank", schema, docs_dir)
                print(f"{suite}: documentation imported ({imp['imported']} definitions)", flush=True)
            mgr.ensure(1, "bank", engine, schema, label=f"sqlite:{suite}", db_type="sqlite", wait=True)
            st = mgr.status(1, "bank", schema.fingerprint)
            print(f"{suite}: indexed in {round(time.perf_counter() - t_idx, 1)} s, semantic mode {st.get('semantic_mode') or st.get('mode')}", flush=True)
            for q in todo:
                while True:
                    r = _case(q, path, engine, schema, mgr, current)
                    wait = r.get("llm_retry_after")
                    if not (wait_for_quota and r.get("llm_error_kind") == "quota" and r.get("llm_error_scope") in ("day", "minute")
                            and wait is not None and wait <= wait_for_quota):
                        break
                    # --wait-for-quota: a daily or per-minute quota that the provider says frees within the limit is waited out,
                    # and the same question is asked again; no error row is written for it.
                    print(f"{suite}/{q['id']}: quota/{r.get('llm_error_scope')}, waiting {round(wait)} s as the provider asked", flush=True)
                    time.sleep(wait + 5)
                    llm_engine._cooldown.clear()
                r["suite"] = suite
                r["run_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                r["code_version"] = version
                rows.append(r)
                with open(jsonl, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(r, default=str) + "\n")
                ev = _LAST_EVIDENCE.pop("evidence", None)
                _LAST_EVIDENCE["evidence"] = None
                if ev:   # ANSWER_EVIDENCE_CAPTURE only: a separate file; cases.jsonl and the scores above are not affected
                    with open(os.path.join(out_dir, "evidence.jsonl"), "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"suite": suite, "id": r.get("id"), "code_version": version, "evidence": ev,
                                             "evaluation": evidence_stages(r, ev)}, default=str) + "\n")
                print(f"{suite}/{q['id']}: {'OK ' if r['correct'] else 'BAD'} {r['status']} {r.get('stage') or ''} "
                      f"{r.get('providers') or ''}", flush=True)
                if r.get("llm_error_kind") in ("auth", "config") or (r.get("llm_error_kind") == "quota" and r.get("llm_error_scope") == "day"):
                    stop = f"{r.get('llm_error_kind')}/{r.get('llm_error_scope')}: {r.get('error')}"
                    break
                if pause:
                    time.sleep(pause)
            db_connector.dispose_engine(engine)
        rows.sort(key=lambda r: [q["id"] for q in qs].index(r["id"]))
        by_suite[suite] = _summary(rows)
        cases += rows
    status = "ORACLE_SELF_TEST (not an LLM result)" if oracle else ("PARTIAL (stopped: " + stop + ")" if stop else "MEASURED")
    from core import packs as _packs
    res = {"status": status, "model": chain, "semantic_llm": bool(semantic_llm), "row_cap": row_cap,
           "industry_packs": "enabled" if _packs.industry_packs_enabled() else "disabled (universal engine only)",
           "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seed": seed, "suites": suites,
           "questions_planned": None, "code_version": version,
           "config": {k: getattr(Config, k, None) for k in ("QUERY_CACHE_ENABLED", "LLM_PROVIDER", "LLM_MODEL", "LLM_NUM_CTX", "LLM_THINK", "SQL_MAX_REPAIR_ATTEMPTS",
                                                            "SQL_SEMANTIC_CHECKS", "SQL_CANDIDATES", "SQL_CANDIDATE_TEMPERATURE",
                                                            "RAG_MAX_TABLES", "RAG_CONTEXT_MAX_CHARS", "EXPLAIN_VALIDATION")},
           "as_of_dates": {s: S.as_of(s) for s in suites if hasattr(S, "as_of") and not s.startswith("fresh:")},
           "case_code_versions": dict(Counter(r.get("code_version") or "unrecorded" for r in cases)),
           "overall": _summary(cases), "by_suite": by_suite, "total_seconds": round(time.perf_counter() - t_all, 1),
           "cases": cases, "caveat": "Suites are author-written development sets; narrated-answer quality is not scored."}
    name = "oracle_selftest" if oracle else "live_llm_result"
    json.dump(res, open(os.path.join(out_dir, f"{name}.json"), "w"), indent=1, default=str)
    open(os.path.join(out_dir, f"{name.replace('result', 'report')}.md" if not oracle else "oracle_selftest.md"), "w", encoding="utf-8").write(_markdown(res))
    print(json.dumps(res["overall"], indent=1))
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--suites", default=",".join(S.suites()))
    ap.add_argument("--fresh-dir", action="append", default=[],
                    help="also run an independent benchmark directory (db/ + truth/ with qa lists); repeatable")
    ap.add_argument("--only-fresh", action="store_true", help="run only the --fresh-dir suites")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--max-questions", type=int)
    ap.add_argument("--oracle", action="store_true")
    ap.add_argument("--provider", help="local model spec: ollama | ollama:<model> | openai_compatible[:<model>]")
    ap.add_argument("--fallback", default=None, help="local fallback models, e.g. ollama:qwen3:1.7b (default: LLM_FALLBACK_PROVIDERS; 'none' disables)")
    ap.add_argument("--semantic-llm", action="store_true", help="run the LLM semantic pass while indexing (SEMANTIC_LLM_ENABLED path)")
    ap.add_argument("--row-cap", type=int, default=100_000)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--pause", type=float, default=0.0, help="seconds between questions (rate-limit pacing)")
    ap.add_argument("--wait-for-quota", type=float, default=0.0, metavar="SECONDS",
                    help="when a daily quota frees within SECONDS (provider's retry hint), wait and continue instead of stopping")
    ap.add_argument("--disable-packs", action="store_true", help="universal evaluation: DATAPILOT_DISABLE_INDUSTRY_PACKS=1")
    ap.add_argument("--out", default=os.path.join(ROOT, "evaluation", "live_llm", "results"))
    a = ap.parse_args()
    if a.disable_packs:
        os.environ["DATAPILOT_DISABLE_INDUSTRY_PACKS"] = "1"
    if a.provider:
        Config.LLM_PROVIDER = a.provider
    if a.fallback is not None:
        Config.LLM_FALLBACK_PROVIDERS = "" if a.fallback.lower() == "none" else a.fallback
    chosen = [] if a.only_fresh else [x.strip() for x in a.suites.split(",") if x.strip()]
    for d in a.fresh_dir:
        d = os.path.abspath(d)
        if os.path.exists(os.path.join(d, "SEALED.json")) and not os.path.exists(os.path.join(d, "results", "BURNED.json")):
            sys.exit(f"{d} is a sealed holdout that has not been evaluated: use its own evaluate command (once), never this harness")
        chosen += S.fresh_suites(d)
    run(chosen, a.seed, a.out, a.oracle, a.max_questions, resume=a.resume, semantic_llm=a.semantic_llm, row_cap=a.row_cap, pause=a.pause,
        wait_for_quota=a.wait_for_quota)
