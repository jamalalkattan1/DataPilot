"""Value linking: find the database values a question names ("Brent Thomason", "3-D Man", "CZE", "TR144_8_19") and the columns that
hold them, so the tables behind a named entity are retrieved even when the question never names the table ("What was Brent
Thomason's major?" -> member).

Candidates are quoted strings, capitalised word sequences, and identifier-like tokens (letters with digits or underscores). Each
candidate (and each word of a multi-word name, since first and last names are often separate columns) is probed with a parameterised,
read-only equality query on text columns, name-like columns first, under a time and probe budget. Nothing is stored; the probe reads
the live data, so it is never stale. With data protection, only columns visible to the user are probed."""
from __future__ import annotations

import logging
import re
import threading
import time
import weakref

from sqlalchemy import text

from config import Config
from core import db_connector

log = logging.getLogger("datapilot.valuelink")

# F-24: at most SOURCE_PROBE_MAX_CONCURRENCY probe sessions per source engine at once (shared by all questions on that connection).
_SEMS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_SEMS_LOCK = threading.Lock()


def _probe_slot(engine) -> threading.BoundedSemaphore:
    with _SEMS_LOCK:
        sem = _SEMS.get(engine)
        if sem is None:
            sem = threading.BoundedSemaphore(max(1, int(Config.SOURCE_PROBE_MAX_CONCURRENCY)))
            _SEMS[engine] = sem
        return sem


def _audit_batch(engine, **fields) -> None:
    try:
        from core import audit
        audit.record("source_probe_batch", action="value_linking", database=engine.dialect.name, risk="low", **fields)
    except Exception as exc:  # noqa: BLE001 - auditing must never break question answering
        log.info("Probe batch audit skipped: %s", type(exc).__name__)

_QUESTION_WORDS = {"what", "which", "who", "whom", "whose", "how", "when", "where", "why", "please", "list", "name", "provide",
                   "state", "identify", "among", "in", "for", "did", "does", "do", "is", "are", "was", "were", "give", "show",
                   "find", "calculate", "count", "tell", "the", "a", "an", "of", "and", "or", "on", "at", "to", "from", "by",
                   "with", "as", "if", "all", "each", "every", "between", "there", "this", "that", "these", "those", "it", "its",
                   "total", "average", "number", "percentage", "ratio", "top", "most", "least", "i", "we", "you", "my", "our",
                   "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
                   "december", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "year", "month"}
_NAME_TOKENS = ("name", "nm", "title", "label", "code", "cd", "desc", "description", "type", "typ", "city", "country", "region",
                "district", "status", "id", "first", "last", "full", "nick", "abbr", "symbol", "element", "category")
_TEXT_TYPES = ("char", "text", "string", "clob", "varchar", "nvarchar", "")


def candidate_values(question: str) -> list[str]:
    q = question or ""
    out: list[str] = []

    def add(v: str):
        v = v.strip(" ,.?!;:")
        if re.fullmatch(r"[\d\s:/\-.]+", v):  # numbers, dates and times are not entity values
            return
        if len(v) >= 2 and v.lower() not in _QUESTION_WORDS and v not in out:
            out.append(v)
    quoted = []
    for m in re.finditer(r"(?<![A-Za-z])'(.{2,60}?)'(?=[\s,.?!;:)]|$)|\"([^\"]{2,60})\"", q):
        quoted.append(m.group(1) or m.group(2))
        add(m.group(1) or m.group(2))
    for v in quoted:  # words inside a quoted phrase are not separate candidates
        q = q.replace(v, " ")
    words = re.findall(r"[A-Za-z0-9][\w\-]*(?:'s)?", q)
    run: list[str] = []
    for i, w in enumerate(words + [""]):
        base = w[:-2] if w.endswith("'s") else w
        cap = bool(base) and (base[0].isupper() or any(ch.isdigit() for ch in base)) and base.lower() not in _QUESTION_WORDS
        if cap and not (i == 0 and base.lower() in _QUESTION_WORDS):
            run.append(base)
            if w.endswith("'s"):
                add(" ".join(run))
                run = []
            continue
        if run:
            add(" ".join(run))
            run = []
    for w in re.findall(r"\b[A-Za-z]*\d[\w\-]*\b|\b[A-Za-z]+_[\w]+\b", q):  # identifier-like: TR144_8_19, TR006
        if not re.fullmatch(r"\d{1,4}", w):
            add(w)
    return out[:8]


def _text_columns(schema, visible: set | None) -> list[tuple[str, str]]:
    cols = []
    for t, info in schema.tables.items():
        for c in info.get("columns", []):
            typ = str(c.get("type") or "").lower()
            if not any(k in typ for k in _TEXT_TYPES if k) and typ not in ("",):
                continue
            if visible is not None and f"{t}.{c['name']}".lower() not in visible:
                continue
            toks = re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", c["name"]).lower())
            score = sum(1 for x in toks if x in _NAME_TOKENS)
            cols.append((-score, len(info.get("columns", [])), t, c["name"]))
    cols.sort()
    return [(t, c) for _s, _n, t, c in cols]


def _quote(engine, ident: str) -> str:
    return db_connector.quote_ident(engine, ident)  # namespace-aware for "<ns>.<table>" keys (5.5)


def link_values(engine, schema, question: str, budget_s: float = 1.5, max_probes: int = 400,
                visible_columns: set | None = None) -> list[dict]:
    """[{table, column, value}] for question values found in the data (case-insensitive equality), within the budget."""
    if db_connector.is_document_engine(engine):
        from core.engines import mongodb  # MongoDB (5.7): anchored case-insensitive match on string fields
        return mongodb.link_values(engine, schema, question, budget_s, min(max_probes, 200), visible_columns)
    cands = candidate_values(question)
    if not cands or engine is None:
        return []
    probes: list[str] = []
    for v in cands:
        probes.append(v)
        parts = v.split()
        if len(parts) > 1:
            probes += [p for p in parts if len(p) >= 3 and p.lower() not in _QUESTION_WORDS and p not in probes]
    cols = _text_columns(schema, visible_columns)
    hits, seen_tables, n, t0 = [], set(), 0, time.time()
    outcome = "complete"
    slot = _probe_slot(engine)
    # F-24: wait for a probe slot only within the budget; a question never queues behind others for longer than its budget.
    if not slot.acquire(timeout=max(0.0, budget_s)):
        _audit_batch(engine, outcome="skipped_busy", probes=0, hits=0, elapsed_ms=round((time.time() - t0) * 1000, 1))
        return hits
    try:
        remaining = max(0.05, budget_s - (time.time() - t0))
        # Read-only session; the remaining budget is enforced by the database itself (SQLite progress-handler deadline,
        # PostgreSQL statement_timeout refreshed before each probe), not only between probes.
        with db_connector.read_only_connection(engine, remaining) as conn:
            is_pg = engine.dialect.name == "postgresql"
            for v in probes:
                found_for_v = False
                for t, c in cols:
                    left = budget_s - (time.time() - t0)
                    if n >= max_probes or left <= 0:
                        outcome = "budget" if left <= 0 else "max_probes"
                        return hits
                    n += 1
                    sql = text(db_connector.limit_select(engine, f"SELECT 1 FROM {_quote(engine, t)} WHERE LOWER({_quote(engine, c)}) = :v", 1))
                    try:
                        if is_pg:
                            conn.exec_driver_sql(f"SET LOCAL statement_timeout = {max(1, int(left * 1000))}")
                        if conn.execute(sql, {"v": v.lower()}).first() is not None:
                            hits.append({"table": t, "column": c, "value": v})
                            seen_tables.add(t)
                            found_for_v = True
                            if sum(1 for h in hits if h["value"] == v) >= 2:
                                break
                    except Exception:  # noqa: BLE001 - a column that cannot be compared (or a probe cut by the timeout) is skipped
                        continue
                if found_for_v and len(seen_tables) >= 4:
                    break
    except Exception as exc:  # noqa: BLE001 - value linking is an optional retrieval signal
        outcome = f"error:{type(exc).__name__}"
        log.info("Value linking skipped: %s", type(exc).__name__)
    finally:
        slot.release()
        _audit_batch(engine, outcome=outcome, probes=n, hits=len(hits), elapsed_ms=round((time.time() - t0) * 1000, 1))
    return hits


def context_note(hits: list[dict]) -> str:
    if not hits:
        return ""
    parts = [f"{h['table']}.{h['column']} = '{h['value']}'" for h in hits[:8]]
    return "Values named in the question that exist in the database: " + "; ".join(parts)
