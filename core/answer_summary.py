"""Deterministic answer summaries and chart choice for one query result. Computed locally from the returned rows, so they work when
the external AI may not see results (data-protection policy) or the LLM is unavailable, and they never state anything the rows do
not show."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

MAX_BAR_CATEGORIES = 25
MAX_PIE_SLICES = 6


def _num(v) -> bool:
    return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)


def _is_date(v) -> bool:
    if isinstance(v, (date, datetime)):
        return True
    return isinstance(v, str) and len(v) >= 7 and v[:4].isdigit() and v[4] == "-" and v[5:7].isdigit()


def _rows_as_dicts(columns: list[str], rows: list) -> list[dict]:
    return [r if isinstance(r, dict) else dict(zip(columns, r)) for r in rows]


def _kinds(columns: list[str], rows: list[dict]) -> dict:
    out = {}
    for c in columns:
        vals = [r.get(c) for r in rows if r.get(c) is not None]
        if not vals:
            out[c] = "empty"
        elif all(_num(v) for v in vals):
            out[c] = "numeric"
        elif all(_is_date(v) for v in vals):
            out[c] = "date"
        else:
            out[c] = "categorical"
    return out


def _fmt(v) -> str:
    if isinstance(v, Decimal):
        v = float(v)
    if isinstance(v, float):
        return f"{v:,.2f}".rstrip("0").rstrip(".") if abs(v) < 1e15 else f"{v:.3g}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def _id_like(c: str) -> bool:
    low = c.lower()
    return low.endswith(("_id", "id", "_no", "_code", "_key")) or low in ("id", "no", "code", "key")


def _shape(columns: list[str], rows: list[dict]):
    kinds = _kinds(columns, rows)
    # an identifier is not a measure: "highest CustomerId" says nothing (only id-like numbers -> no measure at all)
    nums = [c for c in columns if kinds[c] == "numeric" and not _id_like(c)]
    dates = [c for c in columns if kinds[c] == "date"]
    cats = [c for c in columns if kinds[c] == "categorical"]
    return kinds, nums, dates, cats


def _label(r: dict, label: str | None, id_col: str | None) -> str:
    if label:
        v = r.get(label)
        return "(no value)" if v is None or (isinstance(v, str) and not v.strip()) else str(v)
    if id_col:
        return f"{id_col} {_fmt(r.get(id_col))}"
    return ""


def primary_chart(columns: list[str], rows: list, truncated: bool = False) -> dict | None:
    """The one chart that best shows this answer, in the dashboard's Chart.js-ready shape, or None when a chart would not help
    (no rows, a single value, no numeric measure, repeated categories, or too many categories). A truncated result is charted
    only with a title that says so."""
    chart = _primary_chart(columns, rows)
    if chart and truncated:
        chart["title"] += f" (first {len(rows):,} rows only)"
        chart["truncated"] = True
    return chart


def _primary_chart(columns: list[str], rows: list) -> dict | None:
    rows = _rows_as_dicts(columns, rows)
    if len(rows) < 2:
        return None
    _k, nums, dates, cats = _shape(columns, rows)
    if not nums:
        return None
    num = nums[0]
    if dates:
        d = dates[0]
        pts = sorted(((str(r[d]), float(r[num])) for r in rows if r.get(d) is not None and r.get(num) is not None), key=lambda p: p[0])
        if len({p[0] for p in pts}) < len(pts):   # several series per date: one line through them would mix the series
            summed: dict = {}
            for k, v in pts:
                summed[k] = summed.get(k, 0.0) + v
            pts, num = sorted(summed.items()), f"total {num}"
        if len(pts) >= 2:
            return {"type": "line", "title": f"{num} over {d}", "labels": [p[0] for p in pts],
                    "datasets": [{"label": num, "data": [p[1] for p in pts]}]}
    if cats:
        cat = cats[0]
        labels = [str(r.get(cat)) for r in rows]
        if len(set(labels)) == len(labels) and len(labels) <= MAX_BAR_CATEGORIES:
            data = [float(r[num]) if r.get(num) is not None else 0.0 for r in rows]
            kind = "pie" if len(labels) <= MAX_PIE_SLICES and all(x >= 0 for x in data) and len(nums) == 1 and \
                any(w in num.lower() for w in ("share", "count", "total", "sum", "n_", "headcount", "number")) else "bar"
            return {"type": kind, "title": f"{num} by {cat}", "labels": labels, "datasets": [{"label": num, "data": data}]}
    return None


def summarize(question: str, columns: list[str], rows: list, row_count: int | None = None, truncated: bool = False,
              masked: list | None = None) -> str:
    """A short factual description computed from the returned rows only: size, extremes, totals, or the change over time. When the
    result was cut at the row limit the text says so and gives no totals, so it never presents a partial result as complete."""
    rows = _rows_as_dicts(columns, rows)
    n = row_count if row_count is not None else len(rows)
    if n == 0:
        return "The query ran successfully but returned no rows."
    scope = (f"Only the first {n:,} matching rows were returned (row limit), so the figures below describe those rows, not all "
             "matching records." if truncated else "")
    if n == 1 and len(columns) == 1:
        return f"The answer is {_fmt(rows[0][columns[0]])} ({columns[0]})."
    _k, nums, dates, cats = _shape(columns, rows)
    head = scope or f"{n:,} row{'s' if n != 1 else ''} returned."
    if n == 1:
        parts = [f"{c} = {_fmt(rows[0][c])}" for c in columns[:6]]
        return "One row: " + ", ".join(parts) + "."
    if not nums:
        return head
    num = nums[0]
    vals = [(r, r[num]) for r in rows if r.get(num) is not None]
    if not vals:
        return head
    where = "In the rows shown, " if truncated else ""
    if dates:
        d = dates[0]
        series = sorted(((str(r[d]), float(v)) for r, v in vals if r.get(d) is not None), key=lambda p: p[0])
        if len({p[0] for p in series}) < len(series):
            # several series share the dates (revenue per country per month): the first and last rows belong to different
            # series, so "went from .. to .." would compare unrelated figures; the change is given for the summed series instead
            summed: dict = {}
            for k, v in series:
                summed[k] = summed.get(k, 0.0) + v
            series = sorted(summed.items())
            if truncated:
                series = []
            num = f"total {num}"
        if len(series) >= 2:
            first, last = series[0], series[-1]
            change = ""
            if first[1]:
                pct = (last[1] - first[1]) / abs(first[1]) * 100
                change = f" ({'+' if pct >= 0 else ''}{pct:.1f}%)"
            peak = max(series, key=lambda p: p[1])
            return (f"{head} {where}{num} went from {_fmt(first[1])} ({first[0]}) to {_fmt(last[1])} ({last[0]}){change}; "
                    f"the highest value was {_fmt(peak[1])} ({peak[0]}).")
    hidden = {m for m in (masked or [])}
    label = next((c for c in cats if c not in hidden), None)        # a masked value ("L****") does not identify anything
    id_col = None if label else next((c for c in columns if _id_like(c) and c not in hidden), None)
    hi = max(vals, key=lambda x: float(x[1]))
    lo = min(vals, key=lambda x: float(x[1]))
    total = sum(float(v) for _r, v in vals)

    def side(word, pick):
        same = sum(1 for _r, v in vals if float(v) == float(pick[1]))
        who = _label(pick[0], label, id_col)
        if same > 1:
            return f"{word} {num}: {_fmt(pick[1])} ({same:,} rows" + (f", e.g. {who})" if who else ")")
        return f"{word} {num}: " + (f"{who} ({_fmt(pick[1])})" if who else _fmt(pick[1]))
    if float(hi[1]) == float(lo[1]):
        text = f"{head} {where}{num} is {_fmt(hi[1])} in every row."
    else:
        text = f"{head} {where}{side('highest', hi)}; {side('lowest', lo)}."
    if label and not truncated and not any(w in num.lower() for w in ("avg", "average", "mean", "rate", "pct", "percent", "ratio")):
        text += f" Total across {len(vals):,} {label} values: {_fmt(total)}."
    return text.replace(". highest", ". Highest")
