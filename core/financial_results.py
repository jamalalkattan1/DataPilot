"""Decimal handling of monetary values in executed query results (the real answer path, not a side library).

After a validated query runs, every result column whose values come from a monetary source column (directly or through
SUM / AVG / MIN / MAX) is converted to exact `Decimal`:
  * values the database already returns as Decimal (PostgreSQL NUMERIC, MySQL DECIMAL) keep their native precision;
  * binary floats (SQLite REAL, DOUBLE columns) are converted through their shortest round-trip text and, when the row carries a
    currency code, quantised to that currency's minor units (banker's rounding); the result is flagged so the answer can say so;
  * no conversion ever goes through float arithmetic, and no currency is assumed when none is present.
The result carries a `financial` block describing what was done; JSON serialisation renders Decimals as strings."""
from __future__ import annotations

from decimal import Decimal

import sqlglot
from sqlglot import exp

from core import financial_checks, financial_ops

_AGG = (exp.Sum, exp.Avg, exp.Min, exp.Max)


def _projections(sql: str, dialect: str | None) -> list[dict]:
    from core.sql_validator import _SQLGLOT_DIALECTS
    try:
        tree = sqlglot.parse_one(sql, read=_SQLGLOT_DIALECTS.get(dialect or "", None))
    except Exception:  # noqa: BLE001
        return []
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:
        return []
    out = []
    for e in select.expressions:
        name = e.alias_or_name
        cols = [c.name for c in e.find_all(exp.Column)]
        agg = next((type(a).__name__.lower() for a in e.find_all(*_AGG)), None)
        counted = e.find(exp.Count) is not None
        out.append({"name": name, "sources": cols, "aggregate": agg, "count": counted})
    return out


def _money_source(cols: list[str]) -> bool:
    return bool(cols) and all(financial_checks.is_money_column(c) for c in cols)


def _tables(sql: str, dialect: str | None) -> set:
    from core.sql_validator import _SQLGLOT_DIALECTS
    try:
        return {t.name.lower() for t in sqlglot.parse_one(sql, read=_SQLGLOT_DIALECTS.get(dialect or "", None)).find_all(exp.Table)}
    except Exception:  # noqa: BLE001
        return set()


def annotate(result: dict, sql: str, dialect: str | None = None, schema=None) -> dict:
    if not result or not result.get("rows"):
        return result
    projs = {p["name"]: p for p in _projections(sql, dialect)}
    columns = result["columns"]
    money_cols = [c for c in columns if (p := projs.get(c)) and not p["count"] and _money_source(p["sources"])]
    if not money_cols:
        return result
    ccy_col = next((c for c in columns if (p := projs.get(c)) and any(financial_checks.is_currency_column(s) for s in p["sources"])), None)
    if ccy_col is None:
        ccy_col = next((c for c in columns if all(isinstance(r.get(c), str) and len(r[c]) == 3 and r[c].isalpha() for r in result["rows"])), None)
    native, converted, quantised = 0, 0, 0
    for row in result["rows"]:
        ccy = str(row.get(ccy_col)).upper() if ccy_col and row.get(ccy_col) else None
        for c in money_cols:
            v = row.get(c)
            if v is None or isinstance(v, bool):
                continue
            if isinstance(v, Decimal):
                native += 1
                continue
            if isinstance(v, (int, float)):
                d = Decimal(repr(v)) if isinstance(v, float) else Decimal(v)
                converted += isinstance(v, float)
                if ccy:
                    d = financial_ops.quantize(d, ccy)
                    quantised += 1
                row[c] = d
            elif isinstance(v, str):
                try:
                    row[c] = Decimal(v.strip())
                    converted += 1
                except Exception:  # noqa: BLE001
                    pass
    currencies = sorted({str(r.get(ccy_col)).upper() for r in result["rows"] if ccy_col and r.get(ccy_col)})
    info = {"money_columns": money_cols, "currency_column": ccy_col, "currencies": currencies,
            "native_decimal_values": native, "converted_from_binary_float": converted, "quantised_to_currency_precision": quantised,
            "aggregates": {c: projs[c]["aggregate"] for c in money_cols if projs[c]["aggregate"]}}
    notes, info["warnings"] = [], []
    source_has_ccy = False
    if schema is not None:
        used = _tables(sql, dialect)
        source_has_ccy = any(financial_checks.is_currency_column(c["name"]) for t, i in schema.tables.items() if t.lower() in used for c in i["columns"])
    if converted:
        notes.append("Some amounts are stored as binary floating point in the source database; they were converted to exact decimals"
                     + (" at each currency's precision." if quantised else "; no currency was present, so no rounding precision was assumed."))
    if not ccy_col:
        notes.append("The result contains amounts but no currency column; the currency is not stated by the data.")
        if source_has_ccy:
            info["warnings"].append("The queried tables record a currency but the result does not show it; add the currency to read these amounts correctly.")
    elif len(currencies) > 1 and any(projs[c]["aggregate"] for c in money_cols) and not any(
            p["sources"] and financial_checks.is_currency_column(p["sources"][0]) for p in projs.values() if p["name"] == ccy_col):
        notes.append("Several currencies appear in the result; amounts are not combined across currencies.")
    info["notes"] = notes
    if converted and quantised:
        info["warnings"].append(notes[0])
    result["financial"] = info
    return result
