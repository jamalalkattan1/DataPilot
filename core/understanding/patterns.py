"""Stage 3 - Data pattern discovery.

Per column, from a bounded spread sample of RAW values (never from the column name):
  - the shape of every value (integer, decimal, ISO date, other date formats, timestamp, e-mail, URL, phone, UUID, JSON, boolean
    word, prefixed code such as 'C000123' / 'SKU-..', percentage, currency-formatted amount, upper / lower / mixed text);
  - the dominant pattern and its share; a FORMAT INCONSISTENCY when several patterns are significant (dates as 2024-01-31 and
    31/01/2024 in one column, numbers stored as text next to text);
  - dirty values: surrounding whitespace, empty strings, sentinels ('N/A', '-', 'null', '0000-00-00', '9999-12-31', -1 / 999999);
  - categorical variants: values that are equal after case-folding and trimming ('Retail', 'retail', 'RETAIL ');
  - a VALUE TYPE claim (with evidence and confidence) that later stages build on.
Sensitive columns (the profiler marks them) keep patterns only: no values are retained."""
from __future__ import annotations

import json
import re
from collections import Counter

from core.understanding.common import Reader, claim

SHAPES = [
    ("empty", re.compile(r"^$")),
    ("iso_date", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("iso_datetime", re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")),
    ("dmy_date", re.compile(r"^\d{1,2}[/.]\d{1,2}[/.]\d{4}$")),
    ("ymd_slash_date", re.compile(r"^\d{4}/\d{1,2}/\d{1,2}$")),
    ("compact_date", re.compile(r"^(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$")),
    ("integer", re.compile(r"^[+-]?\d+$")),
    ("decimal", re.compile(r"^[+-]?\d*\.\d+$")),
    ("percentage", re.compile(r"^[+-]?\d+(\.\d+)?\s?%$")),
    ("currency_amount", re.compile(r"^[$€£¥]\s?[+-]?[\d,]+(\.\d+)?$|^[+-]?[\d,]+(\.\d+)?\s?(EUR|USD|GBP|PLN|\$|€|£)$")),
    ("email", re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")),
    ("url", re.compile(r"^(https?://|www\.)\S+$", re.I)),
    ("uuid", re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)),
    ("phone", re.compile(r"^\+?[\d\s().-]{7,20}$")),
    ("boolean_word", re.compile(r"^(y|n|yes|no|true|false|t|f)$", re.I)),
    ("numbered_label", re.compile(r"^[A-Z][a-z]{2,}( [A-Za-z][a-z]+)* \d{1,6}$")),   # 'Branch 01', 'Emp 0001': a label, not a code
    ("prefixed_code", re.compile(r"^[A-Za-z]{1,6}[-_ ]?\d{2,}([-_][A-Za-z0-9]+)*$")),
    ("alnum_code", re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_\-/.]{3,}$")),
    ("json", re.compile(r"^\s*[\[{].*[\]}]\s*$", re.S)),
    ("upper_word", re.compile(r"^[A-Z][A-Z_ ]*$")),
    ("text", re.compile(r".+", re.S)),
]
SENTINELS = {"n/a", "na", "-", "--", "?", "null", "none", "nil", "unknown", "0000-00-00", "9999-12-31", "1900-01-01", "tbd", "#n/a"}


def shape(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean_word"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "decimal" if not float(v).is_integer() else "integer"
    if isinstance(v, (bytes, bytearray)):
        return "binary"
    s = str(v)
    t = s.strip()
    for name, rx in SHAPES:
        if rx.match(t):
            return name
    return "text"


def discover(engine, schema, structure: dict, profiles: dict, reader: Reader, sample: int = 300) -> dict:
    out = {}
    for t, info in schema.tables.items():
        rows = (structure["tables"].get(t) or {}).get("rows")
        if info.get("kind") != "table" or not rows:
            out[t] = {}
            continue
        cols = [c["name"] for c in info["columns"]][:120]
        src = reader.sample_clause(t, sample, rows)
        got = reader.all(f"SELECT {', '.join(reader.q(c) for c in cols)} FROM {src} s")
        if got is None:
            got = reader.all(f"SELECT {', '.join(reader.q(c) for c in cols)} FROM (" + reader.limit(f"SELECT * FROM {reader.q(t)}", sample) + ") s") or []
        tab = {}
        for j, c in enumerate(cols):
            prof = ((profiles.get(t) or {}).get("columns") or {}).get(c) or {}
            tab[c] = column_patterns([r[j] for r in got], prof)
        out[t] = tab
    return out


def column_patterns(values: list, prof: dict) -> dict:
    sensitive = bool(prof.get("sensitive"))
    non_null = [v for v in values if v is not None]
    shapes = Counter(shape(v) for v in non_null)
    n = len(non_null)
    res = {"sampled": len(values), "non_null": n, "patterns": dict(shapes.most_common(6))}
    if not n:
        res["value_type"] = claim(None, 0.0, ["no non-empty values in the sample"], stage=3)
        return res
    dom, cnt = shapes.most_common(1)[0]
    res["pattern"], res["pattern_share"] = dom, round(cnt / n, 3)
    significant = [s for s, k in shapes.items() if k / n >= 0.05 and s not in ("empty",)]
    issues = []
    if len(significant) > 1 and not set(significant) <= {"integer", "decimal"} and not set(significant) <= {"upper_word", "text"}:
        issues.append("inconsistent formats: " + ", ".join(f"{s} {round(100 * shapes[s] / n)}%" for s in significant))
    strs = [v for v in non_null if isinstance(v, str)]
    pad = sum(1 for s in strs if s != s.strip())
    if pad:
        issues.append(f"{pad} value(s) with surrounding whitespace")
    if shapes.get("empty"):
        issues.append(f"{shapes['empty']} empty string(s)")
    sentinels = sorted({s.strip() for s in strs if s.strip().lower() in SENTINELS})
    if sentinels:
        issues.append("sentinel values: " + ", ".join(sentinels[:5]))
    nums_as_text = sum(1 for s in strs if shape(s) in ("integer", "decimal"))
    if strs and nums_as_text and nums_as_text < len(strs):
        issues.append(f"{nums_as_text} numeric value(s) stored as text among text")
    variants = {}
    if strs and len(set(strs)) <= 60:
        groups = {}
        for s in set(strs):
            groups.setdefault(s.strip().casefold(), set()).add(s)
        variants = {k: sorted(v) for k, v in groups.items() if len(v) > 1}
        if variants:
            issues.append(f"{len(variants)} categorical value(s) spelled several ways (case / spacing)")
    res["issues"] = issues
    if variants and not sensitive:
        res["category_variants"] = variants
    if sentinels and not sensitive:
        res["sentinels"] = sentinels
    res["value_type"] = _value_type(dom, cnt / n, non_null, prof, variants)
    if not sensitive:
        res["examples"] = [str(v)[:40] for v, _ in Counter(map(str, non_null)).most_common(5)]
    return res


def _value_type(dom: str, share: float, vals: list, prof: dict, variants: dict) -> dict:
    ev = [f"{round(100 * share)}% of sampled values have the shape {dom}"]
    distinct = len(set(map(str, vals)))
    n = len(vals)
    uniq = distinct / n if n else 0
    ex = prof.get("exact") or {}
    if ex.get("non_null"):   # exact counts (stage 2) beat the sample: a reference into a big table looks unique in 300 rows
        uniq = ex["distinct"] / ex["non_null"]
    if dom in ("iso_date", "dmy_date", "ymd_slash_date", "compact_date"):
        return claim("date", share, ev, stage=3)
    if dom == "iso_datetime":
        return claim("datetime", share, ev, stage=3)
    if dom in ("email", "url", "uuid", "percentage", "currency_amount", "json"):
        return claim(dom, share, ev, stage=3)
    if dom == "phone" and uniq >= 0.5:
        return claim("phone", share * 0.9, ev, stage=3)
    if dom == "boolean_word" or (dom == "integer" and set(map(str, vals)) <= {"0", "1"} and n >= 10):
        return claim("boolean", share, ev + ["only two values"], stage=3)
    if dom in ("integer", "decimal"):
        nums = [float(v) for v in vals if shape(v) in ("integer", "decimal")]
        if not nums:
            return claim("number", share * 0.6, ev, stage=3)
        mn, mx = min(nums), max(nums)
        ints = all(float(x).is_integer() for x in nums)
        ev.append(f"range {mn:g}..{mx:g}, {distinct} distinct of {n}")
        if ints and 1900 <= mn and mx <= 2100 and distinct <= 30:
            return claim("year", 0.8 * share, ev, stage=3)
        if not ints and 0 <= mn and mx <= 1:
            return claim("fraction", 0.8 * share, ev, stage=3)
        if not ints:
            decs = [len(str(v).split(".")[1]) for v in vals if isinstance(v, (str, float)) and "." in str(v)]
            two = decs and sum(1 for d in decs if d <= 2) / len(decs) >= 0.9
            return claim("amount" if two else "decimal_measure", (0.8 if two else 0.65) * share,
                         ev + (["values have at most 2 decimals"] if two else []) + (["negative values occur"] if mn < 0 else []), stage=3)
        if ints and uniq >= 0.95:
            return claim("integer_key_like", 0.7 * share, ev + ["near-unique integers"], stage=3)
        if ints and ex.get("distinct", distinct) >= 50 and uniq < 0.95:
            return claim("integer_reference", 0.65 * share, ev + [f"{ex.get('distinct', distinct)} distinct integers that repeat "
                                                                  f"(an identifier used by several rows)"], stage=3)
        if ints and mn >= 0 and uniq < 0.2 and mx <= 10_000:
            return claim("small_integer", 0.7 * share, ev + ["few repeated non-negative integers (a count, a code or a reference)"], stage=3)
        return claim("integer", 0.6 * share, ev, stage=3)
    if dom == "numbered_label":
        return claim("label", 0.6 * share, ev + ["a word followed by a number: a generated or default name"], stage=3)
    if dom in ("prefixed_code", "alnum_code"):
        return claim("code", (0.8 if uniq >= 0.9 else 0.6) * share, ev + [f"{distinct} distinct of {n}"], stage=3)
    if dom in ("upper_word", "text"):
        strs = [str(v).strip() for v in vals]
        up = {s.upper() for s in strs}
        if all(len(s) == 3 and s.isalpha() for s in strs) and distinct <= 40:
            return claim("three_letter_code", 0.75 * share, ev + ["three-letter alphabetic codes"], stage=3)
        if all(len(s) == 2 and s.isalpha() for s in strs) and distinct <= 60:
            return claim("two_letter_code", 0.75 * share, ev + ["two-letter alphabetic codes"], stage=3)
        if distinct <= 30 and uniq <= 0.5:
            norm = len({s.casefold() for s in strs})
            return claim("category", 0.8 * share, ev + [f"{norm} distinct categories after case-folding ({distinct} spellings)"], stage=3)
        avg = sum(len(s) for s in strs) / len(strs)
        if uniq >= 0.8 and avg <= 60:
            return claim("label", 0.65 * share, ev + ["near-unique short text"], stage=3)
        if avg > 60:
            return claim("free_text", 0.7 * share, ev + [f"average length {avg:.0f}"], stage=3)
        return claim("text", 0.5 * share, ev, stage=3)
    if prof.get("sensitive") and prof.get("sensitive_source") == "values":
        return claim("personal_data", 0.7, ["values look like personal data"], stage=3)
    return claim("unknown", 0.2, ev, stage=3)
