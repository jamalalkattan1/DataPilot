"""Stage 2 - Data profiling.

Per column, from the data only:
  - a representative sample (the profiler's spread sample: every k-th row, not the first rows) with value statistics
    (type family, value kind, null fraction, distinct / uniqueness, min / max, top values, length statistics, key samples);
  - EXACT counts where affordable: non-null count and distinct count of every column in one bounded scan per table (tables up
    to EXACT_MAX_ROWS rows), so later stages do not reason from sample artefacts (a column unique in 500 sampled rows may not be
    unique; one with 3 sampled values may have 40);
  - numeric quantiles (p05 / p25 / p50 / p75 / p95) and skew from the sample; exact duplicate-row fraction per table;
  - bounded categorical sketches (exact value domains of low-cardinality columns, core/rag/profiler.py).
The output keeps the profiler's per-table format, plus "exact" and "distribution" entries, so every later stage and the index use
the same profiles."""
from __future__ import annotations

import copy

from core.rag import profiler
from core.understanding.common import Reader

EXACT_MAX_ROWS = 2_000_000


def profile(engine, schema, structure: dict, reader: Reader, sample_rows: int | None = None, collect_values: bool = True,
            base: dict | None = None) -> dict:
    """`base`: profiles already computed with the same settings (the indexer's); they are copied and completed, not recomputed."""
    from config import Config
    sample_rows = sample_rows or Config.INDEX_SAMPLE_ROWS   # the index's own settings: one set of profiles for every consumer
    out = {}
    for t, info in schema.tables.items():
        st = structure["tables"].get(t) or {}
        rows = st.get("rows")
        tinfo = {**info, "row_count": rows}
        prof = _base_or_new(engine, t, tinfo, base, sample_rows, collect_values, Config)
        prof["row_count"] = rows
        if rows and rows <= EXACT_MAX_ROWS and info.get("kind") == "table":
            _exact(reader, t, info, rows, prof)
        for c, p in (prof.get("columns") or {}).items():
            p["distribution"] = _distribution(p)
        out[t] = prof
    return out


def _base_or_new(engine, t, tinfo, base, sample_rows, collect_values, Config) -> dict:
    if base and (base.get(t) or {}).get("columns") is not None and not (base.get(t) or {}).get("error"):
        return copy.deepcopy(base[t])
    try:
        return profiler.profile_table(engine, t, tinfo, sample_rows=sample_rows, collect_values=collect_values,
                                      minmax_max_rows=Config.INDEX_MINMAX_MAX_ROWS, sketches=True,
                                      sketch_max_rows=Config.VALUE_SKETCH_MAX_ROWS, sketch_max_columns=Config.VALUE_SKETCH_MAX_COLUMNS)
    except Exception as exc:  # noqa: BLE001
        return {"columns": {}, "error": type(exc).__name__}


def _exact(reader: Reader, table: str, info: dict, rows: int, prof: dict) -> None:
    q = reader.q
    cols = [c["name"] for c in info["columns"]]
    for i in range(0, len(cols), 40):
        part = cols[i:i + 40]
        sel = ", ".join(f"COUNT({q(c)}), COUNT(DISTINCT {q(c)})" for c in part)
        got = reader.one(f"SELECT {sel} FROM {q(table)}")
        if got is None:
            continue
        for j, c in enumerate(part):
            p = prof.setdefault("columns", {}).setdefault(c, {})
            nn, dist = int(got[2 * j] or 0), int(got[2 * j + 1] or 0)
            p["exact"] = {"rows": rows, "non_null": nn, "null_fraction": round(1 - nn / rows, 4) if rows else 0.0, "distinct": dist,
                          "unique": nn > 0 and dist == nn, "complete_and_unique": nn == rows and dist == rows}
    if rows <= 1_000_000 and len(cols) <= 60:
        sel = ", ".join(q(c) for c in cols)
        got = reader.one(f"SELECT COUNT(*) FROM (SELECT DISTINCT {sel} FROM {q(table)}) x")
        if got is not None:
            prof["duplicate_row_fraction"] = round(1 - int(got[0]) / rows, 4) if rows else 0.0


def _distribution(p: dict) -> dict:
    d = {}
    if p.get("value_kind") == "numeric":
        vals = sorted(float(v) for v in (p.get("key_sample") or []) if _num(v))
        tv = p.get("top_values") or []
        if not vals and tv:
            vals = sorted(float(v[0]) for v in tv if _num(v[0]))
        if len(vals) >= 5:
            qs = lambda f: vals[min(len(vals) - 1, int(f * (len(vals) - 1)))]  # noqa: E731
            d["quantiles"] = {"p05": qs(0.05), "p25": qs(0.25), "p50": qs(0.5), "p75": qs(0.75), "p95": qs(0.95)}
            mean = sum(vals) / len(vals)
            d["skew_hint"] = "right" if mean > d["quantiles"]["p50"] * 1.2 and d["quantiles"]["p50"] > 0 else "none"
    tv = p.get("top_values") or []
    if tv:
        total = sum(int(v[1]) for v in tv if len(v) > 1) or 1
        d["top_share"] = round(int(tv[0][1]) / total, 3) if len(tv[0]) > 1 else None
    return d


def _num(v) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False
