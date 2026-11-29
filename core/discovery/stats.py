"""Column statistics and row samples shared by the relationship and temporal engines (SQLite, read-only, bounded).

Per table: one aggregate statement for non-null count, min, max and the storage classes of every column's values (integer / real /
text / ISO date text) and the mean length of text values; then the distinct counts, all columns together and, when that statement
fails (a statement time limit on a large table), one statement per column. Tables larger than STATS_MAX_ROWS are measured on their
first STATS_MAX_ROWS rows and marked `sampled` (uniqueness found on a sample is never treated as a key).

Nothing is dropped silently: a long free-text column (mean length > LONG_TEXT) is not a key or reference candidate, so its distinct
count is not computed (`distinct` -1, `long_text`); a column whose distinct count cannot be computed gets `distinct` -1 too; both are
listed in the table's `not_evaluated` with the reason, and a table that cannot be read at all is listed in the `report` given to
all_stats."""
from __future__ import annotations

import logging

from core import db_connector

log = logging.getLogger(__name__)

STATS_MAX_ROWS = 500_000
LONG_TEXT = 64                     # mean characters: free text (comments, bodies), never an identifier
DATE_GLOB = "[12][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]*"
DATE_TYPES = ("DATE", "TIME")       # declared types DATE, DATETIME, TIMESTAMP, TIME


def limit(engine, sql: str, n: int) -> str:
    """Row-limited SELECT in the engine's dialect (LIMIT n; TOP (n) on SQL Server)."""
    return db_connector.limit_select(engine, sql, n)


limit_sql = limit


def q(engine, name: str) -> str:
    return db_connector.quote_ident(engine, name)


def run(engine, sql: str, timeout: int = 30) -> list:
    with db_connector.read_only_connection(engine, timeout) as conn:
        return conn.execute(db_connector.as_text(sql)).fetchall()


def supported(engine) -> bool:
    return engine is not None and engine.dialect.name == "sqlite"


def table_stats(engine, table: str, info: dict) -> dict | None:
    cols = [c["name"] for c in info.get("columns", [])]
    if not cols:
        return None
    src = "(" + limit(engine, f"SELECT * FROM {q(engine, table)}", STATS_MAX_ROWS + 1) + ") s"
    parts = ["COUNT(*)"]
    for c in cols:
        x = q(engine, c)
        parts += [f"COUNT({x})", f"MIN({x})", f"MAX({x})",
                  f"SUM(CASE WHEN typeof({x})='integer' THEN 1 ELSE 0 END)", f"SUM(CASE WHEN typeof({x})='real' THEN 1 ELSE 0 END)",
                  f"SUM(CASE WHEN typeof({x})='text' AND {x} GLOB '{DATE_GLOB}' THEN 1 ELSE 0 END)",
                  f"SUM(CASE WHEN typeof({x})='text' AND length({x}) > 10 AND substr({x}, 12, 8) <> '00:00:00' THEN 1 ELSE 0 END)",
                  f"AVG(CASE WHEN typeof({x})='text' THEN length({x}) END)",
                  f"SUM(CASE WHEN typeof({x})='text' AND {x} <> '' AND {x} NOT GLOB '*[^0-9]*' AND ({x} = '0' OR {x} NOT GLOB '0*') "
                  f"AND length({x}) <= 18 THEN 1 ELSE 0 END)",
                  f"MIN(CASE WHEN typeof({x})='text' AND {x} <> '' AND {x} NOT GLOB '*[^0-9]*' THEN CAST({x} AS INTEGER) END)",
                  f"MAX(CASE WHEN typeof({x})='text' AND {x} <> '' AND {x} NOT GLOB '*[^0-9]*' THEN CAST({x} AS INTEGER) END)"]
    try:
        row = run(engine, f"SELECT {', '.join(parts)} FROM {src}")[0]
    except Exception as exc:  # noqa: BLE001 - an unreadable table is reported, never guessed
        log.warning("discovery stats failed for %s: %s", table, type(exc).__name__)
        return None
    n = int(row[0] or 0)
    out = {"rows": min(n, STATS_MAX_ROWS), "sampled": n > STATS_MAX_ROWS, "columns": {}, "not_evaluated": []}
    declared = {c["name"]: str(c.get("type") or "").upper() for c in info.get("columns", [])}
    long_text = set()
    for i, c in enumerate(cols):
        nn, mn, mx, ints, reals, dates, timed, avg_len, digits, dmin, dmax = row[1 + 11 * i: 12 + 11 * i]
        digits = int(digits or 0)
        nn, ints, reals, dates, timed = (int(v or 0) for v in (nn, ints, reals, dates, timed))
        if nn and dates >= 0.98 * nn:
            kind = "date"
        elif nn and ints == nn:
            kind = "integer"
        elif nn and reals + ints == nn:
            kind = "real"
        elif nn and ints + reals == 0:
            kind = "text"
        else:
            kind = "mixed" if nn else "empty"
        if kind == "text" and any(t in declared.get(c, "") for t in DATE_TYPES) and dates >= 0.9 * nn:
            kind = "date"
        if kind == "text" and avg_len is not None and float(avg_len) > LONG_TEXT:
            long_text.add(c)
        stored_as_text = False
        if nn and kind in ("text", "mixed") and digits + ints == nn and digits:
            # canonical digit strings (no sign, no leading zero): the same values as integers stored as text - compared as integers
            kind, stored_as_text = "integer", True
            mn = min(v for v in (dmin, mn if isinstance(mn, int) else None) if v is not None)
            mx = max(v for v in (dmax, mx if isinstance(mx, int) else None) if v is not None)
        out["columns"][c] = {"nonnull": nn, "distinct": -1, "min": mn, "max": mx, "kind": kind, "timed": timed, "unique": False,
                             "long_text": c in long_text, "stored_as_text": stored_as_text}
    todo = [c for c in cols if c not in long_text]
    for c in long_text:
        out["not_evaluated"].append((c, f"free text (mean length > {LONG_TEXT}): not an identifier, distinct values not counted"))
    distinct = {}
    if todo:
        try:
            r = run(engine, f"SELECT {', '.join(f'COUNT(DISTINCT {q(engine, c)})' for c in todo)} FROM {src}")[0]
            distinct = dict(zip(todo, r))
        except Exception:  # noqa: BLE001 - one statement per column instead, each with its own time limit
            for c in todo:
                try:
                    distinct[c] = run(engine, f"SELECT COUNT(DISTINCT {q(engine, c)}) FROM {src}")[0][0]
                except Exception as exc:  # noqa: BLE001
                    out["not_evaluated"].append((c, f"distinct values could not be counted ({type(exc).__name__})"))
    for c, nd in distinct.items():
        x = out["columns"][c]
        x["distinct"] = int(nd or 0)
        x["unique"] = bool(n) and x["nonnull"] == n and x["distinct"] == n and not out["sampled"]
    return out


def all_stats(engine, schema, report: dict | None = None) -> dict:
    out = {}
    for t, info in schema.tables.items():
        if info.get("kind", "table") != "table":
            continue
        s = table_stats(engine, t, info)
        if s:
            out[t] = s
            if report is not None:
                for c, why in s.get("not_evaluated", []):
                    report.setdefault("columns_not_evaluated", []).append({"table": t, "column": c, "reason": why})
        elif report is not None and info.get("columns"):
            report.setdefault("tables_not_evaluated", []).append({"table": t, "reason": "the table could not be profiled"})
    return out


def distinct_values(engine, table: str, column: str, kind: str, limit: int = 200_000) -> set | None:
    try:
        rows = run(engine, limit_sql(engine, f"SELECT DISTINCT {q(engine, column)} FROM {q(engine, table)} WHERE {q(engine, column)} "
                                             "IS NOT NULL", limit + 1))
    except Exception:  # noqa: BLE001
        return None
    if len(rows) > limit:
        return None
    return {norm(r[0], kind) for r in rows}


def distinct_pairs(engine, table: str, a: str, b: str, kinds: tuple, limit: int = 300_000) -> set | None:
    try:
        rows = run(engine, limit_sql(engine, f"SELECT DISTINCT {q(engine, a)}, {q(engine, b)} FROM {q(engine, table)} "
                                             f"WHERE {q(engine, a)} IS NOT NULL AND {q(engine, b)} IS NOT NULL", limit + 1))
    except Exception:  # noqa: BLE001
        return None
    if len(rows) > limit:
        return None
    return {(norm(x, kinds[0]), norm(y, kinds[1])) for x, y in rows}


def distinct_tuples(engine, table: str, cols: list, kinds: list, limit: int = 300_000) -> set | None:
    try:
        sel = ", ".join(q(engine, c) for c in cols)
        nn = " AND ".join(f"{q(engine, c)} IS NOT NULL" for c in cols)
        rows = run(engine, limit_sql(engine, f"SELECT DISTINCT {sel} FROM {q(engine, table)} WHERE {nn}", limit + 1))
    except Exception:  # noqa: BLE001
        return None
    if len(rows) > limit:
        return None
    return {tuple(norm(v, k) for v, k in zip(r, kinds)) for r in rows}


def norm(v, kind: str):
    if kind == "integer":
        try:
            return int(v)
        except (TypeError, ValueError):
            return v
    return str(v).strip() if v is not None else None
