"""Temporal-intent checks: WARNINGS ONLY (TEMPORAL_INTENT_CHECKS, off by default).

Compares the time intent of a question with the SQL that answers it and returns plain-language warnings. Never blocks a
query, never rewrites SQL, never triggers a repair. Research basis and benchmarks:
internal research notes (not published).

Checks (each one abstains when it cannot decide):
  grain        the question asks for a daily / weekly / monthly / quarterly / yearly breakdown and no GROUP BY / PARTITION BY
               of the statement (any scope: CTEs, subqueries, select aliases, ordinal GROUP BY) buckets a date at that grain;
               or it buckets at another grain; or month / week of year without the year.
  period       the question names a period and no date filter is read (missing), or the filter's range is not the period
               (starts / ends on another day, inclusive next day, part of the last day on a timestamp column).
  unrequested  the statement restricts a date although the question names no period or relative time. An as-of cue
               ("still", "currently", "overdue", ...) allows a one-sided bound.
  vocabulary   a grain word that names a column ("daily rate" = daily_rate / dailyRate / dly_rt) or a stored category of the
               table the next noun names ("monthly subscriptions" with billing_cycle = 'MONTHLY') is not a grain request.
Out of scope by design: WHICH date column a question means (event dates) - that stays with the I1 date-role logic
(DATE_SCOPE_CHECKS), where an uncertain event date leads to a clarification instead of a guess.
The question's period is read with the production parser date_scope.parse_period, unchanged. Partial-period phrases that
parser does not read exactly ("first quarter of 2025", "second half of 2024", "H1 2025") make the period checks abstain.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from core.planning import date_scope as ds
from core.rag import abbrev

PREFIX = "Time check: "


@dataclass
class _Ctx:
    schema: object
    profiles: dict
    as_of: str = ""
    dcols: dict = field(default_factory=dict)

    def __post_init__(self):
        self.dcols = ds.date_columns(self.schema, self.profiles or {})
        self.real = {t.lower(): t for t in self.schema.tables}
        vals: dict = {}
        for t, cols in (self.profiles or {}).items():
            for _c, p in (cols or {}).items():
                for v in ((p or {}).get("top_values") or []):
                    if isinstance(v, (list, tuple)) and v and isinstance(v[0], str):
                        vals.setdefault(v[0].lower(), set()).add(t.lower())
        self.values = vals

    def cols(self, table):
        info = self.schema.tables.get(self.real.get(table.lower(), table)) or {}
        return [c["name"].lower() for c in info.get("columns", [])]


def _snake(name):
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name or "")
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return s.lower()


def _tok(name):
    return [x for x in re.split(r"[^a-z0-9]+", _snake(name)) if x]


# ------------------------------------------------------------------------------------- statement structure (all scopes)
def _scopes(tree):
    try:
        return list(traverse_scope(tree))
    except Exception:  # noqa: BLE001
        return []


def _sources(scope):
    out = {}
    for alias, src in scope.sources.items():
        out[alias.lower()] = ("table", src.name.lower()) if isinstance(src, exp.Table) else ("scope", src)
    return out


def _projection(scope, name):
    e = scope.expression
    if not isinstance(e, exp.Select):
        if hasattr(e, "left") and isinstance(e.left, exp.Select):
            e = e.left
        else:
            return None
    for s in e.selects:
        if (s.alias_or_name or "").lower() == name:
            return s.this if isinstance(s, exp.Alias) else s
    return None


def _expand(node, scope, ctx, depth=0):
    """Base (table, column) pairs of `node` and the expression with derived columns / select aliases replaced."""
    if depth > 6:
        return set(), node
    bases = set()
    node = node.copy()
    srcs = _sources(scope)
    sel_alias = {}
    if isinstance(scope.expression, exp.Select):
        for s in scope.expression.selects:
            if isinstance(s, exp.Alias):
                sel_alias[s.alias.lower()] = s.this
    for col in list(node.find_all(exp.Column)):
        name, tb = col.name.lower(), (col.table or "").lower()
        target = None
        if tb and tb in srcs:
            target = srcs[tb]
        elif not tb:
            if name in sel_alias and not any(k == "table" and name in ctx.cols(v) for k, v in srcs.values()):
                b, e2 = _expand(sel_alias[name], scope, ctx, depth + 1)
                bases |= b
                if col is node:
                    node = e2
                else:
                    col.replace(e2)
                continue
            for k, v in srcs.values():
                if (k == "table" and name in ctx.cols(v)) or (k == "scope" and _projection(v, name) is not None):
                    target = (k, v)
                    break
        if target is None:
            continue
        if target[0] == "table":
            bases.add((target[1], name))
        else:
            proj = _projection(target[1], name)
            if proj is not None:
                b, e2 = _expand(proj, target[1], ctx, depth + 1)
                bases |= b
                if col is node:
                    node = e2
                else:
                    col.replace(e2)
    return bases, node


def _group_exprs(scope):
    e = scope.expression
    out = []
    if not isinstance(e, exp.Select):
        return out
    g = e.args.get("group")
    if g:
        for x in g.expressions:
            if isinstance(x, exp.Literal) and x.is_int:
                i = int(x.this) - 1
                if 0 <= i < len(e.selects):
                    s = e.selects[i]
                    out.append(s.this if isinstance(s, exp.Alias) else s)
            else:
                out.append(x)
    for w in e.find_all(exp.Window):
        out.extend(w.args.get("partition_by") or [])
    return out


# ------------------------------------------------------------------------------------------------------- question intent
GRAINS = ["day", "week", "month", "quarter", "year"]
_RANK = {g: i for i, g in enumerate(GRAINS)}
_ADJ = {"day": "daily", "week": "weekly", "month": "monthly", "quarter": "quarterly", "year": "yearly"}
_Q_GRAIN = {
    "day": r"daily|per day|each day|every day|by day|day by day|day-by-day|per date|by date|each date",
    "week": r"weekly|per week|each week|every week|by week|week by week|week-over-week",
    "month": r"monthly|per month|each month|every month|by month|month by month|month-over-month|month over month",
    "quarter": r"quarterly|per quarter|each quarter|every quarter|by quarter|quarter by quarter",
    "year": r"yearly|annually|annual|per year|each year|every year|by year|year by year|year-over-year|year over year",
}
_RELATIVE = re.compile(r"\b(last|past|previous|prior|this|current|next|recent|recently|since|before|after|until|between|during|ytd|"
                       r"mtd|today|yesterday|tomorrow|ago|so far|to date|year to date)\b|\b(19|20)\d{2}\b|\bq[1-4]\b|\bh[12]\b", re.I)
_ASOF = re.compile(r"\b(overdue|past due|due|expired|expiring|expire|active|current|currently|open|outstanding|now|today|"
                   r"upcoming|remaining|future|late|pending|still|valid|as of|not yet)\b", re.I)
# partial periods the production parser does not read exactly: the period checks abstain on them
_UNREAD_PARTIAL = re.compile(r"\b(first|1st|second|2nd|third|3rd|fourth|4th|last)\s+(quarter|half)\b|\bh[12]\s*(of\s+)?\d{4}\b", re.I)


def question_grains(question, ctx):
    q = (question or "").lower()
    found = []
    for g, pat in _Q_GRAIN.items():
        for m in re.finditer(rf"\b(?:{pat})\b(?:\s+([a-z]+))?", q):
            word, nxt = m.group(0).split()[0], m.group(1)
            if word in ("per", "each", "every", "by"):
                found.append(g)
                continue
            if nxt and (_word_is_column(word, nxt, ctx) or _word_is_value(word, nxt, ctx)):
                continue
            found.append(g)
    return sorted(set(found), key=_RANK.get)


def _word_is_column(word, nxt, ctx):
    stem = word[:-2] if word.endswith("ly") else word
    for _t, info in ctx.schema.tables.items():
        for col in info.get("columns", []):
            toks = _tok(col["name"])
            if len(toks) < 2:
                continue
            has_g = any(x == word or x.startswith(stem[:4]) or abbrev.ortho(x, word) >= 0.6 for x in toks)
            has_n = any(x == nxt or x == nxt.rstrip("s") or abbrev.ortho(x, nxt) >= 0.6
                        or (len(x) == 2 and abbrev.ortho(x, nxt) >= 0.25) for x in toks)
            if has_g and has_n:
                return True
    return False


def _word_is_value(word, nxt, ctx):
    tables = ctx.values.get(word, set())
    nxt_s = nxt[:-1] if nxt.endswith("s") and not nxt.endswith("ss") else nxt
    return any(any(x in (nxt, nxt_s) or (len(x) >= 3 and abbrev.ortho(x, nxt_s) >= 0.7) for x in _tok(t)) for t in tables)


# ------------------------------------------------------------------------------------------------------- statement grain
def _expr_grain(e, bases, ctx):
    raw = e.sql(dialect="sqlite")
    s = raw.lower()
    if not bases:
        return None
    grains = set()
    for f in re.findall(r"(?i)strftime\(\s*'([^']*)'", raw) + re.findall(r"(?i)time_to_str\([^,]*,\s*'([^']*)'", raw):
        if re.search(r"%[djFH]", f):
            grains.add("day")
        elif re.search(r"%[WUVG]", f):
            grains.add("week" if re.search(r"%[YyG]", f) else "week_of_year")
        elif "%m" in f:
            grains.add("month" if "%Y" in f or "%y" in f else "month_of_year")
        elif "%Y" in f:
            grains.add("year")
    for a, b in re.findall(r"substr(?:ing)?\([^,]+,\s*(\d+)\s*,\s*(\d+)\s*\)", s):
        a, b = int(a), int(b)
        if a == 1:
            grains.add({4: "year", 7: "month", 10: "day"}.get(b, "day" if b > 10 else None))
        elif a == 6 and b == 2:
            grains.add("month_of_year")
    m = re.search(r"date_trunc\(\s*'(\w+)'", s)
    if m and m.group(1) in _RANK:
        grains.add(m.group(1))
    for fn, g in (("year", "year"), ("month", "month_of_year"), ("week", "week_of_year"), ("quarter", "quarter")):
        if re.search(rf"\b{fn}\s*\(", s):
            grains.add(g)
    if re.search(r"\bdate\s*\(", s) and not grains:
        grains.add("day")
    if grains & {"month", "month_of_year"} and re.search(r"/\s*3\b|\+\s*2\s*\)\s*/\s*3|'q'|%q|quarter", s):
        grains -= {"month", "month_of_year"}
        grains.add("quarter")
    if not grains and isinstance(e, exp.Column):
        t_c = next(iter(bases))
        if t_c in ctx.dcols:
            grains.add("day" if ctx.dcols[t_c] == "day" else "time")
        else:
            toks = set(_tok(t_c[1]))
            for g, wds in (("month", {"month", "mth", "mon", "yyyymm", "ym"}), ("year", {"year", "yr", "fy", "yyyy"}),
                           ("week", {"week", "wk"}), ("quarter", {"quarter", "qtr"}), ("period", {"period", "prd", "per"})):
                if toks & wds:
                    grains.add(g)
    grains.discard(None)
    return grains or None


def _statement_grains(tree, ctx):
    out = set()
    for scope in _scopes(tree):
        gs = set()
        for g in _group_exprs(scope):
            bases, e2 = _expand(g, scope, ctx)
            gs |= _expr_grain(e2, bases, ctx) or set()
        if {"year", "month_of_year"} <= gs:
            gs -= {"month_of_year", "year"}
            gs.add("month")
        if {"year", "week_of_year"} <= gs:
            gs -= {"week_of_year", "year"}
            gs.add("week")
        if {"year", "quarter"} <= gs:
            gs.discard("year")
        out |= gs
    return out


def _single_unit(period, grain):
    if period is None:
        return False
    days = (period.end - period.start).days
    return {"day": days <= 1, "week": days <= 7, "month": days <= 31, "quarter": days <= 92, "year": days <= 366}[grain]


# ------------------------------------------------------------------------------------------------------ statement windows
def _unit(v):
    m = re.fullmatch(r"(\d{4})-(\d{2})", v or "")
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return date(y, mo, 1), date(y + (mo == 12), 1 if mo == 12 else mo + 1, 1)
    m = re.fullmatch(r"(\d{4})", v or "")
    if m:
        y = int(m.group(1))
        return date(y, 1, 1), date(y + 1, 1, 1)
    return None


def _string_windows(tree, ctx):
    """Windows written on a month / year STRING of a date (strftime('%Y-%m', d) BETWEEN '2025-01' AND '2025-03',
    substr(d, 1, 7) IN (...), strftime('%Y', d) >= '2025'), which the date-window reader does not read."""
    acc = {}
    for scope in _scopes(tree):
        e = scope.expression
        w = e.args.get("where") if isinstance(e, exp.Select) else None
        if w is None:
            continue
        for node in w.find_all(exp.Between, exp.EQ, exp.GTE, exp.GT, exp.LT, exp.LTE, exp.In):
            left = node.this
            raw = left.sql(dialect="sqlite") if left is not None else ""
            if not re.search(r"(?i)strftime\(\s*'%Y(-%m)?'|substr(ing)?\([^,]+,\s*1\s*,\s*(4|7)\s*\)", raw):
                continue
            bases, _ = _expand(left, scope, ctx)
            cols = [b for b in bases if b in ctx.dcols]
            if len(cols) != 1:
                continue
            if isinstance(node, exp.Between):
                rhs = [node.args.get("low"), node.args.get("high")]
            elif isinstance(node, exp.In):
                rhs = list(node.expressions)
            else:
                rhs = [node.expression]
            units = [_unit(x.this) for x in rhs if isinstance(x, exp.Literal) and x.is_string]
            if not units or any(u is None for u in units):
                continue
            if isinstance(node, exp.EQ):
                nlo, nhi = units[0]
            elif isinstance(node, exp.Between):
                nlo, nhi = units[0][0], units[-1][1]
            elif isinstance(node, exp.In):
                nlo, nhi = min(u[0] for u in units), max(u[1] for u in units)
            elif isinstance(node, exp.GTE):
                nlo, nhi = units[0][0], None
            elif isinstance(node, exp.GT):
                nlo, nhi = units[0][1], None
            elif isinstance(node, exp.LT):
                nlo, nhi = None, units[0][0]
            else:
                nlo, nhi = None, units[0][1]
            lo, hi = acc.get(cols[0], (None, None))
            lo = max([x for x in (lo, nlo) if x is not None], default=None)
            hi = min([x for x in (hi, nhi) if x is not None], default=None)
            acc[cols[0]] = (lo, hi)
    return [{"column": f"{t}.{c}", "lower": lo.isoformat() if lo else None, "upper": hi.isoformat() if hi else None,
             "lower_inclusive": True, "upper_inclusive": False, "source": "string_unit"} for (t, c), (lo, hi) in acc.items()]


# --------------------------------------------------------------------------------------------------------------- entry
def check(question: str, sql: str, schema, profiles: dict | None = None, as_of: str = "", dialect: str | None = None) -> list[dict]:
    """[{"kind": grain_missing | grain_mismatch | missing_period | period_range | unrequested_date_filter, "column", "text"}].
    Pure: reads the question, the statement and the schema / indexed profiles; no database access."""
    out: list[dict] = []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or "sqlite")
    except Exception:  # noqa: BLE001
        return out
    if tree is None or tree.find(exp.Select) is None:      # not a query (sqlglot tolerates some garbage): abstain
        return out
    ctx = _Ctx(schema=schema, profiles=profiles or {}, as_of=as_of or "")
    q = question or ""
    unread_partial = bool(_UNREAD_PARTIAL.search(q))
    period = None if unread_partial else ds.parse_period(q, ctx.as_of)
    # grain
    req = question_grains(q, ctx)
    have = _statement_grains(tree, ctx)
    ranked = [g for g in have if g in _RANK] + (["day"] if "time" in have else [])
    finest = min(ranked, key=_RANK.get) if ranked else None
    for g in req:
        if _single_unit(period, g) or "period" in have:
            continue
        if finest is None and "month_of_year" in have and g == "month":
            out.append({"kind": "grain_mismatch", "column": None, "text": "the question asks for a monthly breakdown, but the "
                        "query groups by month of the year without the year, so the same month of different years is combined."})
        elif finest is None and "week_of_year" in have and g == "week":
            out.append({"kind": "grain_mismatch", "column": None, "text": "the question asks for a weekly breakdown, but the "
                        "query groups by week of the year without the year, so the same week of different years is combined."})
        elif finest is None:
            out.append({"kind": "grain_missing", "column": None,
                        "text": f"the question asks for a {_ADJ[g]} breakdown, but the query does not group the results by {g}."})
        elif finest != g or ("time" in have and not have & {"day"} and g == "day"):
            shown = "the exact timestamp" if finest == "day" and "time" in have and "day" not in have else finest
            out.append({"kind": "grain_mismatch", "column": None,
                        "text": f"the question asks for a {_ADJ[g]} breakdown, but the query groups by {shown}."})
    # date windows
    try:
        windows, _pinned = ds.read_windows(sql, schema, dialect or "sqlite", ctx.dcols)
    except Exception:  # noqa: BLE001
        windows = []
    seen = {w["column"] for w in windows}
    try:
        windows += [w for w in _string_windows(tree, ctx) if w["column"] not in seen]
    except Exception:  # noqa: BLE001
        pass
    if unread_partial:
        return out
    if period is None and not _RELATIVE.search(q):
        asof = bool(_ASOF.search(q))
        for w in windows:
            if asof and (w.get("lower") is None or w.get("upper") is None):
                continue
            out.append({"kind": "unrequested_date_filter", "column": w["column"],
                        "text": f"the query limits {w['column']} to {ds.describe_window(w)}, but the question does not ask for "
                                "a time period."})
    if period is not None:
        if not windows:
            out.append({"kind": "missing_period", "column": None,
                        "text": f"the question asks about '{period.text}', but the query has no date filter for that period."})
        for w in windows:
            t, c = w["column"].rsplit(".", 1)
            gran = ctx.dcols.get((t, c))
            if not gran:
                continue
            v = ds.boundary_verdict(w, gran, period)
            if not v["ok"]:
                out.append({"kind": "period_range", "column": w["column"],
                            "text": f"the date range on {w['column']} does not match '{period.text}': " + "; ".join(v["issues"]) + "."})
    return out


def warnings_for(question: str, sql: str, schema, profiles: dict | None = None, as_of: str = "", dialect: str | None = None,
                 existing: list | None = None) -> list[str]:
    """User-facing warning lines (PREFIX + text). Skips a period finding when the I1 date-scope check already stated one
    for the same column (DATE_SCOPE_CHECKS on as well)."""
    existing = existing or []
    lines = []
    for f in check(question, sql, schema, profiles, as_of, dialect):
        col = f.get("column")
        if f["kind"] == "period_range" and col and any(col in w and "range" in w.lower() for w in existing):
            continue
        if f["kind"] == "missing_period" and any(w.startswith("Date note: the question mentions") for w in existing):
            continue
        line = PREFIX + f["text"][0].upper() + f["text"][1:]
        if line not in lines and line not in existing:
            lines.append(line)
    return lines
