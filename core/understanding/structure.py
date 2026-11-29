"""Stage 1 - Structural discovery.

What the database itself states about its shape, kept apart from what the data later shows:
  - declarations (declared type, NOT NULL, PRIMARY KEY, UNIQUE, FOREIGN KEY, CHECK, indexes, generated columns, views): recorded
    as DECLARED facts. They are evidence, not truth (a declared PRIMARY KEY may be violated in SQLite, a declared type may not
    match what is stored), and stage 8 verifies them against the data;
  - observed structure: exact row count per table, empty tables, the storage classes actually stored in each column (SQLite is
    dynamically typed: a TEXT column may hold integers), mixed storage, declared-vs-stored type mismatches, WITHOUT ROWID tables;
  - structural signatures: tables with identical column-type shapes (copies, archives, partitions) and view dependencies.
Names are carried only as identifiers of the objects; nothing here interprets them."""
from __future__ import annotations

import re

from core.understanding.common import Reader, claim

_AFFINITY = [("INT", "integer"), ("CHAR", "text"), ("CLOB", "text"), ("TEXT", "text"), ("BLOB", "blob"), ("REAL", "real"),
             ("FLOA", "real"), ("DOUB", "real")]


def declared_affinity(decl: str) -> str:
    """SQLite type affinity of a declared type (sqlite.org/datatype3.html, section 3.1)."""
    d = (decl or "").upper()
    if not d:
        return "blob"
    for token, aff in _AFFINITY:
        if token in d:
            return aff
    return "numeric"


def discover(engine, schema, reader: Reader | None = None, sample_rows: int = 2000) -> dict:
    reader = reader or Reader(engine)
    counts = {}
    try:
        from core import db_connector
        counts = {t: n for t, (n, _x) in db_connector.fetch_row_counts(engine, schema).items()}
    except Exception:  # noqa: BLE001
        counts = {}
    out = {"tables": {}, "twins": [], "views": {}}
    shapes = {}
    for t, info in schema.tables.items():
        rows = counts.get(t, info.get("row_count"))
        if rows is not None:
            info["row_count"] = rows   # the same exact count every later stage and the relationship engine read
        cols = {}
        storage = _storage_classes(reader, t, info, rows, sample_rows) if info.get("kind") == "table" and rows else {}
        indexed = {c for i in info.get("indexes", []) for c in i.get("columns") or []}
        unique_cols = {u["columns"][0] for u in info.get("unique_constraints", []) if len(u.get("columns") or []) == 1}
        unique_cols |= {i["columns"][0] for i in info.get("indexes", []) if i.get("unique") and len(i.get("columns") or []) == 1}
        fks = {fk["column"]: fk for fk in info.get("foreign_keys", [])}
        for c in info["columns"]:
            n = c["name"]
            st = storage.get(n, {})
            aff = declared_affinity(str(c.get("type") or ""))
            dominant = max(st, key=st.get) if st else None
            mismatch = bool(dominant and dominant != "null" and not _compatible(aff, dominant))
            cols[n] = {"declared_type": str(c.get("type") or ""), "declared_affinity": aff,
                       "declared_not_null": not c.get("nullable", True), "declared_pk": bool(c.get("primary_key")),
                       "declared_unique": n in unique_cols, "declared_fk": (f"{fks[n]['ref_table']}.{fks[n]['ref_column']}" if n in fks else None),
                       "indexed": n in indexed, "generated": bool(c.get("computed") or c.get("generated")),
                       "storage_classes": st, "stored_type": dominant, "mixed_storage": len([k for k in st if k != "null"]) > 1,
                       "type_mismatch": mismatch}
        decl = []
        if info.get("primary_key"):
            decl.append(f"declared primary key ({', '.join(info['primary_key'])})")
        if info.get("foreign_keys"):
            decl.append(f"{len(info['foreign_keys'])} declared foreign key(s)")
        out["tables"][t] = {"kind": info.get("kind", "table"), "rows": rows, "empty": rows == 0, "n_columns": len(cols),
                            "declared_pk": list(info.get("primary_key") or []), "declared_fks": list(info.get("foreign_keys") or []),
                            "without_rowid": "WITHOUT ROWID" in str(info.get("definition") or "").upper(),
                            "columns": cols, "declarations": decl,
                            "shape": claim(f"{len(cols)} columns, {rows} rows", 1.0, ["counted"], observed=True, stage=1)}
        sig = tuple(v["declared_affinity"] for v in cols.values())   # declared shape in column order (copies share their DDL)
        shapes.setdefault((sig, len(cols)), []).append(t)
        if info.get("kind") == "view" and info.get("definition"):
            refs = sorted({o for o in schema.tables if o != t and re.search(rf"\b{re.escape(o)}\b", info["definition"], re.I)})
            out["views"][t] = refs
    # identical declared shapes are only a WEAK structural hint (small lookups share (integer, text) by coincidence); a copy is
    # established by value overlap in stage 8
    out["twins"] = [sorted(ts) for ts in shapes.values() if len(ts) > 1 and len(ts) <= 6]
    out["twin_tier"] = "weak"
    out["reader"] = {"queries": reader.queries, "failures": reader.failures}
    return out


def _compatible(affinity: str, stored: str) -> bool:
    return {"integer": {"integer"}, "real": {"real", "integer"}, "numeric": {"integer", "real", "text"}, "text": {"text"},
            "blob": {"blob", "integer", "real", "text"}}.get(affinity, {stored}).__contains__(stored)


def _storage_classes(reader: Reader, table: str, info: dict, rows, n: int) -> dict:
    """{column: {storage class: count}} over a spread sample (SQLite typeof(); other engines: not available -> {})."""
    if reader.engine.dialect.name != "sqlite":
        return {}
    q = reader.q
    cols = [c["name"] for c in info["columns"]][:200]
    if not cols:
        return {}
    src = reader.sample_clause(table, n, rows)
    out = {}
    for i in range(0, len(cols), 25):
        part = cols[i:i + 25]
        sel = ", ".join(f"typeof({q(c)})" for c in part)
        got = reader.all(f"SELECT {sel} FROM {src} s")
        if got is None:   # WITHOUT ROWID tables have no rowid: a plain bounded sample instead
            got = reader.all(f"SELECT {sel} FROM (" + reader.limit(f"SELECT * FROM {q(table)}", n) + ") s")
        if got is None:
            continue
        for j, c in enumerate(part):
            d = {}
            for r in got:
                d[r[j]] = d.get(r[j], 0) + 1
            out[c] = d
    return out
