"""Documentation import: an organisation's own data dictionary (column descriptions) becomes per-object definitions that retrieval
indexes and shows to SQL generation (core/rag/vector_store.put_definition -> "user_definition" documents).

Accepted formats:
  * generic CSV with a header containing table, column and description (optional: values);
  * the per-table description CSV used by BIRD and similar dictionaries: original_column_name, column_name, column_description,
    data_format, value_description (one file per table; the table name is given by the caller).
Only objects that exist in the live schema are imported (anything else is reported, never stored). Text is length-limited.
Documentation is the organisation's statement about its own data, so it is stored as an authoritative definition; it can be
corrected like any other definition."""
from __future__ import annotations

import csv
import io

MAX_TEXT = 400


def _clean(s) -> str:
    return " ".join(str(s or "").replace("﻿", "").split())[:MAX_TEXT]


def parse_rows(text: str, table: str | None = None) -> list[dict]:
    """[{table, column, description}] from CSV text (generic or per-table dictionary format)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    fields = {(f or "").strip().lower().lstrip("﻿"): f for f in (reader.fieldnames or [])}
    rows = []
    for r in reader:
        get = lambda k: r.get(fields.get(k, ""), "")  # noqa: E731
        if "original_column_name" in fields and table:
            col = _clean(get("original_column_name"))
            parts = [_clean(get("column_name")), _clean(get("column_description"))]
            desc = "; ".join(dict.fromkeys(p for p in parts if p and p.lower() != col.lower()))
            values = _clean(get("value_description"))
            if values:
                desc = (desc + "; values: " + values) if desc else "values: " + values
            rows.append({"table": table, "column": col, "description": desc})
        elif "table" in fields and "column" in fields:
            rows.append({"table": _clean(get("table")), "column": _clean(get("column")),
                         "description": _clean(get("description") or get("definition") or get("meaning"))})
    return [r for r in rows if r["table"] and r["description"]]


def import_rows(store, user_id: int, connection_key: str, schema, rows: list[dict]) -> dict:
    """Stores the rows that match the live schema (case-insensitive) as definitions; returns counts and the rejected objects."""
    tables = {t.lower(): t for t in schema.tables}
    imported, rejected = 0, []
    for r in rows:
        t = tables.get(r["table"].lower())
        if t is None:
            rejected.append(f"{r['table']}.{r.get('column') or ''}")
            continue
        if r.get("column"):
            cols = {c["name"].lower(): c["name"] for c in schema.tables[t].get("columns", [])}
            c = cols.get(r["column"].lower())
            if c is None:
                rejected.append(f"{t}.{r['column']}")
                continue
            key = f"column:{t}.{c}"
        else:
            key = f"table:{t}"
        store.put_definition(user_id, connection_key, key, "Documentation: " + r["description"])
        imported += 1
    return {"imported": imported, "rejected": rejected[:50], "rejected_count": len(rejected)}


def import_description_dir(store, user_id: int, connection_key: str, schema, directory: str) -> dict:
    """Imports every <table>.csv of a per-table description directory (e.g. BIRD database_description/)."""
    import os
    total = {"imported": 0, "rejected": [], "rejected_count": 0}
    for name in sorted(os.listdir(directory)):
        if not name.lower().endswith(".csv"):
            continue
        raw = open(os.path.join(directory, name), "rb").read()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        res = import_rows(store, user_id, connection_key, schema, parse_rows(text, table=name[:-4]))
        total["imported"] += res["imported"]
        total["rejected"] += res["rejected"]
        total["rejected_count"] += res["rejected_count"]
    total["rejected"] = total["rejected"][:50]
    return total
