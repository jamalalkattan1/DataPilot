"""Answer-evidence record (ANSWER_EVIDENCE_CAPTURE, off by default): OBSERVABILITY ONLY.

Records what the pipeline used and did for one answer - retrieval context (tables, columns, relationships), business rules and
learned corrections shown to the model, every SQL attempt (initial, repair, cached, fallback) with its validation / check /
execution outcome, every warning with its source, and the final outcome - so that an evaluation can tell retrieval, table
selection, join, aggregation / grouping, business-rule, date / time, execution and final-answer failures apart.

Guarantees:
  * No behaviour change: the recorder only READS values the pipeline already computed. Every method is wrapped; a failure
    inside the recorder is logged and swallowed, never raised into the pipeline. With the flag off nothing is created.
  * Per request and per tenant: one recorder per run_question call, held in a ContextVar (isolated per thread / task); the
    record is returned on PipelineResult.evidence only. Nothing is written to disk or to any store by this module, and the HTTP
    API does not serialize it.
  * No credentials or private database contents: SQL and error texts pass through core.safety.safe_error_for_llm; value-link
    hits are kept as table / column plus a short hash of the value; results are kept as row count, column names, truncation and
    an irreversible fingerprint - never rows; the retrieval context text (which contains sample values) is kept as its length.
Research basis: internal research notes (not published).
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import time

log = logging.getLogger("datapilot.evidence")
SCHEMA_VERSION = 1
_CUR: contextvars.ContextVar = contextvars.ContextVar("answer_evidence", default=None)
_MAX_TEXT = 600

# What the current pipeline exposes, stated explicitly (the evidence never pretends to know more).
AVAILABILITY = {
    "available": [
        "retrieval: mode, context tables and connector tables, columns per table, relationships shown (verified / inferred), "
        "insufficient-context gate, value-link hits (table.column + value hash), context length",
        "business rules and terms shown to the model (name, version, validation status, kind) and learned corrections (ids)",
        "every SQL attempt: origin (initial / cached / repair / first-SQL fallback), model output (redacted), validated SQL, "
        "validator joins, the check stage that rejected it, exception class and redacted message, repair hint",
        "per attempt: execution outcome, row count, column names, truncation, masked-column count, result fingerprint, duration",
        "every warning with its source (stage that added it, or the known message family)",
        "final outcome: status, http status, attempts, final SQL, clarification / error text, cache use, self-consistency vote "
        "counts, narration / summary presence, timings",
        "date evidence when the date checks are on: whether profiles were bound, the as-of date",
    ],
    "not_exposed_by_the_pipeline": [
        "the full prompt and retrieval context text (they contain sample values from the database; only the length is kept)",
        "the SQL of the extra self-consistency candidates (the pipeline keeps only vote counts)",
        "which individual semantic check produced a combined soft finding (the pipeline joins their messages; the source is "
        "derived from known message wording and marked 'derived')",
        "whether a validated business rule was APPLIED by the SQL (rules are prompt text; enforcement is not implemented)",
        "whether the narration interprets the result correctly (not verified by the pipeline)",
        "the result rows themselves (deliberately not recorded)",
    ],
}

# Known message families -> source, for warnings / findings added outside an instrumented stage. Derived, not exact.
_FAMILIES = [
    (re.compile(r"^Time check: "), "temporal_intent"),
    (re.compile(r"^(Date note|Date assumption|Date limitation)|^Check this answer \(date\)"), "date_scope"),
    (re.compile(r"^Check this answer"), "semantic_checks"),
    (re.compile(r"^Not defined in this database"), "undefined_terms"),
    (re.compile(r"^Sensitive values in the question|^Row-level policy|masked for your role|AI-written explanation was skipped"),
     "data_protection"),
    (re.compile(r"Semantic retrieval failed|semantic index is not ready|Confirmed or rejected relationships"), "retrieval"),
    (re.compile(r"time limit for this question"), "deadline"),
    (re.compile(r"Each total was computed over its own table"), "semantic_checks"),
    (re.compile(r"(?i)currency|exchange rate|money|financial|amount"), "financial_checks"),
]
_FINDING_FAMILIES = [
    (re.compile(r"(?i)counted more than once|fan-?out|repeats its rows"), "fanout"),
    (re.compile(r"(?i)COUNT\(\*\) .*always|degenerate"), "degenerate_count"),
    (re.compile(r"(?i)is not asked for in the question|names no date or period|do not invent a date range"), "ungrounded_filter"),
    (re.compile(r"(?i)does not follow any known relationship"), "unknown_join"),
    (re.compile(r"(?i)asks for results by|groups by '|does not group by"), "grouping"),
    (re.compile(r"(?i)DISTINCT"), "distinct_count"),
    (re.compile(r"(?i)aggregat"), "aggregation"),
    (re.compile(r"(?i)date|period|range"), "date_scope"),
]


def _safe(text, n=_MAX_TEXT) -> str:
    try:
        from core.safety import safe_error_for_llm
        return safe_error_for_llm(str(text or ""))[:n]
    except Exception:  # noqa: BLE001
        return ""


def _safe_sql(sql, n=4000) -> str:
    """SQL text exactly as executed (whitespace kept) with credentials redacted by core.safety's own patterns."""
    try:
        from core import safety
        s = str(sql or "")
        s = safety._URL_CRED_RE.sub(r"\1***:***@", s)
        s = safety._PASSWORD_KV_RE.sub(lambda m: f"{m.group(1)}=***", s)
        return s[:n]
    except Exception:  # noqa: BLE001
        return ""


def _h(value) -> str:
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()[:12]


def _family(text: str, families) -> str:
    for rx, src in families:
        if rx.search(text or ""):
            return src
    return "unclassified"


def _guard(fn):
    def wrapper(self, *a, **k):
        try:
            return fn(self, *a, **k)
        except Exception as exc:  # noqa: BLE001 - observability must never affect the answer
            log.info("Answer evidence: %s skipped (%s)", fn.__name__, type(exc).__name__)
            self.data.setdefault("recorder_errors", []).append(f"{fn.__name__}: {type(exc).__name__}")
            return None
    return wrapper


class Recorder:
    def __init__(self, *, question: str, user_id, tenant=None, connection_key=None):
        self.t0 = time.time()
        self.stage = "start"
        self.sources: dict = {}            # warning text -> {"source", "attempt", "how"}
        self.data = {"schema_version": SCHEMA_VERSION, "question": _safe(question, 1000), "user_id": user_id,
                     "tenant": None if tenant is None else str(tenant),
                     "connection": _h(connection_key) if connection_key else None,
                     "retrieval": {"used": False}, "business_rules": [], "learned": [], "date_evidence": None,
                     "attempts": [], "repairs": [], "warnings": [], "final": {}, "availability": AVAILABILITY}

    # ----------------------------------------------------------------------------------------------- inputs
    @_guard
    def set_tenant(self, tenant):
        self.data["tenant"] = None if tenant is None else str(tenant)

    @_guard
    def retrieval(self, retrieval, value_hits=None, relationships=None):
        r = self.data["retrieval"]
        r.update({"used": True, "mode": getattr(retrieval, "mode", None),
                  "tables": [str(t) for t in (retrieval.tables or [])], "connectors": [str(t) for t in (retrieval.connectors or [])],
                  "columns": {str(t): [str(c) for c in (cs or [])] for t, cs in (retrieval.columns_included or {}).items()},
                  "relationships": [list(x)[:5] for x in (relationships or [])][:60],
                  "inferred_relationships_used": len(getattr(retrieval, "inferred_relationships_used", []) or []),
                  "insufficient": bool(getattr(retrieval, "insufficient", False)),
                  "context_chars": len(getattr(retrieval, "context", "") or ""),
                  "docs_considered": getattr(retrieval, "docs_considered", None),
                  "undefined_terms": [str(t) for t in (getattr(retrieval, "undefined_terms", []) or [])][:20]})
        r["value_hits"] = [{"table": str(h.get("table")), "column": str(h.get("column")), "value_sha256": _h(h.get("value"))}
                           for h in (value_hits or [])][:40]

    @_guard
    def retrieval_failed(self, exc):
        self.data["retrieval"].update({"used": False, "failed": type(exc).__name__})

    @_guard
    def index_state(self, state):
        self.data["retrieval"]["index_state"] = state

    @_guard
    def business_rules(self, rules: list):
        self.data["business_rules"] = [{"name": str(r.get("name")), "version": r.get("version"), "kind": r.get("kind"),
                                        "validation": r.get("validation") or "validated"} for r in (rules or [])][:40]

    @_guard
    def rule_checks(self, verdicts: list):
        a = self._open()
        if a is not None:
            a["rule_checks"] = [{"rule": str(v.get("rule")), "version": v.get("version"), "type": v.get("type"),
                                 "outcome": v.get("outcome")} for v in (verdicts or [])][:40]

    @_guard
    def learned(self, ids):
        self.data["learned"] = [str(i) for i in (ids or [])][:40]

    @_guard
    def date_evidence(self, ev):
        if ev is not None:
            self.data["date_evidence"] = {"bound": True, "profiles_tables": len(getattr(ev, "profiles", {}) or {}),
                                          "terms": len(getattr(ev, "terms", []) or []), "as_of": getattr(ev, "as_of", "") or ""}

    # ------------------------------------------------------------------------------------------- attempts
    @_guard
    def attempt_begin(self, n: int, origin: str, raw_sql: str, semantic_checks: bool):
        self.stage = "validation"
        self.data["attempts"].append({"n": n, "origin": origin, "model_output": _safe_sql(raw_sql), "semantic_checks": semantic_checks,
                                      "stages": [], "outcome": None, "t": time.time()})

    def _open(self):
        """The attempt currently being validated / executed, or None (e.g. self-consistency candidates run after the attempts
        are closed and are not attributed to them)."""
        a = self.data["attempts"][-1] if self.data["attempts"] else None
        return a if a is not None and a.get("outcome") is None and "stages" in a else None

    @_guard
    def mark(self, stage: str):
        """Called by _prepare_and_execute before each check stage; the stage active when an exception leaves is its source."""
        a = self._open()
        if a is not None:
            self.stage = stage
            a["stages"].append(stage)

    @_guard
    def joins(self, joins):
        a = self._open()
        if a is not None:
            a["joins"] = [{k: str(j.get(k)) for k in ("left_table", "left_column", "right_table", "right_column")}
                          for j in (joins or [])][:30]

    @_guard
    def tag(self, warnings: list, since: int, source: str):
        """Warnings appended to `warnings` from index `since` on came from `source`."""
        if source != "retrieval" and self._open() is None:
            return
        a = len(self.data["attempts"]) - 1
        for w in list(warnings)[since:]:
            self.sources.setdefault(w, {"source": source, "attempt": a if a >= 0 else None, "how": "instrumented"})

    @_guard
    def attempt_ok(self, sql: str, result: dict | None):
        if not self.data["attempts"]:
            return
        a = self.data["attempts"][-1]
        res = result or {}
        rows = res.get("rows") or []
        try:
            fp = hashlib.sha256(json.dumps(rows, default=str, sort_keys=True).encode()).hexdigest()[:16]
        except Exception:  # noqa: BLE001
            fp = None
        a.update({"outcome": "executed", "validated_sql": _safe_sql(sql), "row_count": res.get("row_count"),
                  "columns": [str(c) for c in (res.get("columns") or [])][:60], "truncated": bool(res.get("truncated")),
                  "masked_columns": len(res.get("masked_columns") or []), "result_fingerprint": fp,
                  "duration_ms": round((time.time() - a.pop("t", time.time())) * 1000, 1)})

    @_guard
    def attempt_failed(self, exc, kind: str):
        if not self.data["attempts"]:
            return
        a = self.data["attempts"][-1]
        msg = str(exc)
        a.update({"outcome": kind, "rejected_at": self.stage, "exception": type(exc).__name__, "message": _safe(msg),
                  "finding_sources_derived": sorted({_family(s, _FINDING_FAMILIES) for s in re.split(r"(?<=\.)\s+", msg) if s.strip()})
                  if kind in ("soft_finding", "fixable") else [],
                  "duration_ms": round((time.time() - a.pop("t", time.time())) * 1000, 1)})

    @_guard
    def model_clarification(self, n: int, text: str, debug_talk: bool):
        self.data["attempts"].append({"n": n, "origin": "initial" if n == 0 else "repair", "outcome":
                                      "repair_commentary" if debug_talk else "clarification", "model_output": _safe(text, 600)})

    @_guard
    def repair_request(self, attempt: int, error_text: str, hint: str):
        self.data["repairs"].append({"after_attempt": attempt - 1, "error": _safe(error_text), "hint": _safe(hint)})

    # ----------------------------------------------------------------------------------------------- export
    @_guard
    def export(self, out) -> dict:
        d = self.data
        for a in d["attempts"]:
            a.pop("t", None)
        warns = []
        for w in out.warnings or []:
            s = self.sources.get(w)
            warns.append({"text": _safe(w), "source": s["source"] if s else _family(w, _FAMILIES),
                          "attempt": s["attempt"] if s else None, "how": s["how"] if s else "derived"})
        d["warnings"] = warns
        res = out.result or {}
        d["final"] = {"status": out.status, "http_status": out.http_status, "attempts": out.attempts,
                      "sql": _safe_sql(out.sql), "error": _safe(out.error), "clarification": _safe(out.clarification),
                      "cache": dict(out.cache or {}), "candidates": dict(out.candidates or {}),
                      "row_count": res.get("row_count") if out.result else None,
                      "narration_present": bool(out.narration), "summary_present": bool(out.summary), "chart_present": bool(out.chart),
                      "answerability": bool((out.rag or {}).get("answerability")),
                      "timings_ms": dict(out.timings_ms or {}), "capture_ms": round((time.time() - self.t0) * 1000, 1)}
        d["signals"] = _signals(d)
        return d


def _sql_tables(sql: str) -> list:
    try:
        import sqlglot
        from sqlglot import exp
        return sorted({t.name.lower() for t in sqlglot.parse_one(sql, read="sqlite").find_all(exp.Table)}) if sql else []
    except Exception:  # noqa: BLE001
        return []


def _signals(d: dict) -> dict:
    """Facts an evaluation can use to place a failure in a stage. Gold-free: the stage itself is decided by the harness."""
    r = d.get("retrieval") or {}
    ctx = {t.lower() for t in (r.get("tables") or []) + (r.get("connectors") or [])}
    final_sql = (d.get("final") or {}).get("sql") or ""
    used = _sql_tables(final_sql)
    rejected = [a for a in d.get("attempts", []) if a.get("outcome") not in (None, "executed")]
    warn_sources = sorted({w["source"] for w in d.get("warnings", [])})
    return {
        "retrieval": {"used": r.get("used"), "insufficient": r.get("insufficient"), "context_tables": sorted(ctx)},
        "selection": {"final_sql_tables": used, "tables_outside_context": sorted(set(used) - ctx) if r.get("used") else []},
        "joins": {"final_attempt_joins": next((a.get("joins") for a in reversed(d.get("attempts", [])) if a.get("outcome") == "executed"), []),
                  "unknown_join_findings": sum("unknown_join" in a.get("finding_sources_derived", []) for a in rejected)},
        "aggregation_grouping": sorted({s for a in rejected for s in a.get("finding_sources_derived", [])
                                        if s in ("fanout", "degenerate_count", "grouping", "distinct_count", "aggregation")}),
        "business_rules": {"shown": len(d.get("business_rules") or []), "enforcement": "not_implemented"},
        "date_time": {"date_scope_warnings": "date_scope" in warn_sources, "temporal_warnings": "temporal_intent" in warn_sources,
                      "rejections_at_date_stage": sum(a.get("rejected_at") == "date_scope" for a in rejected)},
        "execution": {"execution_errors": sum(a.get("outcome") == "execution_error" for a in rejected),
                      "validation_rejections": sum(a.get("outcome") in ("fixable", "soft_finding", "blocked") for a in rejected)},
        "final_answer": {"status": (d.get("final") or {}).get("status"), "narration_present": (d.get("final") or {}).get("narration_present"),
                         "interpretation_verified": "not_available"},
        "warning_sources": warn_sources,
    }


# ------------------------------------------------------------------------------------------------------- module API
def start(**kw):
    """Begin a record for this request (only called when ANSWER_EVIDENCE_CAPTURE is on). Returns the ContextVar token."""
    try:
        return _CUR.set(Recorder(**kw))
    except Exception as exc:  # noqa: BLE001
        log.info("Answer evidence not started: %s", type(exc).__name__)
        return None


def finish(token) -> None:
    if token is not None:
        try:
            _CUR.reset(token)
        except Exception:  # noqa: BLE001
            pass


def current() -> Recorder | None:
    return _CUR.get()


def call(method: str, *a, **k):
    """rec.method(*a, **k) when a record is active; a no-op otherwise. Never raises."""
    rec = _CUR.get()
    if rec is None:
        return None
    try:
        return getattr(rec, method)(*a, **k)
    except Exception:  # noqa: BLE001
        return None
