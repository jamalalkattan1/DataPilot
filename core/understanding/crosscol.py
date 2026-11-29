"""Stage 4 - Cross-column analysis (within one table, from the data only).

  - candidate keys: single columns that are complete and unique (exact counts, stage 2) and MINIMAL composite keys (pairs, then
    triples when no pair is a key): the natural key of a bridge or line table, verified with an exact DISTINCT count;
  - functional dependencies A -> B (every value of A has one value of B), tolerant to a little dirt (<= 2 % violating groups):
    denormalised attributes (a code that determines its label, a parent reference that determines a copied parent attribute);
  - date ordering: for every pair of date columns, the share of rows where one precedes the other (a lifecycle order);
  - category <-> date links: a date that is filled only for some values of a category (status 'shipped' -> ship date set);
  - sequences: an integer that numbers 1..n inside each group of another column (line numbers, versions) - a composite key part;
  - derived columns: c = a * b, c = a + b, c = a - b, c = a * b * (1 - d) on the sampled rows (line total = quantity x price);
    and duplicated columns (a = b on (nearly) every row).
Every finding carries counts (numerator / denominator) so its confidence is calibrated by its sample size."""
from __future__ import annotations

import itertools

from core.understanding.common import Reader, claim

DATE_TYPES = {"date", "datetime"}
MEASURE_TYPES = {"amount", "decimal_measure", "integer", "small_integer", "fraction", "number"}
ID_TYPES = {"integer_key_like", "integer_reference", "code"}
CATEGORY_TYPES = {"category", "boolean", "two_letter_code", "three_letter_code"}
NOT_KEY_TYPES = {"free_text", "amount", "decimal_measure", "fraction", "boolean"}
FD_TOLERANCE = 0.02


def analyze(engine, schema, structure: dict, profiles: dict, patterns: dict, reader: Reader) -> dict:
    out = {}
    for t, info in schema.tables.items():
        rows = (structure["tables"].get(t) or {}).get("rows")
        if info.get("kind") != "table" or not rows or rows < 2:
            out[t] = {}
            continue
        cols = [c["name"] for c in info["columns"]]
        meta = {c: _meta(c, profiles.get(t) or {}, patterns.get(t) or {}) for c in cols}
        res = {"keys": _keys(reader, t, rows, meta), "functional_dependencies": _fds(reader, t, rows, meta),
               "date_order": _date_order(reader, t, rows, meta), "category_date_links": _cat_date(reader, t, rows, meta),
               "sequences": _sequences(reader, t, rows, meta)}
        res.update(_derived(reader, t, rows, meta))
        out[t] = res
    return out


def _meta(c, prof, pats):
    p = (prof.get("columns") or {}).get(c) or {}
    ex = p.get("exact") or {}
    vt = ((pats.get(c) or {}).get("value_type") or {}).get("value")
    return {"distinct": ex.get("distinct", p.get("distinct_count")), "non_null": ex.get("non_null"),
            "null_fraction": ex.get("null_fraction", p.get("null_fraction") or 0), "unique": ex.get("unique"),
            "complete_unique": ex.get("complete_and_unique"), "type": vt}


# --------------------------------------------------------------------------------------------------------------------- keys
def _keys(reader, t, rows, meta):
    q = reader.q
    single = [c for c, m in meta.items() if m["complete_unique"]]
    out = [claim([c], 1.0, [f"{rows} rows, {rows} distinct non-null values"], observed=True, stage=4) if meta[c]["type"] not in
           NOT_KEY_TYPES | DATE_TYPES else {**claim([c], 0.3, [f"unique, but its values are {meta[c]['type']} values (unique by accident)"],
                                                     stage=4), "accidental": True} for c in single]
    cand = [c for c, m in meta.items() if not m["complete_unique"] and (m["null_fraction"] or 0) == 0 and (m["distinct"] or 0) >= 2
            and m["type"] not in NOT_KEY_TYPES]
    cand = sorted(cand, key=lambda c: -(meta[c]["distinct"] or 0))[:10]
    found = []
    for a, b in itertools.combinations(cand, 2):
        if (meta[a]["distinct"] or 0) * (meta[b]["distinct"] or 0) < rows:
            continue
        got = reader.one(f"SELECT COUNT(*) FROM (SELECT DISTINCT {q(a)}, {q(b)} FROM {q(t)}) x")
        if got is not None and int(got[0]) == rows:
            found.append([a, b])
    if not found and len(cand) <= 7 and rows <= 500_000:
        for tri in itertools.combinations(cand, 3):
            if _prod(meta, tri) < rows:
                continue
            got = reader.one(f"SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(q(c) for c in tri)} FROM {q(t)}) x")
            if got is not None and int(got[0]) == rows:
                found.append(list(tri))
    for k in found:
        near = [c for c in k if (meta[c]["distinct"] or 0) >= 0.9 * rows]
        if near:   # unique only because one part is almost unique by itself: an accident of the data, not a natural key
            out.append({**claim(k, 0.3, [f"{rows} distinct combinations, but {', '.join(near)} is almost unique alone"], stage=4),
                        "accidental": True})
        else:
            out.append(claim(k, 1.0, [f"{rows} rows, {rows} distinct combinations; no column alone is unique"], observed=True, stage=4))
    return out


def _prod(meta, cols):
    p = 1
    for c in cols:
        p *= meta[c]["distinct"] or 0
    return p


# ---------------------------------------------------------------------------------------------------------- dependencies
def _fds(reader, t, rows, meta):
    q = reader.q
    lhs = [c for c, m in meta.items() if not m["unique"] and 2 <= (m["distinct"] or 0) <= rows * 0.9
           and m["type"] not in ("free_text", "fraction", "decimal_measure", "amount")]
    lhs = sorted(lhs, key=lambda c: -(meta[c]["distinct"] or 0))[:8]
    out = []
    for a in lhs:
        rhs = [c for c, m in meta.items() if c != a and 2 <= (m["distinct"] or 0) <= (meta[a]["distinct"] or 0)][:20]
        if not rhs:
            continue
        sel = ", ".join(f"COUNT(DISTINCT {q(b)}) AS n{i}" for i, b in enumerate(rhs))
        agg = ", ".join(f"SUM(CASE WHEN n{i} > 1 THEN 1 ELSE 0 END)" for i in range(len(rhs)))
        got = reader.one(f"SELECT COUNT(*), {agg} FROM (SELECT {q(a)}, {sel} FROM {q(t)} WHERE {q(a)} IS NOT NULL "
                         f"GROUP BY {q(a)} HAVING COUNT(*) > 1) g")
        if got is None or not got[0]:
            continue
        groups = int(got[0])
        for i, b in enumerate(rhs):
            bad = int(got[i + 1] or 0)
            if groups >= 5 and bad / groups <= FD_TOLERANCE:
                conf = min(0.95, 0.5 + 0.1 * min(groups, 40) ** 0.5) * (1 - bad / groups)
                out.append({"lhs": a, "rhs": b, **claim(f"{a} -> {b}", conf,
                            [f"{groups - bad} of {groups} repeated values of {a} have one value of {b}"], stage=4),
                            "groups": groups, "violations": bad})
    return out


# ---------------------------------------------------------------------------------------------------------------- dates
def _date_order(reader, t, rows, meta):
    q = reader.q
    ds = [c for c, m in meta.items() if m["type"] in DATE_TYPES][:10]
    pairs = list(itertools.combinations(ds, 2))
    if not pairs or reader.engine.dialect.name != "sqlite":
        return []
    parts = []
    for a, b in pairs:
        ja, jb = f"julianday({q(a)})", f"julianday({q(b)})"
        parts += [f"SUM(CASE WHEN {ja} < {jb} THEN 1 ELSE 0 END)", f"SUM(CASE WHEN {ja} = {jb} THEN 1 ELSE 0 END)",
                  f"SUM(CASE WHEN {ja} > {jb} THEN 1 ELSE 0 END)"]
    got = reader.one(f"SELECT {', '.join(parts)} FROM {q(t)}")
    if got is None:
        return []
    out = []
    for i, (a, b) in enumerate(pairs):
        lt, eq, gt = (int(x or 0) for x in got[3 * i:3 * i + 3])
        n = lt + eq + gt
        if n < 5:
            continue
        if lt + eq >= gt:
            first, second, ok = a, b, lt + eq
        else:
            first, second, ok = b, a, gt + eq
        share = ok / n
        out.append({"first": first, "second": second, "rows_compared": n, "in_order": ok, "same_day": eq,
                    **claim(f"{first} <= {second}", share if share >= 0.9 else share * 0.5,
                            [f"{first} is on or before {second} in {ok} of {n} rows with both dates"], stage=4)})
    return out


def _cat_date(reader, t, rows, meta):
    q = reader.q
    cats = [c for c, m in meta.items() if m["type"] in CATEGORY_TYPES and 2 <= (m["distinct"] or 0) <= 30]
    ds = [c for c, m in meta.items() if m["type"] in DATE_TYPES and 0 < (m["null_fraction"] or 0) < 1]
    out = []
    for cat in cats[:6]:
        if not ds:
            break
        got = reader.all(f"SELECT {q(cat)}, COUNT(*), {', '.join(f'COUNT({q(d)})' for d in ds)} FROM {q(t)} GROUP BY {q(cat)}")
        if not got:
            continue
        for j, d in enumerate(ds):
            filled, empty = [], []
            for r in got:
                n, k = int(r[1]), int(r[2 + j])
                if n < 3:
                    continue
                (filled if k / n >= 0.95 else empty if k / n <= 0.05 else []).append(str(r[0]))
            mixed = sum(1 for r in got if int(r[1]) >= 3 and 0.05 < int(r[2 + j]) / int(r[1]) < 0.95)
            if filled and empty and mixed == 0:
                out.append({"category": cat, "date": d, "filled_for": sorted(filled), "empty_for": sorted(empty),
                            **claim(f"{d} is set only when {cat} is one of {sorted(filled)}", 0.85,
                                    [f"{d} filled for >=95% of rows with {cat} in {sorted(filled)} and <=5% otherwise"], stage=4)})
    return out


# ------------------------------------------------------------------------------------------------------------ sequences
def _sequences(reader, t, rows, meta):
    q = reader.q
    seq = [c for c, m in meta.items() if m["type"] in ("small_integer", "integer", "integer_reference") and not m["unique"]][:4]
    grp = [c for c, m in meta.items() if not m["unique"] and 2 <= (m["distinct"] or 0) <= rows * 0.9 and m["type"] not in DATE_TYPES]
    out = []
    for s in seq:
        for g in grp:
            if g == s:
                continue
            got = reader.one(f"SELECT COUNT(*), SUM(CASE WHEN mn = 1 AND mx = n AND d = n THEN 1 ELSE 0 END), SUM(CASE WHEN n > 1 THEN 1 ELSE 0 END) "
                             f"FROM (SELECT MIN({q(s)}) mn, MAX({q(s)}) mx, COUNT(*) n, COUNT(DISTINCT {q(s)}) d FROM {q(t)} "
                             f"WHERE {q(g)} IS NOT NULL GROUP BY {q(g)}) x")
            if got is None or not got[0]:
                continue
            n, ok, multi = int(got[0]), int(got[1] or 0), int(got[2] or 0)
            if multi >= 5 and ok / n >= 0.95:
                out.append({"column": s, "within": g, "groups": n, **claim(f"{s} numbers 1..n within {g}", ok / n,
                            [f"{ok} of {n} groups of {g} number {s} 1..n without gaps"], stage=4)})
                break
    return out


# -------------------------------------------------------------------------------------------------------------- derived
def _derived(reader, t, rows, meta):
    q = reader.q
    nums = [c for c, m in meta.items() if m["type"] in MEASURE_TYPES and not m["complete_unique"]][:8]
    if len(nums) < 2:
        return {"derived": [], "duplicate_columns": []}
    got = reader.all(f"SELECT {', '.join(q(c) for c in nums)} FROM {reader.sample_clause(t, 400, rows)} s") or []
    data = [[_f(v) for v in r] for r in got]
    idx = {c: i for i, c in enumerate(nums)}
    derived, dup = [], []

    def share(fn, cols):
        ok = n = 0
        for r in data:
            vals = [r[idx[c]] for c in cols]
            if any(v is None for v in vals):
                continue
            n += 1
            ok += fn(*vals)
        return ok, n

    close = lambda x, y: abs(x - y) <= max(0.011, 0.005 * abs(y))  # noqa: E731
    for a, b in itertools.combinations(nums, 2):
        ok, n = share(lambda x, y: close(x, y), (a, b))
        if n >= 20 and ok / n >= 0.98:
            dup.append(claim(f"{a} = {b}", ok / n, [f"equal on {ok} of {n} sampled rows"], stage=4))
    for c in nums:
        for a, b in itertools.combinations([x for x in nums if x != c], 2):
            for op, fn in (("*", lambda x, y, z: close(x * y, z)), ("+", lambda x, y, z: close(x + y, z))):
                ok, n = share(fn, (a, b, c))
                if n >= 20 and ok / n >= 0.95 and _nontrivial(data, idx, a, b):
                    derived.append({"column": c, "formula": f"{a} {op} {b}", **claim(f"{c} = {a} {op} {b}", ok / n,
                                    [f"holds on {ok} of {n} sampled rows"], stage=4)})
            for x, y in ((a, b), (b, a)):
                ok, n = share(lambda u, v, z: close(u - v, z), (x, y, c))
                if n >= 20 and ok / n >= 0.95 and _nontrivial(data, idx, x, y):
                    derived.append({"column": c, "formula": f"{x} - {y}", **claim(f"{c} = {x} - {y}", ok / n,
                                    [f"holds on {ok} of {n} sampled rows"], stage=4)})
            for d in nums:
                if d in (a, b, c) or meta[d]["type"] != "fraction":
                    continue
                ok, n = share(lambda x, y, z, w: close(x * y * (1 - w), z), (a, b, c, d))
                if n >= 20 and ok / n >= 0.95:
                    derived.append({"column": c, "formula": f"{a} * {b} * (1 - {d})", **claim(f"{c} = {a} * {b} * (1 - {d})", ok / n,
                                    [f"holds on {ok} of {n} sampled rows"], stage=4)})
    return {"derived": derived, "duplicate_columns": dup}


def _nontrivial(data, idx, a, b):
    """x*y = z or x+y = z is trivial when one operand is (almost) always 0 or 1."""
    for c in (a, b):
        vals = [r[idx[c]] for r in data if r[idx[c]] is not None]
        if vals and sum(1 for v in vals if v in (0.0, 1.0)) / len(vals) > 0.8:
            return False
    return True


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
