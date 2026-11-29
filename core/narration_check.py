"""Facts for the narration and a check of the narration against the result it describes.

The narration is written by a small local model. Before this module it saw only the first five rows, so it described those five as if
they were the whole answer (5 of 13 columns, 5 of 24 countries) and generalised from them ("each customer has 7 invoices" when one
has 6; "ranges from 45.62" when the minimum is 36.64), and it added scale words that are not in the data ("$1.98 million").

`facts()` gives the model every row of a small result plus exact statistics of each column, computed here, so ranges, totals and
"all / each" statements can be read instead of guessed. `problems()` checks the written text against the full result: stated
ranges must be a column's real minimum and maximum, "each / every / all ... N" must hold for every row, scale words must match the
values, numbers must occur in the result (or its statistics, or the question), and a list of a small result must either name every
row or say that it names only some. Every problem found is specific, so the model can be asked once to correct it."""
from __future__ import annotations

import math
import re
from decimal import Decimal

_UNIT_WORDS = {"milliseconds": "milliseconds", "millisecond": "milliseconds", "ms": "milliseconds", "seconds": "seconds",
               "secs": "seconds", "minutes": "minutes", "mins": "minutes", "hours": "hours", "bytes": "bytes", "kb": "kilobytes",
               "mb": "megabytes", "cents": "cents", "pct": "percent", "percent": "percent", "percentage": "percent", "kg": "kilograms",
               "km": "kilometres", "days": "days"}


def _num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float, Decimal)):
        f = float(v)
        return f if math.isfinite(f) else None
    return None


def _rows(columns, rows) -> list[dict]:
    return [r if isinstance(r, dict) else dict(zip(columns, r)) for r in rows]


def column_stats(columns: list, rows: list) -> dict:
    out = {}
    rs = _rows(columns, rows)
    for c in columns:
        vals = [r.get(c) for r in rs]
        nums = [x for x in (_num(v) for v in vals) if x is not None]
        nulls = sum(v is None for v in vals)
        if nums and len(nums) >= len([v for v in vals if v is not None]):
            s = {"min": _clean(min(nums)), "max": _clean(max(nums)), "sum": _clean(sum(nums)), "avg": _clean(sum(nums) / len(nums))}
            if min(nums) == max(nums):
                s["same_in_every_row"] = True
        else:
            distinct = {str(v) for v in vals if v is not None}
            s = {"distinct_values": len(distinct)}
        if nulls:
            s["empty"] = nulls
        out[c] = s
    return out


def _clean(x: float):
    return int(x) if float(x).is_integer() else round(x, 4)


def unit_notes(columns: list) -> list:
    notes = []
    for c in columns:
        words = [w.lower() for w in re.findall(r"[A-Za-z][a-z]*|[A-Z]+(?![a-z])", str(c))]
        for w in words:
            if w in _UNIT_WORDS:
                notes.append(f"{c} is in {_UNIT_WORDS[w]}")
                break
    return notes


def sql_units(sql: str, dialect: str | None = None) -> list:
    """Units of output columns computed from a column whose name states a unit: SUM(Milliseconds) AS TotalDuration is in
    milliseconds although its own name says nothing."""
    try:
        import sqlglot
        from sqlglot import exp
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    notes = []
    for item in (select.expressions if select is not None else []):
        name = item.alias_or_name
        if unit_notes([name]):
            continue
        for c in item.find_all(exp.Column):
            u = unit_notes([c.name])
            if u:
                notes.append(f"{name} is in {u[0].split(' is in ')[1]} (computed from {c.name})")
                break
    return notes


def facts(columns: list, rows: list, row_count: int, *, max_rows: int = 40, truncated: bool = False,
          total_rows: int | None = None) -> dict:
    """What the narration may use: rows (all of a small result, else the first ones), exact column statistics, sizes, units."""
    shown = rows if len(rows) <= max_rows else rows[:15]
    f = {"rows": shown, "rows_shown": len(shown), "row_count": row_count, "column_stats": column_stats(columns, rows),
         "units": unit_notes(columns)}
    if truncated:
        f["cut_off_at"] = row_count
        if total_rows is not None:
            f["total_matching_rows"] = total_rows
    return f


# ------------------------------------------------------------------ checks ---
_SCALE = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6, "mn": 1e6, "billion": 1e9, "bn": 1e9, "b": 1e9}
_NUM_RE = re.compile(r"(?<![\w.])[-−]?\$?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*(%|percent\b)?(?:\s*(thousand|million|billion|mn|bn|k|m|b)\b)?",
                     re.I)
_PARTIAL = re.compile(r"(?i)\b(first|top|including|includes|such as|among|for example|e\.g\.|led by|followed by|highest|lowest|"
                      r"largest|smallest|most|least|out of|of the \d|of all|examples?|some of|several|at least|the rest|others?|"
                      r"remaining|and \d+ (more|other))\b")


def _numbers(text: str) -> list:
    out = []
    for m in _NUM_RE.finditer(text or ""):
        raw = m.group(1).replace(",", "") + (m.group(2) or "")
        try:
            v = float(raw)
        except ValueError:
            continue
        scale = _SCALE.get((m.group(4) or "").lower(), 1.0)
        out.append((m.group(0).strip(), v, scale, bool(m.group(3))))
    return out


def _close(a: float, b: float) -> bool:
    if a == b:
        return True
    if float(a).is_integer() and float(b).is_integer():
        return False      # whole numbers (counts) must match exactly: 499 is not 500
    for d in (0, 1, 2):
        if round(b, d) == round(a, d) and abs(a - b) < max(0.5 * 10 ** -d, 1e-9) * 1.0001:
            return True
    return abs(a - b) <= 0.005 * max(abs(a), abs(b))


_WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                 "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
                 "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "hundred": 100}
_NUMBER_TOKEN = r"(\$?[\d,]+(?:\.\d+)?|" + "|".join(_WORD_NUMBERS) + r")"
_TOTALITY = re.compile(r"(?i)\b(there (?:are|were|is)|in total|a total of|total of|altogether|overall|all)\b")


def _token_value(tok: str) -> float:
    t = tok.lower().lstrip("$").replace(",", "")
    return float(_WORD_NUMBERS[t]) if t in _WORD_NUMBERS else float(t)


def is_list_problem(problem: str) -> bool:
    """A problem that only says a list is partial (every stated fact is right)."""
    return "as if they were all of them" in problem


def problems(narration: str, question: str, columns: list, rows: list, row_count: int, *, total_rows: int | None = None,
             truncated: bool = False, completeness: dict | None = None) -> list:
    text = narration or ""
    rs = _rows(columns, rows)
    stats = column_stats(columns, rows)
    comp = completeness or {}
    known = [x for r in rs for x in (_num(v) for v in r.values()) if x is not None]
    known += [float(v) for s in stats.values() for k, v in s.items() if k in ("min", "max", "sum", "avg", "distinct_values", "empty")]
    known += [float(row_count), float(len(rows))] + ([float(total_rows)] if total_rows is not None else [])
    known += [v for _r, v, _s, _p in _numbers(question)]
    found = []
    # 1. scale words the data does not support ("$1.98 million" for 1.98)
    for raw, v, scale, _pct in _numbers(text):
        if scale != 1.0 and not any(_close(v * scale, k) for k in known) and any(_close(v, k) for k in known):
            found.append(f"'{raw}' adds a scale word: the value in the result is {v:g}, not {v * scale:,.0f}.")
    # 2. stated ranges must be the real minimum and maximum of a column
    for m in re.finditer(r"(?i)\b(?:rang\w*|between|varies|varying|vary)\b[^.]{0,40}?\$?([\d,]+(?:\.\d+)?)\s*(?:to|and|-|–)\s*\$?([\d,]+(?:\.\d+)?)",
                         text):
        lo, hi = sorted(float(g.replace(",", "")) for g in m.groups())
        ok = any("min" in s and _close(lo, float(s["min"])) and _close(hi, float(s["max"])) for s in stats.values())
        if not ok:
            real = "; ".join(f"{c}: {s['min']} to {s['max']}" for c, s in stats.items() if "min" in s and s["min"] != s["max"])
            found.append(f"The range '{m.group(0).strip()}' is not the real range of the result ({real}).")
    # 3. "each / every / all ... N" must hold in every row
    for m in re.finditer(r"(?i)\b(each|every|all)\b[^.;:]{0,60}?\b(has|have|had|made|with|of)\s+(?:exactly\s+)?" + _NUMBER_TOKEN + r"\b",
                         text):
        v = _token_value(m.group(3))
        if len(rs) > 1 and not any(s.get("same_in_every_row") and _close(v, float(s["min"])) for s in stats.values()):
            vary = [f"{c} {s['min']} to {s['max']}" for c, s in stats.items() if "min" in s and any(_close(v, x) for x in (s["min"], s["max"]))]
            found.append(f"'{m.group(0).strip()}' is not true for every row" + (f" ({vary[0]})" if vary else "") + ".")
    # 4. numbers that occur nowhere in the result, its statistics or the question
    for raw, v, scale, pct in _numbers(text):
        if scale != 1.0 or (1900 <= v <= 2100 and float(v).is_integer()):
            continue
        cands = [v] + ([v / 100] if pct else [])
        if not any(_close(c, k) for c in cands for k in known) and not (v.is_integer() and v <= 12):
            found.append(f"The number {raw} does not occur in the result.")
    # 5. a small result presented as a complete list must name every row
    labels = _label_values(columns, rs)
    if labels and 2 < len(labels) <= 40 and not truncated:
        named = [x for x in labels if re.search(r"(?<!\w)" + re.escape(x) + r"(?!\w)", text, re.I)]
        if 2 <= len(named) < len(labels) and not _PARTIAL.search(text):
            found.append(f"The answer names {len(named)} of the {len(labels)} rows as if they were all of them; name every row or "
                         f"say that these are some of the {len(labels)}.")
    # 6. a cut-off or unverified result must not be presented as the total
    state = comp.get("state") or ("truncated" if truncated else "complete")
    shown = len(rows)
    if state in ("truncated", "unverified"):
        total = comp.get("total") if comp.get("total") is not None else total_rows
        for m in re.finditer(r"(?<![\w.,])" + _NUMBER_TOKEN + r"(?![\w.,])", text):
            try:
                v = _token_value(m.group(1))
            except ValueError:
                continue
            window = text[max(0, m.start() - 45): m.end() + 45]
            if _close(v, float(shown)) and (total is None or not _close(v, float(total))) and _TOTALITY.search(window) \
                    and not re.search(r"(?i)\b(first|shown|at least|of the|top)\b", window):
                found.append(f"The answer presents {shown:,} as the total, but the result was cut off at {shown:,} rows"
                             + (f"; {total:,} records match." if total is not None else "; the total is not known."))
                break
        # statistics of the rows shown (distinct values) presented as facts about every record
        partial = {float(s["distinct_values"]) for s in stats.values() if "distinct_values" in s}
        full = {float(x) for x in (total, row_count) if x is not None}
        for raw, v, scale, _pct in _numbers(text):
            window = text[max(0, text.find(raw) - 40): text.find(raw) + len(raw) + 40]
            if scale == 1.0 and v in partial and v not in full and re.search(r"(?i)\b(distinct|different|unique|across)\b", window) \
                    and not re.search(r"(?i)\b(first|shown|these)\b", window):
                found.append(f"'{raw}' counts distinct values among the {shown:,} rows shown only, not among all matching records.")
                break
    return list(dict.fromkeys(found))[:6]


def _label_values(columns, rs) -> list:
    for c in columns:
        vals = [r.get(c) for r in rs]
        if vals and all(isinstance(v, str) and v.strip() for v in vals) and len(set(vals)) == len(vals):
            return [str(v).strip() for v in vals if len(str(v).strip()) >= 2]
    return []


def listing(columns: list, rows: list, max_items: int = 15) -> str:
    """'A (13), B (8), ...' of a small result: the label column with the first numeric column."""
    rs = _rows(columns, rows)
    labels = _label_values(columns, rs)
    if not labels or len(rs) > max_items:
        return ""
    label_col = next(c for c in columns if [str(r.get(c)).strip() for r in rs if len(str(r.get(c)).strip()) >= 2] == labels)
    num_col = next((c for c in columns if c != label_col and all(_num(r.get(c)) is not None for r in rs)), None)
    items = [f"{r[label_col]}" + (f" ({_fmt(r[num_col])})" if num_col else "") for r in rs]
    return ", ".join(items)


def _fmt(v) -> str:
    f = _num(v)
    if f is None:
        return str(v)
    return f"{int(f):,}" if f.is_integer() else f"{f:,.2f}"
