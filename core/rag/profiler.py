"""Representative sampling and statistical profiling of the connected
database. One bounded, read-only query per table; statistics are computed in
Python. Sensitive columns (credentials, PII) never have raw values extracted,
and raw categorical values are only kept when INDEX_SAMPLE_VALUES is on."""
from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError

from config import Config
from core import db_connector
from core.rag import valuenorm
from core.safety import column_sensitivity_from_name, redact_secrets, value_looks_sensitive

log = logging.getLogger("datapilot.rag")

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
_NUM_STR_RE = re.compile(r"^-?\d+(\.\d+)?$")
_FLAG_VALUES = {"y", "n", "yes", "no", "true", "false", "t", "f", "0", "1", "active", "inactive"}
_BINARY_RE = re.compile(r"BLOB|BYTEA|BINARY|IMAGE|RAW", re.I)

MAX_TOP_VALUES = 12
KEY_SAMPLE_SIZE = 200


def type_family(type_str: str) -> str:
    t = (type_str or "").upper()
    if _BINARY_RE.search(t):
        return "binary"
    if "BOOL" in t or t.startswith("BIT"):
        return "bool"
    if "DATETIME" in t or "TIMESTAMP" in t:
        return "datetime"
    if t.startswith("DATE"):
        return "date"
    if t.startswith("TIME"):
        return "time"
    if "INT" in t or "SERIAL" in t:
        return "int"
    if any(k in t for k in ("DEC", "NUM", "FLOAT", "REAL", "DOUBLE", "MONEY")):
        return "numeric"
    if any(k in t for k in ("CHAR", "TEXT", "CLOB", "STRING", "UUID", "ENUM", "JSON")):
        return "text"
    return "unknown"


def _shape(value: str) -> str:
    out = re.sub(r"[A-Z]", "A", value[:40])
    out = re.sub(r"[a-z]", "a", out)
    out = re.sub(r"\d", "9", out)
    return re.sub(r"(.)\1{2,}", lambda m: m.group(1) + "+", out)


def _clip(value, n: int = 40):
    if isinstance(value, str) and len(value) > n:
        return value[:n] + "…"
    return value


def _jsonable(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return None
    return value


def _is_number(v) -> bool:
    return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)


def _profile_column(name: str, col_type: str, table: str, values: list, collect_values: bool,
                    total_rows: int | None) -> dict:
    family = type_family(col_type)
    non_null = [v for v in values if v is not None]
    n = len(non_null)
    entry: dict = {
        "family": family, "sampled": len(values), "non_null": n,
        "null_fraction": round((len(values) - n) / len(values), 4) if values else 0.0,
    }
    sensitivity = column_sensitivity_from_name(name, table)
    source = "name" if sensitivity else None
    if n:
        flagged = sum(1 for v in non_null[:200] if value_looks_sensitive(v))
        if flagged / min(n, 200) >= 0.3:
            sensitivity, source = sensitivity or "pii", "values"   # the values themselves look personal
    entry["sensitive"] = sensitivity
    if sensitivity:
        entry["sensitive_source"] = source
    if n == 0:
        entry["distinct"] = 0
        return entry

    hashable = [v for v in non_null if not isinstance(v, (bytes, bytearray, list, dict))]
    counter = Counter(hashable)
    distinct = len(counter)
    entry["distinct"] = distinct
    entry["uniqueness"] = round(distinct / n, 4)

    if all(_is_number(v) for v in hashable) and hashable:
        nums = [float(v) for v in hashable]
        entry["value_kind"] = "numeric"
        entry["min"], entry["max"] = min(nums), max(nums)
        entry["avg"] = round(sum(nums) / len(nums), 4)
        entry["all_integers"] = all(float(v).is_integer() for v in nums)
    elif all(isinstance(v, (date, datetime)) for v in hashable) and hashable:
        entry["value_kind"] = "datetime" if any(isinstance(v, datetime) for v in hashable) else "date"
        entry["min"], entry["max"] = min(hashable).isoformat(), max(hashable).isoformat()
    elif all(isinstance(v, str) for v in hashable) and hashable:
        strs = [v for v in hashable]
        lengths = [len(s) for s in strs]
        entry["avg_len"] = round(sum(lengths) / len(lengths), 1)
        entry["max_len"] = max(lengths)
        info = valuenorm.classify_text(strs)
        entry["value_kind"] = info["kind"]
        entry.update(info["stats"])
    elif all(isinstance(v, bool) for v in hashable):
        entry["value_kind"] = "flag"
    else:
        entry["value_kind"] = "mixed"

    if sensitivity:
        entry.pop("min", None)
        entry.pop("max", None)
        entry.pop("avg", None)
        if family in ("int", "text", "unknown", "numeric") and entry.get("avg_len", 0) <= 40 \
                and entry["value_kind"] in ("numeric", "text", "numeric_text", "id_text"):
            entry["key_digest"] = sorted({valuenorm.key_digest(v) for v in counter.keys()
                                          if isinstance(v, (int, str, Decimal)) and not isinstance(v, bool)} - {None})[:KEY_SAMPLE_SIZE]
        return entry

    if entry["value_kind"] in ("text", "numeric_text", "flag") and any(isinstance(v, str) for v in hashable):
        shapes = Counter(_shape(v) for v in hashable if isinstance(v, str))
        entry["patterns"] = [[p, round(c / n, 3)] for p, c in shapes.most_common(3)]

    small_table = n <= 30
    temporal = entry["value_kind"] in ("date", "datetime", "date_text", "datetime_text", "amount_text")
    if collect_values and not temporal and distinct <= 25 and (distinct / n <= 0.5 or small_table):
        entry["top_values"] = [[_jsonable(_clip(v)), c] for v, c in counter.most_common(MAX_TOP_VALUES)]
    elif collect_values and entry["value_kind"] == "text":
        entry["examples"] = [_clip(v, 30) for v, _c in counter.most_common(3)]

    if family in ("int", "text", "unknown", "numeric") and distinct >= 1 and entry.get("avg_len", 0) <= 40 \
            and entry["value_kind"] in ("numeric", "text", "numeric_text", "id_text"):
        keyvals = [_jsonable(v) for v in counter.keys() if isinstance(v, (int, str, Decimal)) and not isinstance(v, bool)]
        entry["key_sample"] = keyvals[:KEY_SAMPLE_SIZE]
    return entry


def _exact_minmax(engine, table: str, info: dict, profile_cols: dict, timeout: int) -> None:
    eligible = [c["name"] for c in info["columns"]
                if profile_cols.get(c["name"], {}).get("value_kind") in
                ("numeric", "date", "datetime")
                and not profile_cols[c["name"]].get("sensitive")][:40]
    if not eligible:
        return
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    selects = ", ".join(f"MIN({q(c)}), MAX({q(c)})" for c in eligible)
    try:
        with db_connector.read_only_connection(engine, timeout) as conn:
            row = conn.execute(db_connector.as_text(f"SELECT {selects} FROM {q(table)}")).fetchone()
    except SQLAlchemyError as exc:
        log.info("Exact min/max skipped for %s: %s", table, redact_secrets(str(exc), max_len=120))
        return
    for i, col in enumerate(eligible):
        lo, hi = _jsonable(row[2 * i]), _jsonable(row[2 * i + 1])
        if lo is not None and hi is not None:
            if isinstance(lo, str) or isinstance(hi, str):
                profile_cols[col]["min"], profile_cols[col]["max"] = str(lo), str(hi)
            else:
                profile_cols[col]["min"], profile_cols[col]["max"] = float(lo), float(hi)
            profile_cols[col]["exact_range"] = True


def _resample_sparse(engine, table: str, info: dict, result: dict, sample_rows: int, collect_values: bool,
                     max_columns: int, timeout_seconds: int) -> int:
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    total = info.get("row_count")
    sparse = [c for c in info["columns"] if c["name"] in result["columns"]
              and result["columns"][c["name"]].get("non_null", 0) / max(1, result["columns"][c["name"]].get("sampled", 1)) < 0.05]
    done = 0
    for col in sparse[:max_columns]:
        try:
            with db_connector.read_only_connection(engine, timeout_seconds) as conn:
                rows = conn.execute(db_connector.as_text(
                    db_connector.limit_select(engine, f"SELECT {q(col['name'])} FROM {q(table)} WHERE {q(col['name'])} IS NOT NULL", sample_rows))).fetchall()
        except SQLAlchemyError:
            continue
        if not rows:
            continue
        old = result["columns"][col["name"]]
        fresh = _profile_column(col["name"], col["type"], table, [r[0] for r in rows], collect_values, total)
        fresh["null_fraction"] = old.get("null_fraction", 1.0)
        fresh["sparse_resampled"] = True
        result["columns"][col["name"]] = fresh
        done += 1
    return done


SKETCH_MAX_DISTINCT = 25      # a domain larger than this is not categorical: no sketch (the sample stays)


def _sketch_candidates(info: dict, columns: dict, max_columns: int) -> list:
    """Columns whose sample looks categorical (few distinct values, short text / small integers), not sensitive."""
    out = []
    for c in info["columns"]:
        p = columns.get(c["name"]) or {}
        if p.get("sensitive") or not p.get("non_null") or p.get("family") not in ("text", "int", "unknown"):
            continue
        if p.get("value_kind") not in ("text", "numeric_text", "flag", "numeric") or p.get("avg_len", 0) > 40:
            continue
        if p.get("distinct", 0) > SKETCH_MAX_DISTINCT or p.get("uniqueness", 1) > 0.5:
            continue
        if p.get("value_kind") == "numeric" and not p.get("all_integers"):
            continue
        out.append(c)
    return out[:max_columns]


def _sketch(engine, table: str, info: dict, result: dict, collect_values: bool, max_columns: int, timeout: int) -> int:
    """Exact value domain and frequencies of categorical columns: one bounded GROUP BY per column (LIMIT 26), read-only.
    A column with more than SKETCH_MAX_DISTINCT values keeps its sample profile (marked domain_exact False)."""
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    done = 0
    for col in _sketch_candidates(info, result["columns"], max_columns):
        name = col["name"]
        sql = (f"SELECT {q(name)}, COUNT(*) FROM {q(table)} WHERE {q(name)} IS NOT NULL GROUP BY {q(name)} "
               f"ORDER BY COUNT(*) DESC")
        try:
            with db_connector.read_only_connection(engine, timeout) as conn:
                rows = conn.execute(db_connector.as_text(db_connector.limit_select(engine, sql, SKETCH_MAX_DISTINCT + 1))).fetchall()
        except SQLAlchemyError as exc:
            log.info("Value sketch skipped for %s.%s: %s", table, name, type(exc).__name__)
            continue
        p = result["columns"][name]
        done += 1
        if len(rows) > SKETCH_MAX_DISTINCT:
            p["domain_exact"] = False
            continue
        if any(value_looks_sensitive(r[0]) for r in rows):
            p["domain_exact"] = False          # never index values that look like personal data
            continue
        p["domain_exact"], p["distinct_exact"] = True, len(rows)
        if collect_values:
            p["top_values"] = [[_jsonable(_clip(v)), int(n)] for v, n in rows[:MAX_TOP_VALUES]]   # exact frequencies
    return done


def profile_table(engine, table: str, info: dict, *, sample_rows: int = 500, collect_values: bool = True,
                  minmax_max_rows: int = 2_000_000, timeout_seconds: int = 10, sparse_max_columns: int = 25,
                  sketches: bool = False, sketch_max_rows: int = 1_000_000, sketch_max_columns: int = 25) -> dict:
    if db_connector.is_document_engine(engine):
        from core.engines import mongodb  # MongoDB (5.7): field paths of sampled documents
        return mongodb.profile_collection(engine, table, info, sample_rows=sample_rows, collect_values=collect_values)
    cols = [c for c in info["columns"] if type_family(c["type"]) != "binary"]
    result = {"sampled_rows": 0, "error": None, "sampled_all": False, "columns": {}}
    if not cols:
        return result
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    select = ", ".join(q(c["name"]) for c in cols)
    total0 = info.get("row_count")
    spread = (Config.PROFILE_SPREAD_SAMPLE and engine.dialect.name == "sqlite" and total0 and total0 > sample_rows)
    try:
        with db_connector.read_only_connection(engine, timeout_seconds) as conn:
            rows = None
            if spread:
                # a spread sample (every k-th row by rowid), not the first rows: insertion order is not representative
                # (time-ordered data shows only its oldest values first). WITHOUT ROWID tables fall back below.
                try:
                    step = max(1, int(total0) // int(sample_rows))
                    rows = conn.execute(db_connector.as_text(
                        db_connector.limit_select(engine, f"SELECT {select} FROM {q(table)} WHERE rowid % {step} = 0", sample_rows))).fetchall()
                except SQLAlchemyError:
                    conn.rollback()
                    rows = None
            if rows is None:
                rows = conn.execute(db_connector.as_text(
                    db_connector.limit_select(engine, f"SELECT {select} FROM {q(table)}", sample_rows))).fetchall()
    except SQLAlchemyError as exc:
        result["error"] = redact_secrets(str(getattr(exc, "orig", None) or exc), max_len=200)
        log.warning("Profiling failed for %s: %s", table, result["error"])
        return result

    total = info.get("row_count")
    result["sampled_rows"] = len(rows)
    result["sampled_all"] = bool(len(rows) < sample_rows or (total is not None and total <= len(rows)))
    for idx, col in enumerate(cols):
        values = [r[idx] for r in rows]
        result["columns"][col["name"]] = _profile_column(
            col["name"], col["type"], table, values, collect_values, total)
    if rows and not result["sampled_all"] and sparse_max_columns:
        result["sparse_resampled"] = _resample_sparse(engine, table, info, result, sample_rows, collect_values,
                                                      sparse_max_columns, timeout_seconds)
    if sketches and rows and not result["sampled_all"] and total is not None and total <= sketch_max_rows:
        result["sketched_columns"] = _sketch(engine, table, info, result, collect_values, sketch_max_columns, timeout_seconds)
    if rows and (total is None or total <= minmax_max_rows) and not result["sampled_all"]:
        _exact_minmax(engine, table, info, result["columns"], timeout_seconds)
    elif rows:
        for p in result["columns"].values():
            if "min" in p:
                p["exact_range"] = True
    return result
