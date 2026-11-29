"""Questions about the database itself (how many tables, which tables, the columns of a table, what the database is for) are answered
from DataPilot's catalog, not from generated SQL.

Why: a language model answers them with engine catalogs (sqlite_master, information_schema, pragma_table_info), which (a) the validator
rightly refuses, because they bypass the role's visible catalog (hidden tables and columns would leak), and (b) give wrong answers even
when they run: sqlite_master counts SQLite's own internal tables (sqlite_sequence) and returns DDL text, not columns or meanings.

The catalog used here is the one the user may see (ProtectionContext.visible_schema()), so hidden tables and columns are never named.
Table and column meanings come from the semantic index (the same readings the data dictionary shows), row counts from the database."""
from __future__ import annotations

import json
import logging
import re

from core.rag import lexicon

log = logging.getLogger(__name__)

# A question about the database's structure, never about its data: "how many customers" is data, "how many tables" is structure.
_STRUCT = r"(tables?|collections?|columns?|fields?|schema|structure)"
_DB = r"(database|db|data ?base|dataset|data ?set|schema)"
_COUNT_TABLES = re.compile(rf"(?i)\bhow many\s+(tables|collections)\b|\bnumber of\s+(tables|collections)\b|\bcount\s+(the\s+)?(tables|collections)\b")
_LIST_TABLES = re.compile(rf"(?i)\b(list|show|name|give|tell|what|which)\b[^.?]*\b(all\s+)?(the\s+)?(table|collection)s?(\s+names?)?\b"
                          rf"[^.?]*\b(in|of|does|do|are)\b[^.?]*\b{_DB}\b|\b(table|collection)\s+names\b|\blist\s+(all\s+)?(the\s+)?(tables|collections)\b"
                          r"|\b(which|what)\s+(tables|collections)\s+(hold|contain|store|have|exist|are there)\b")
_COLUMNS = re.compile(r"(?i)\b(columns?|fields?|attributes?)\b(\s+names?)?\s+(of|in|for|does)\b|\bcolumn names\b|\bwhat\s+(columns|fields)\b|"
                      r"\b(columns|fields)\s+(are|exist)\b|\bstructure of the\s+\w+\s+table\b|\bdescribe the\s+\w+\s+table\b")
_OVERVIEW = re.compile(rf"(?i)\bpurpose of\b[^.?]*\b{_DB}\b|\bwhat\s+(is|does)\s+(this|the)\s+{_DB}\s+(for|about|store|contain|hold|represent)|"
                       rf"\b(analy[sz]e|describe|explain|summari[sz]e|overview of|understand)\b[^.?]*\b(the\s+)?(entire\s+|whole\s+)?(this\s+|connected\s+)?{_DB}\b|"
                       rf"\bwhat (kind|type) of (information|data)\b[^.?]*\b(store|contain|hold)|\bwhat\s+does\s+(this|the)\s+data\b|"
                       rf"\b{_DB}\s+(represent|appear)s?\b|\brelationships? between (the )?tables\b")
_DATA_WORDS = re.compile(r"(?i)\b(revenue|sales|total|sum|average|avg|top|most|highest|lowest|per|each\s+(customer|country|month|year))\b")


def classify(question: str) -> str | None:
    """'count_tables' | 'list_tables' | 'columns' | 'overview' | None (a data question). Conservative: anything that also asks for
    figures from the data ('top customers by revenue and the tables ...') is left to the SQL pipeline."""
    q = " ".join((question or "").split())
    if not q or len(q) > 600:
        return None
    if _COUNT_TABLES.search(q):
        return "count_tables"
    if _COLUMNS.search(q) and not _DATA_WORDS.search(q):
        return "columns"
    if _LIST_TABLES.search(q) and not _DATA_WORDS.search(q):
        return "list_tables"
    if _OVERVIEW.search(q) and not _DATA_WORDS.search(q):
        return "overview"
    return None


def _word_set(text: str) -> set:
    return {lexicon.singularize(w) for w in lexicon.split_words(text) if len(w) > 1}


def resolve_table(question: str, schema) -> list:
    """Tables the question names ('the customers table' -> Customer), best first: an exact name, then all of a name's words."""
    q = (question or "").lower()
    qw = _word_set(question)
    exact = [t for t in schema.tables if re.search(r"\b" + re.escape(t.lower()) + r"s?\b", q)]
    if exact:
        return sorted(exact, key=lambda t: -len(t))
    scored = []
    for t in schema.tables:
        tw = {lexicon.singularize(w) for w in lexicon.identifier_tokens(t)} | set(lexicon.expand_identifier(t))
        if tw and tw <= qw:
            scored.append((len(tw), t))
    return [t for _n, t in sorted(scored, reverse=True)]


def _meanings(store, user_id, connection_key) -> tuple[dict, dict]:
    tables, cols = {}, {}
    if store is None or not connection_key:
        return tables, cols
    try:
        idx = store.get_index(user_id, connection_key)
        if not idx:
            return tables, cols
        for d in store.get_docs(user_id, idx["id"], doc_type="table"):
            tables[d["table_name"]] = d.get("payload") or {}
        for d in store.get_docs(user_id, idx["id"], doc_type="column"):
            cols.setdefault(d["table_name"], {})[d["column_name"]] = d.get("payload") or {}
    except Exception as exc:  # noqa: BLE001 - meanings are optional; the structure is still answered
        log.info("Catalog meanings unavailable: %s", type(exc).__name__)
    return tables, cols


def _row_counts(engine, schema, tables: list, protection=None) -> dict:
    """Rows per table that the user may see. D2: for a table with a row-level policy the count is taken through the same row-filter
    rewrite as any query (ProtectionContext.enforce), never from the table total or the cached catalog count; when it cannot be
    counted that way the count is left empty (fail closed)."""
    from core import db_connector, query_executor
    filtered = {t for t in tables if protection is not None and protection.resolver.row_filters(t)}
    out = {}
    if engine is None or len(tables) > 200 or getattr(schema, "dialect", "") == "mongodb":
        return {t: (None if t in filtered else (schema.tables.get(t) or {}).get("row_count")) for t in tables}
    for t in tables:
        info = schema.tables.get(t) or {}
        if t not in filtered and info.get("row_count_exact") and info.get("row_count") is not None:
            out[t] = info["row_count"]
            continue
        try:
            ref = db_connector.quote_ident(engine, t)   # handles namespaced keys (schema.table)
            sql = f"SELECT COUNT(*) AS n FROM {ref}"
            if t in filtered:
                sql = protection.enforce(sql, getattr(schema, "dialect", None), engine=engine).sql
            r = query_executor.execute_query(engine, sql, 5, 1)
            out[t] = int(r["rows"][0]["n"])
        except Exception:  # noqa: BLE001 - a count that cannot be read (or not under the row filter) is left empty
            out[t] = None
    return out


def _noun(schema) -> str:
    return "collection" if getattr(schema, "dialect", "") == "mongodb" else "table"


def _fallback_meaning(t: str, info: dict) -> str:
    return "Columns: " + ", ".join(c["name"] for c in info.get("columns", [])[:12]) + (" ..." if len(info.get("columns", [])) > 12 else "")


def _relationships(schema) -> list:
    rels = []
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys") or []:
            if fk.get("ref_table") in schema.tables:
                rels.append(f"{t}.{fk['column']} -> {fk['ref_table']}.{fk.get('ref_column') or ''}".rstrip("."))
    return rels


OVERVIEW_PROMPT = """You describe a database to a business user, from its catalog below. In 4-7 plain sentences, in the language of the
question, say what the database appears to represent (its business domain), which main kinds of information it stores, and how the main
tables relate. Use only the catalog; say "appears to" where you infer. Do not invent tables, columns or figures.

Question: {question}
Catalog (table: rows; meaning; columns):
{catalog}
Relationships: {relationships}
"""


def answer(kind: str, question: str, schema, *, engine=None, store=None, user_id=None, connection_key=None, llm=None,
           protection=None) -> dict:
    """{'columns', 'rows', 'row_count', 'narration', 'summary', 'source': 'catalog'} or {'clarification': ...}."""
    noun = _noun(schema)
    names = sorted(schema.tables)
    tmeans, cmeans = _meanings(store, user_id, connection_key)
    internal = ("not counting the database engine's own internal tables" if getattr(schema, "dialect", "") != "mongodb" else
                "not counting system collections")
    if kind == "columns":
        found = resolve_table(question, schema)
        if not found:
            return {"clarification": f"Which {noun} do you mean? The {noun}s you can see are: " + ", ".join(names) + "."}
        t = found[0]
        info = schema.tables[t]
        pk = {c.lower() for c in info.get("primary_key") or []}
        fks = {fk["column"].lower(): f"{fk['ref_table']}.{fk.get('ref_column') or ''}" for fk in info.get("foreign_keys") or []}
        rows = []
        for i, c in enumerate(info["columns"], 1):
            key = "primary key" if c["name"].lower() in pk else (f"refers to {fks[c['name'].lower()]}" if c["name"].lower() in fks else "")
            rows.append({"Position": i, "Column": c["name"], "Type": str(c.get("type") or ""), "Key": key,
                         "Meaning": (cmeans.get(t, {}).get(c["name"]) or {}).get("meaning") or ""})
        cols = [r["Column"] for r in rows]
        text = f"The {t} {noun} has {len(cols)} columns: " + ", ".join(cols) + "."
        return _result(rows, text)
    counts = _row_counts(engine, schema, names, protection)
    rows = []
    for t in names:
        info = schema.tables[t]
        rows.append({noun.capitalize(): t, "Rows": counts.get(t), "Columns": len(info.get("columns", [])),
                     "What it stores": (tmeans.get(t) or {}).get("meaning") or _fallback_meaning(t, info)})
    if kind == "count_tables":
        text = f"The database has {len(names)} {noun}s ({internal}): " + ", ".join(names) + "."
        return _result(rows, text)
    if kind == "list_tables":
        text = (f"The database has {len(names)} {noun}s ({internal}). " +
                " ".join(f"{r[noun.capitalize()]}: {r['What it stores'].rstrip('.')}." for r in rows))
        return _result(rows, text)
    # overview: the purpose is inferred by the local model from the catalog only (names, meanings, counts, relationships)
    rels = _relationships(schema)
    text = ""
    if llm is not None:
        catalog = "\n".join(f"- {r[noun.capitalize()]}: {r['Rows'] if r['Rows'] is not None else '?'} rows; {r['What it stores']}; "
                            + ", ".join(c["name"] for c in schema.tables[r[noun.capitalize()]]["columns"][:20]) for r in rows)
        try:
            text = llm._generate(OVERVIEW_PROMPT.format(question=question, catalog=catalog[:9000],
                                                         relationships="; ".join(rels[:40]) or "none declared")).strip()
        except Exception as exc:  # noqa: BLE001 - the structural facts below are still given
            log.info("Overview narration skipped: %s", getattr(exc, "kind", type(exc).__name__))
    facts = (f"The database has {len(names)} {noun}s ({internal}) with "
             f"{sum(v for v in counts.values() if v):,} records in total"
             + (f" and {len(rels)} declared relationships" if rels else "") + ".")
    return _result(rows, (text + "\n\n" + facts).strip() if text else facts + " " +
                   " ".join(f"{r[noun.capitalize()]}: {r['What it stores'].rstrip('.')}." for r in rows))


def _result(rows: list, text: str) -> dict:
    columns = list(rows[0].keys()) if rows else []
    return {"columns": columns, "rows": rows, "row_count": len(rows), "narration": text, "summary": text, "source": "catalog",
            "execution_time_ms": 0, "truncated": False}


def describe_for_log(res: dict) -> str:
    return json.dumps({k: res.get(k) for k in ("row_count", "source")})
