"""Date scope and date-role handling (I1; PR-DATE-1).

DATAPILOT-own policy built on the vendored WrenAI date-window reader (core/planning/date_windows.py, Apache-2.0):

  * which date column a statement filters, and with which bounds, is read from the qualified AST by the upstream reader,
    plus a DATAPILOT extension for month/year patterns upstream leaves unread (LIKE 'YYYY-MM-%', strftime, substr);
  * the INTENDED date column is decided independently of the model's choice, from the question and evidence only
    (validated business terms > user-confirmed definitions > a date-event word in the question that matches the column name,
    directly or through DATAPILOT's curated lexicon abbreviations). Profiler output tells only that a column holds dates and at
    which granularity, never which business event it records;
  * a single date column does not establish the event the question names; result invariance across candidate columns is never
    proof that their meanings are equal (owner clarifications, revision 3);
  * boundary verdicts are given only when the intended period and the column's granularity are both established.

`analyze` is pure (no database access); `invariance_differs` re-runs the statement read-only with candidate date columns.
The caller (core/text_to_sql.py) turns the decision into a statement, a repair hint or a targeted clarification.
"""
from __future__ import annotations

import calendar
import contextvars
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from core.planning.date_windows import DATE_TYPE, DateWindowReader

# --------------------------------------------------------------------------------------------------------------- context
_CTX: contextvars.ContextVar = contextvars.ContextVar("date_scope_ctx", default=None)


@dataclass
class DateEvidence:
    """What the pipeline knows about date columns for one question (bound by text_to_sql._run_question)."""
    question: str = ""
    profiles: dict = field(default_factory=dict)        # table -> {column -> profile entry (value_kind, min, max, ...)}
    terms: list = field(default_factory=list)           # validated business terms: {"name", "definition", "dependencies"}
    definitions: dict = field(default_factory=dict)     # "column:table.column" -> user-confirmed definition text
    as_of: str = ""


def bind(evidence: DateEvidence):
    return _CTX.set(evidence)


def unbind(token) -> None:
    _CTX.reset(token)


def current() -> DateEvidence | None:
    return _CTX.get()


# --------------------------------------------------------------------------------------------------------- date columns
TEMPORAL_KINDS = {"date": "day", "date_text": "day", "datetime": "time", "datetime_text": "time"}
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}")


def date_columns(schema, profiles: dict) -> dict:
    """(table, column) -> granularity ('day' | 'time') for every column that holds dates.

    A declared DATE type is day-granular; DATETIME/TIMESTAMP time-granular (upstream DATE_TYPE). Otherwise the profiler's
    existing value_kind decides; TEXT columns count only when every stored format the profiler saw is ISO ("iso" / "iso_dt"),
    because string comparison with ISO literals is meaningful only then (the profiler's min/max are re-formatted to ISO, so
    they cannot show the stored format)."""
    out = {}
    for table, info in (schema.tables or {}).items():
        prof = (profiles or {}).get(table) or {}
        for col in info.get("columns", []):
            name, typ = col["name"], str(col.get("type") or "")
            key = (table.lower(), name.lower())
            if DATE_TYPE.match(typ):
                out[key] = "day" if re.match(r"\s*date\s*$", typ, re.I) else "time"
                continue
            p = prof.get(name) or {}
            kind = p.get("value_kind")
            if kind in TEMPORAL_KINDS:
                if kind.endswith("_text"):
                    formats = set(p.get("formats") or [])
                    if not formats or not formats <= {"iso", "iso_dt"}:
                        continue
                out[key] = TEMPORAL_KINDS[kind]
    return out


# -------------------------------------------------------------------------------------------------------- periods
_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
_MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
_MONTHS["sept"] = 9
_MONTH_RE = "(" + "|".join(sorted((m for m in _MONTHS if len(m) > 2), key=len, reverse=True)) + r")\.?"


@dataclass
class Period:
    text: str
    start: date
    end: date                     # exclusive
    anchor: str = ""              # set for relative periods


def _month(y, m):
    start = date(y, m, 1)
    end = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
    return start, end


def parse_period(question: str, as_of: str = "") -> Period | None:
    """The first explicit period the question names, as a half-open day interval; None when none is named."""
    q = question or ""
    m = re.search(rf"\b(?:between|from)\s+(\d{{4}}-\d{{2}}-\d{{2}})\s+(?:and|to|until|through)\s+(\d{{4}}-\d{{2}}-\d{{2}})\b", q, re.I)
    if m:
        a, b = date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
        return Period(m.group(0), a, b + timedelta(days=1))          # an inclusive end day, as people say it (stated)
    m = re.search(rf"\b{_MONTH_RE}\s+(\d{{4}})\b", q, re.I)
    if m:
        start, end = _month(int(m.group(2)), _MONTHS[m.group(1).lower().rstrip(".")])
        return Period(m.group(0), start, end)
    m = re.search(r"\b(\d{4})-(\d{2})\b(?!-\d)", q)
    if m and 1 <= int(m.group(2)) <= 12:
        start, end = _month(int(m.group(1)), int(m.group(2)))
        return Period(m.group(0), start, end)
    m = re.search(r"\bq([1-4])\s*(?:of\s+)?(\d{4})\b|\b(\d{4})\s*q([1-4])\b", q, re.I)
    if m:
        qn, y = (int(m.group(1)), int(m.group(2))) if m.group(1) else (int(m.group(4)), int(m.group(3)))
        start = date(y, 3 * qn - 2, 1)
        end = date(y + (qn == 4), 1 if qn == 4 else 3 * qn + 1, 1)
        return Period(m.group(0), start, end)
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", q)
    if m:
        d = date.fromisoformat(m.group(1))
        return Period(m.group(0), d, d + timedelta(days=1))
    m = re.search(r"\b(?:in|during|for|of)\s+(\d{4})\b", q, re.I)
    if m and 1900 <= int(m.group(1)) <= 2200:
        y = int(m.group(1))
        return Period(m.group(0), date(y, 1, 1), date(y + 1, 1, 1))
    m = re.search(r"\b(last|previous|this|current)\s+(month|year)\b", q, re.I)
    if m:
        anchor = date.fromisoformat(as_of) if as_of else date.today()
        which, unit = m.group(1).lower(), m.group(2).lower()
        if unit == "month":
            y, mo = anchor.year, anchor.month
            if which in ("last", "previous"):
                y, mo = (y - 1, 12) if mo == 1 else (y, mo - 1)
            start, end = _month(y, mo)
        else:
            y = anchor.year - (which in ("last", "previous"))
            start, end = date(y, 1, 1), date(y + 1, 1, 1)
        return Period(m.group(0), start, end, anchor=anchor.isoformat())
    return None


# ---------------------------------------------------------------------------------------------- role cues and evidence
# Date-event words (verbs / participles / date nouns). An entity noun ("transactions", "orders") is not an event cue.
EVENT_WORDS = {
    # bare "open"/"close"/"value"/"book" are left out: "open accounts" is a status, "total value" an amount
    "opened": "open", "opening": "open", "closed": "close", "closing": "close",
    "due": "due", "posted": "post", "posting": "post", "valued": "value",
    "settle": "settle", "settled": "settle", "settlement": "settle", "disburse": "disburse", "disbursed": "disburse",
    "disbursement": "disburse", "mature": "matur", "matured": "matur", "maturity": "matur", "expire": "expir",
    "expired": "expir", "expiry": "expir", "expiration": "expir", "raise": "rais", "raised": "rais",
    "booked": "book", "booking": "book", "ship": "ship", "shipped": "ship", "deliver": "deliver", "delivered": "deliver",
    "delivery": "deliver", "schedule": "schedul", "scheduled": "schedul", "admit": "admi", "admitted": "admi",
    "admission": "admi", "discharge": "discharg", "discharged": "discharg", "prescribe": "prescri", "prescribed": "prescri",
    "pay": "pay", "paid": "pay", "payment": "pay", "invoice": "invoic", "invoiced": "invoic", "create": "creat",
    "created": "creat", "update": "updat", "updated": "updat", "effective": "effect", "entered": "enter",
    "entry": "entr", "submit": "submi", "submitted": "submi", "submission": "submi", "issue": "issu", "issued": "issu",
    "register": "regist", "registered": "regist", "activate": "activ", "activated": "activ", "activation": "activ",
    "cancel": "cancel", "cancelled": "cancel", "canceled": "cancel", "refund": "refund", "refunded": "refund",
}
_WORD = re.compile(r"[a-z]+")
_NOT_ROLE = {"the", "a", "an", "which", "what", "same", "that", "this", "each", "any", "every", "start", "end", "cut", "given",
             "latest", "earliest", "first", "last", "of", "by", "per", "and", "or", "whose", "its", "their"}


def event_cues(question: str) -> list[str]:
    """Date-event stems the question names (in order), e.g. 'posted' -> 'post'. '<x> date' phrases count as a cue for <x>."""
    q = (question or "").lower()
    cues = [EVENT_WORDS[w] for w in _WORD.findall(q) if w in EVENT_WORDS]
    for x in re.findall(r"\b([a-z]+)\s+date\b", q):
        if x not in _NOT_ROLE:
            cues.append(EVENT_WORDS.get(x, x[:6]))
    return list(dict.fromkeys(cues))


def _lexicon_expansions() -> dict:
    """Curated abbreviation -> expansions from DATAPILOT's core lexicon only (industry packs and orthographic guesses
    excluded: domain-neutral, never a guess)."""
    from core.rag import abbrev
    return {a: [w for w, src in exp_.items() if src == "lexicon"] for a, exp_ in abbrev.listed().items()}


def _name_words(column: str, expansions: dict) -> set[str]:
    words = set()
    for tok in re.split(r"[^a-z0-9]+", column.lower()):
        if not tok:
            continue
        words.add(tok)
        for e in expansions.get(tok, []):
            words.update(e.split())
    return words


def _matches(cue: str, words: set[str]) -> bool:
    return any(w.startswith(cue) or cue.startswith(w) and len(w) >= 4 for w in words)


def _term_columns(term: dict) -> list[str]:
    deps = term.get("dependencies")
    if isinstance(deps, str):
        try:
            deps = json.loads(deps)
        except ValueError:
            deps = []
    return [str(d).lower() for d in deps or [] if "." in str(d)]


def role_candidates(schema, profiles: dict, table: str) -> list[str]:
    """Every date-holding column of `table` for role selection, including dates stored as non-ISO text (dd/mm/yyyy ...):
    those cannot be compared with ISO literals (date_columns leaves them out for window reading) but can still be the
    column a question means."""
    out = []
    info = next((v for k, v in (schema.tables or {}).items() if k.lower() == table.lower()), {})
    prof = (profiles or {}).get(table) or {}
    for col in info.get("columns", []):
        if DATE_TYPE.match(str(col.get("type") or "")) or (prof.get(col["name"]) or {}).get("value_kind") in TEMPORAL_KINDS:
            out.append(col["name"].lower())
    return out


def resolve_role(table: str, candidates: list[str], question: str, evidence: DateEvidence | None, *, engine=None,
                 schema=None) -> dict:
    """The intended date column of `table` for this question, from evidence only (the generated SQL is not an input).

    Returns {"status", "column", "evidence", "cue"}; status is one of
      resolved               - one column supported by evidence for the named event
      event_not_established  - a single date column, the question names an event the evidence does not tie to it
      single_no_event        - a single date column, the question names no event (used, meaning not verified)
      unresolved             - several candidates and no evidence that selects exactly one
    """
    t = table.lower()
    cues = event_cues(question)
    ev = evidence or DateEvidence()
    cand = [c.lower() for c in candidates]
    # 1. validated business terms that name exactly one date column of this table
    q = (question or "").lower()
    by_term = set()
    for term in ev.terms:
        name = str(term.get("name") or "").lower()
        if name and re.search(rf"\b{re.escape(name)}\b", q):
            cols = [c for c in _term_columns(term) if c.startswith(t + ".") and c.split(".", 1)[1] in cand]
            if len(cols) == 1:
                by_term.add(cols[0].split(".", 1)[1])
    if len(by_term) == 1:
        col = by_term.pop()
        return {"status": "resolved", "column": col, "evidence": "validated business term", "cue": None}
    if len(by_term) > 1:
        return {"status": "unresolved", "column": None, "evidence": "conflicting validated terms", "cue": None}
    # 2. user-confirmed definitions / imported documentation containing the cue
    if cues:
        by_def = set()
        for c in cand:
            text = (ev.definitions.get(f"column:{t}.{c}") or "").lower()
            if text and any(_matches(cue, set(_WORD.findall(text))) for cue in cues):
                by_def.add(c)
        if len(by_def) == 1:
            return {"status": "resolved", "column": by_def.pop(), "evidence": "user-confirmed definition", "cue": cues[0]}
    # 3. data evidence (status links, temporal order) and event classes of column names - core/planning/date_roles.py.
    #    Only with an engine: the data decides; a name that contradicts what the data shows is not trusted.
    from config import Config
    if engine is not None and schema is not None and Config.TEMPORAL_ENGINE and engine.dialect.name == "sqlite":
        # Temporal Semantics Engine (core/discovery): roles from the data across the table's dates; it says "unresolved" rather
        # than choose when the data cannot decide or the table records no such event
        try:
            from core.discovery import service as discovery
            r = discovery.resolve_for_check(engine, schema, table, candidates, question)
        except Exception:  # noqa: BLE001 - falls through to the date-role evidence below
            r = None
        if r is not None:
            return r
    if engine is not None and schema is not None:
        from core.planning import date_roles
        classes = date_roles.question_classes(question)
        if classes:
            cls = classes[0]
            comparable = {c for (tt, c) in date_columns(schema, ev.profiles) if tt == t}
            dev = date_roles.table_evidence(engine, schema, table, cand, ev.profiles, comparable)
            dcol, why = date_roles.data_role(cls, dev)
            named = {c for c in cand if cls in date_roles.name_classes(c)}
            if dcol:
                if named and dcol not in named:
                    if "filled exactly" in why:      # a status link outweighs a column name; the conflict is disclosed
                        return {"status": "resolved", "column": dcol, "cue": cls, "evidence": why + "; the name of "
                                + ", ".join(sorted(named)) + " suggests otherwise"}
                    return {"status": "unresolved", "column": None, "cue": cls,
                            "evidence": f"column name and data disagree ({why}; name suggests {', '.join(sorted(named))})"}
                return {"status": "resolved", "column": dcol, "evidence": why, "cue": cls}
            if len(named) == 1:
                n = next(iter(named))
                obs = date_roles.observed_class(dev.get(n) or {"values": frozenset(), "earliest": False, "latest": False})
                # a name is distrusted only when the data shows a DIFFERENT event: a status link of another event, or the
                # creation signature for a non-creation question ("always the latest" also fits due / scheduled dates)
                if obs and cls not in obs and (obs.startswith("status:") or (obs == "creation" and cls != "creation")
                                                or (obs == "scheduled" and cls not in ("due", "expiry"))):
                    return {"status": "unresolved", "column": None, "cue": cls,
                            "evidence": f"the name of {n} suggests '{cls}' but the data shows {obs}"}
                return {"status": "resolved", "column": n, "evidence": "event word matches the column name", "cue": cls}
            if len(named) > 1:
                return {"status": "unresolved", "column": None, "evidence": "several column names match", "cue": cls}
    # 4. the event word matches exactly one column name (directly or via curated lexicon abbreviations)
    if cues:
        expansions = _lexicon_expansions()
        hits = {c for c in cand if any(_matches(cue, _name_words(c, expansions)) for cue in cues)}
        if len(hits) == 1:
            return {"status": "resolved", "column": hits.pop(), "evidence": "event word matches the column name",
                    "cue": cues[0]}
        if len(cand) == 1:
            return {"status": "event_not_established", "column": cand[0], "evidence": None, "cue": cues[0]}
        return {"status": "unresolved", "column": None, "evidence": None, "cue": cues[0]}
    if len(cand) == 1:
        return {"status": "single_no_event", "column": cand[0], "evidence": None, "cue": None}
    return {"status": "unresolved", "column": None, "evidence": None, "cue": None}


# ----------------------------------------------------------------------------------------------------------- windows
def _qualified(sql: str, schema, dialect: str | None, mangle: bool = False):
    from core.sql_validator import _SQLGLOT_DIALECTS, _lowercase_identifiers, _nested_schema
    glot = _SQLGLOT_DIALECTS.get(dialect or "", None)
    nested, default_db = _nested_schema(schema)
    tree = _lowercase_identifiers(sqlglot.parse_one(sql, read=glot))
    tree = qualify(tree, schema=nested, db=default_db, dialect=glot, validate_qualify_columns=False, expand_stars=False,
                   quote_identifiers=False, identify=False)
    return (_mangle_namespaces(tree, default_db) if mangle else tree), glot


# Namespaces (5.5): schema keys of tables outside the default namespace are "<ns>.<table>". The window readers (the vendored
# upstream reader keys sources by bare table name; it is kept verbatim) see such a table under one opaque name, NS_SEP joining
# namespace and table, so that a window is attributed to the right namespace and two namespaces' tables of the same name are
# never confused; window columns are mapped back to "<ns>.<table>.<column>". Without namespaces nothing is renamed.
NS_SEP = chr(31)


def _mangle_namespaces(tree, default_db):
    default = (default_db or "").lower()
    for t in tree.find_all(exp.Table):
        db = (t.args.get("db").name if t.args.get("db") is not None else "").lower()
        if db and db != default:
            t.set("this", exp.to_identifier(f"{db}{NS_SEP}{t.name.lower()}"))
            t.set("db", None)
            t.set("catalog", None)
    return tree


def _ns_key(table_key: str, schema) -> str:
    info = (schema.tables or {}).get(table_key) or next((v for k, v in (schema.tables or {}).items() if k.lower() == table_key), {})
    ns = (info.get("schema") or "").lower()
    t = table_key.lower()
    return f"{ns}{NS_SEP}{t[len(ns) + 1:]}" if ns and t.startswith(ns + ".") else t


def _unmangle(column: str) -> str:
    return column.replace(NS_SEP, ".")


def _top_conjuncts(node) -> list:
    """The AND-ed conditions of a WHERE clause (a pattern under OR / NOT is not a window)."""
    if isinstance(node, exp.Paren):
        return _top_conjuncts(node.this)
    if isinstance(node, exp.And):
        return _top_conjuncts(node.this) + _top_conjuncts(node.expression)
    return [node]


def _pattern_windows(tree) -> list[dict]:
    """DATAPILOT extension: month/year patterns upstream does not read, as half-open windows (column = table.column)."""
    out = []
    scopes = list(traverse_scope(tree))

    def table_of(scope, col):
        src = scope.sources.get(col.table)
        return src.name.lower() if isinstance(src, exp.Table) else None

    for scope in scopes:
        where = scope.expression.args.get("where") if isinstance(scope.expression, exp.Select) else None
        if where is None:
            continue
        for node in _top_conjuncts(where.this):
            if not isinstance(node, (exp.Like, exp.EQ)):
                continue
            col, lit = None, None
            if isinstance(node, exp.Like) and isinstance(node.this, exp.Column) and isinstance(node.expression, exp.Literal):
                col, text = node.this, node.expression.this
                m = re.fullmatch(r"(\d{4})-(\d{2})-?%", text) or re.fullmatch(r"(\d{4})-(\d{2})%", text)
                y = re.fullmatch(r"(\d{4})-?%", text)
                if m:
                    lit = ("month", int(m.group(1)), int(m.group(2)))
                elif y:
                    lit = ("year", int(y.group(1)), 1)
            elif isinstance(node, exp.EQ):
                left, right = node.this, node.expression
                if isinstance(left, exp.Literal):
                    left, right = right, left
                if not isinstance(right, exp.Literal):
                    continue
                inner = None
                if isinstance(left, exp.TimeToStr) and isinstance(left.args.get("format"), exp.Literal):
                    # strftime('%Y-%m', col) / strftime('%Y', col); sqlglot wraps col in TsOrDsToTimestamp
                    fmt = left.args["format"].this
                    cols = list(left.this.find_all(exp.Column)) if left.this is not None else []
                    inner = cols[0] if len(cols) == 1 else None
                    if inner is not None and fmt == "%Y-%m" and re.fullmatch(r"\d{4}-\d{2}", right.this):
                        lit = ("month", int(right.this[:4]), int(right.this[5:7]))
                    elif inner is not None and fmt == "%Y" and re.fullmatch(r"\d{4}", right.this):
                        lit = ("year", int(right.this), 1)
                elif isinstance(left, exp.Substring) and isinstance(left.this, exp.Column):
                    start, length = left.args.get("start"), left.args.get("length")
                    first = start is not None and start.sql() == "1"
                    if first and length is not None and length.sql() == "7" and re.fullmatch(r"\d{4}-\d{2}", right.this):
                        inner, lit = left.this, ("month", int(right.this[:4]), int(right.this[5:7]))
                    elif first and length is not None and length.sql() == "4" and re.fullmatch(r"\d{4}", right.this):
                        inner, lit = left.this, ("year", int(right.this), 1)
                col = inner
            if col is None or lit is None:
                continue
            table = table_of(scope, col)
            if table is None:
                continue
            kind, y, mo = lit
            if not (1 <= mo <= 12):
                continue
            start, end = _month(y, mo) if kind == "month" else (date(y, 1, 1), date(y + 1, 1, 1))
            out.append({"column": f"{table}.{col.name.lower()}", "lower": start.isoformat(), "upper": end.isoformat(),
                        "lower_inclusive": True, "upper_inclusive": False, "source": "datapilot_pattern"})
    return out


def read_windows(sql: str, schema, dialect: str | None, dcols: dict) -> tuple[list[dict], bool]:
    """Date windows of `sql`: the vendored upstream reader, plus DATAPILOT's month/year pattern extension."""
    tree, _glot = _qualified(sql, schema, dialect, mangle=True)
    pks = {_ns_key(t, schema): frozenset(c.lower() for c in (i.get("primary_key") or [])) for t, i in schema.tables.items()}
    mcols = frozenset((_ns_key(t, schema), c) for t, c in dcols)
    windows, pinned = DateWindowReader(mcols, pks)._date_windows(list(traverse_scope(tree)))
    for w in windows:
        w["column"] = w["column"].lower()
        w["source"] = "wrenai_reader"
    extra = [w for w in _pattern_windows(tree) if (tuple(w["column"].split(".", 1)) in mcols)]
    seen = {w["column"] for w in windows}
    windows += [w for w in extra if w["column"] not in seen]
    for w in windows:
        w["column"] = _unmangle(w["column"])
    return windows, pinned


# ---------------------------------------------------------------------------------------------------------- boundaries
def _parse_bound(text: str | None):
    if text is None:
        return None
    t = str(text)
    try:
        return datetime.fromisoformat(t) if "T" in t or " " in t else datetime.combine(date.fromisoformat(t), datetime.min.time())
    except ValueError:
        return None


def effective_days(window: dict, granularity: str) -> dict:
    """The window as day coverage under the column's granularity: {"start": date|None, "end": date|None (exclusive),
    "partial_end_day": date|None (time-granular: an inclusive midnight upper bound keeps only that instant of the day)}."""
    lo, hi = _parse_bound(window.get("lower")), _parse_bound(window.get("upper"))
    start = end = partial = None
    if lo is not None:
        start = lo.date() if (window.get("lower_inclusive") or granularity == "time" or lo.time() != datetime.min.time()) \
            else lo.date() + timedelta(days=1)
        if granularity == "time" and not window.get("lower_inclusive") and lo.time() == datetime.min.time():
            start = lo.date()   # '> D' on a timestamp keeps D after midnight: still covers day D (partially)
    if hi is not None:
        if granularity == "day":
            end = hi.date() + timedelta(days=1) if window.get("upper_inclusive") else hi.date()
        else:
            if hi.time() == datetime.min.time():
                end = hi.date()
                if window.get("upper_inclusive"):
                    partial = hi.date()
            else:
                end = hi.date() + timedelta(days=1)
                if hi.time() < datetime.strptime("23:59:59", "%H:%M:%S").time():
                    partial = hi.date()          # e.g. <= 'D 12:00': the rest of D is excluded
    return {"start": start, "end": end, "partial_end_day": partial}


def boundary_verdict(window: dict, granularity: str, period: Period) -> dict:
    eff = effective_days(window, granularity)
    issues = []
    if eff["start"] is not None and eff["start"] < period.start:
        issues.append(f"starts {eff['start'].isoformat()}, before {period.start.isoformat()}")
    if eff["start"] is not None and eff["start"] > period.start:
        issues.append(f"starts {eff['start'].isoformat()}, after {period.start.isoformat()} (misses days)")
    if eff["end"] is not None:
        if eff["end"] > period.end:
            extra = eff["end"] - timedelta(days=1)
            issues.append(f"includes {extra.isoformat()}, which is outside '{period.text}'")
        elif eff["end"] < period.end:
            last = period.end - timedelta(days=1)
            issues.append(f"excludes {eff['end'].isoformat()} to {last.isoformat()}")
    part = eff["partial_end_day"]
    if part is not None and part < period.end:
        issues.append(f"keeps only part of {part.isoformat()} (an upper bound inside that day on a timestamp column); "
                      "use < the first day after the period")
    elif part is not None and part == period.end:
        issues.append(f"includes {part.isoformat()} 00:00:00, which is outside '{period.text}' (an inclusive upper bound at "
                      "midnight on a timestamp column)")
    if eff["start"] is None or eff["end"] is None:
        issues.append("is open-ended")
    return {"ok": not issues, "issues": issues}


# ---------------------------------------------------------------------------------------------------------- invariance
def _source_key(src, schema) -> str:
    """Schema key of a qualified table reference: "<ns>.<table>" outside the default namespace, else the table name."""
    db = (src.args.get("db").name if src.args.get("db") is not None else "").lower()
    default = (schema.default_schema or "main").lower()
    return f"{db}.{src.name.lower()}" if db and db != default else src.name.lower()


def _swap_sql(sql: str, schema, dialect, table: str, old: str, new: str) -> str | None:
    """`sql` with every filter reference to table.old replaced by table.new (WHERE / HAVING / JOIN ON only)."""
    try:
        tree, glot = _qualified(sql, schema, dialect)
    except Exception:  # noqa: BLE001
        return None
    changed = 0
    for scope in traverse_scope(tree):
        sel = scope.expression
        if not isinstance(sel, exp.Select):
            continue
        conds = [sel.args.get(k) for k in ("where", "having")] + [j.args.get("on") for j in sel.args.get("joins") or []]
        for cond in [c for c in conds if c is not None]:
            for col in cond.find_all(exp.Column):
                src = scope.sources.get(col.table)
                if isinstance(src, exp.Table) and _source_key(src, schema) == table and col.name.lower() == old:
                    col.set("this", exp.to_identifier(new))
                    changed += 1
    return tree.sql(dialect=glot) if changed else None


def _result_key(result: dict) -> tuple:
    def norm(v):
        if isinstance(v, bool):
            return float(v)
        if isinstance(v, (int, float)):
            return round(float(v), 2)
        return str(v).strip().lower() if v is not None else None
    rows = result.get("rows") or []
    return tuple(sorted((tuple(sorted((norm(v) for v in r.values()), key=repr)) for r in rows), key=repr))


def invariance(engine, sql: str, schema, dialect, table: str, filtered: str, candidates: list[str], timeout: int,
               max_rows: int, max_candidates: int = 3) -> dict:
    """Re-run `sql` (read-only, time-limited) with the filtered date column replaced by each other candidate. Returns
    {"identical": [cols giving the same result], "different": [...], "failed": [...]}. Never proof that meanings are equal."""
    from core import query_executor
    base = query_executor.execute_query(engine, sql, timeout, max_rows)
    key = _result_key(base)
    out = {"identical": [], "different": [], "failed": []}
    for c in [c for c in candidates if c != filtered][:max_candidates]:
        swapped = _swap_sql(sql, schema, dialect, table, filtered, c)
        if swapped is None:
            out["failed"].append(c)
            continue
        try:
            res = query_executor.execute_query(engine, swapped, timeout, max_rows)
        except Exception:  # noqa: BLE001
            out["failed"].append(c)
            continue
        (out["identical"] if _result_key(res) == key else out["different"]).append(c)
    return out


# ---------------------------------------------------------------------------------------------------------- analysis
def _label(table: str, col: str, evidence: DateEvidence | None) -> str:
    return f"{table}.{col}"


def analyze(sql: str, schema, dialect: str | None, evidence: DateEvidence | None, engine=None) -> dict:
    """Pure decision for one statement. Keys: period, windows, pinned, tables (per filtered table: candidates, role,
    filtered, granularity), actions (list of {"kind": statement|wrong_column|needs_invariance|boundary|limitation|
    no_date_filter, ...})."""
    ev = evidence or DateEvidence()
    dcols = date_columns(schema, ev.profiles)
    period = parse_period(ev.question, ev.as_of)
    decision = {"period": None, "windows": [], "pinned": True, "tables": {}, "actions": []}
    if period is not None:
        decision["period"] = {"text": period.text, "start": period.start.isoformat(), "end_exclusive": period.end.isoformat(),
                              "anchor": period.anchor}
    if not dcols:
        return decision
    try:
        windows, pinned = read_windows(sql, schema, dialect, dcols)
    except Exception as exc:  # noqa: BLE001 - analysis is best effort; never blocks a query by itself
        decision["error"] = type(exc).__name__
        return decision
    decision["windows"], decision["pinned"] = windows, pinned
    if period is None:
        return decision
    if not windows:
        decision["actions"].append({"kind": "no_date_filter", "text": (
            f"Date note: the question mentions '{period.text}', but no filter on a recognised date column could be read"
            + ("" if pinned else " (the date condition could not be verified)") + ".")})
        return decision
    for w in windows:
        table, col = w["column"].rsplit(".", 1)
        cands = sorted(c for (t, c) in dcols if t == table)
        role = resolve_role(table, cands, ev.question, ev, engine=engine, schema=schema if engine is not None else None)
        gran = dcols.get((table, col))
        decision["tables"][table] = {"candidates": cands, "role": role, "filtered": col, "granularity": gran}
        span = describe_window(w)
        st = role["status"]
        if st == "resolved" and role["column"] != col:
            decision["actions"].append({"kind": "wrong_column", "table": table, "filtered": col, "intended": role["column"],
                                        "strength": "strong" if role["evidence"] in ("validated business term",
                                                                                     "user-confirmed definition") else "moderate",
                                        "hint": f"The question's '{role['cue'] or period.text}' refers to "
                                                f"{table}.{role['column']} ({role['evidence']}); the query filters "
                                                f"{table}.{col}. Filter on {table}.{role['column']} instead."})
            continue
        if st == "unresolved":
            decision["actions"].append({"kind": "needs_invariance", "table": table, "filtered": col, "candidates": cands,
                                        "window": w})
            continue
        if st == "resolved":
            text = (f"Date assumption: '{period.text}' was applied to {table}.{col} ({role['evidence']}), {span}.")
        elif st == "event_not_established":
            text = (f"Date limitation: {table} has only one date column ({col}); it is not established that it records "
                    f"the '{role['cue']}' date the question asks about. '{period.text}' was applied to it, {span}.")
        else:
            text = (f"Date note: '{period.text}' was applied to {table}.{col}, the only date column of {table}; its business "
                    f"meaning was not verified. Range {span}.")
        decision["actions"].append({"kind": "statement" if st == "resolved" else "limitation", "text": text, "table": table})
        if gran and period.start and w.get("source") in ("wrenai_reader", "datapilot_pattern"):
            verdict = boundary_verdict(w, gran, period)
            if not verdict["ok"]:
                decision["actions"].append({"kind": "boundary", "table": table, "column": col,
                                            "text": f"The date range on {table}.{col} " + "; ".join(verdict["issues"]) + "."})
    return decision


def describe_window(w: dict) -> str:
    lo = f"from {w['lower']} ({'inclusive' if w.get('lower_inclusive') else 'exclusive'})" if w.get("lower") else "no lower bound"
    hi = f"to {w['upper']} ({'inclusive' if w.get('upper_inclusive') else 'exclusive'})" if w.get("upper") else "no upper bound"
    return f"{lo}, {hi}"


def ambiguity_question(period_text: str, table: str, columns: list[str], evidence: DateEvidence | None) -> str:
    listed = ", ".join(columns[:-1]) + (" or " if len(columns) > 1 else "") + columns[-1]
    return (f"Which date should '{period_text}' refer to for {table}: {listed}? These dates give different results for this "
            "question.")


def invariance_statement(period_text: str, table: str, filtered: str, identical: list[str], span: str) -> str:
    cols = ", ".join([filtered] + identical)
    return (f"Date ambiguity: several date interpretations are possible for '{period_text}' on {table} ({cols}); the result is "
            f"identical under all of them for this query, so it is shown, but the intended date was not determined. "
            f"Range applied: {span}.")


def trace(path: str, record: dict) -> None:
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}, default=str) + "\n")
    except OSError:
        pass


def load_evidence(question: str, *, store, user_id, index_id, connection_key, rules, tenant, as_of: str = "") -> DateEvidence:
    """Collects the §2 inputs from stores the pipeline already has (index table states, user-confirmed definitions, validated
    business terms). Each source is optional: a failure leaves that source empty."""
    ev = DateEvidence(question=question or "", as_of=as_of or "")
    if store is not None and index_id is not None:
        try:
            ev.profiles = {t: (s.get("profile") or {}).get("columns") or {}
                           for t, s in store.load_table_states(user_id, index_id).items()}
        except Exception:  # noqa: BLE001
            ev.profiles = {}
        try:
            ev.definitions = {k.lower(): v for k, v in (store.list_definitions(user_id, connection_key) or {}).items()}
        except Exception:  # noqa: BLE001
            ev.definitions = {}
    if rules is not None and connection_key:
        try:
            ev.terms = [r for r in rules.active(tenant, connection_key, validation="validated") if r.get("kind") == "term"]
        except Exception:  # noqa: BLE001
            ev.terms = []
    return ev
