"""Missing values: SQL NULL versus empty text.

A question about records that "have no X recorded" means records whose X is missing. A database can store a missing text value as
NULL, as an empty string, or both. Generated SQL often picks one of the two (`x = ''` or `x IS NULL`) without knowing which one the
data uses, so the query runs and returns a wrong count (`Company = ''` returns 0 where 49 companies are NULL).

`rewrite()` looks at every missing-value test on a text column in the generated SQL and checks the column's actual data:

  x = ''        -> x IS NULL                     when the column holds no empty strings (same records when nothing is
                                                 missing; the intended ones when NULLs exist)
                -> (x IS NULL OR x = '')         when it holds both
  x IS NULL     -> (x IS NULL OR x = '')         when the column also holds empty strings
  x <> '' / x != ''                              NULLs are already excluded by SQL's three-valued logic; unchanged
  x IS NOT NULL -> (x IS NOT NULL AND x <> '')   when the column holds empty strings

A rewrite that would compare a protected (masked) column's value with '' is not made, so the policy is never asked to allow more than
before; the user is told instead how many records hold an empty text. The data probe is one bounded, read-only aggregate per column
(`SUM(CASE ...)`), done on the server; no value leaves the database. Nothing here depends on table or column names."""
from __future__ import annotations

import logging
import re

import sqlglot
from sqlglot import exp

from core import db_connector

log = logging.getLogger("datapilot.missing")

PROBE_SECONDS = 5
_TEXT_TYPE = re.compile(r"(?i)char|text|string|clob|varchar|nvarchar|ntext|uuid")
_cache: dict = {}


def _text_column(schema, table: str, column: str) -> bool:
    for c in (schema.tables.get(table) or {}).get("columns", []):
        if c["name"].lower() == column.lower():
            t = str(c.get("type") or "")
            return not t or bool(_TEXT_TYPE.search(t))
    return False


def _counts(engine, schema, table: str, column: str) -> tuple[int, int] | None:
    """(NULL count, empty-string count) of a text column; None when it cannot be read."""
    key = (getattr(schema, "fingerprint", None), table.lower(), column.lower())
    if key in _cache:
        return _cache[key]
    q = db_connector.quote_ident
    col = q(engine, column)
    sql = (f"SELECT SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END) AS n_null, "
           f"SUM(CASE WHEN {col} IS NOT NULL AND TRIM({col}) = '' THEN 1 ELSE 0 END) AS n_empty FROM {q(engine, table)}")
    try:
        with db_connector.read_only_connection(engine, PROBE_SECONDS) as conn:
            row = conn.exec_driver_sql(sql).first()
        out = (int(row[0] or 0), int(row[1] or 0))
    except Exception as exc:  # noqa: BLE001 - unknown: the SQL is left as written
        log.info("Missing-value probe skipped for %s.%s: %s", table, column, type(exc).__name__)
        out = None
    _cache[key] = out
    return out


def _aliases(tree) -> dict:
    out = {}
    for t in tree.find_all(exp.Table):
        out[(t.alias or t.name).lower()] = t.name
    return out


def _owner(col: exp.Column, aliases: dict, schema) -> str | None:
    real = {t.lower(): t for t in schema.tables}
    if col.table:
        return real.get(str(aliases.get(col.table.lower(), "")).lower())
    owners = [real[t.lower()] for t in set(aliases.values()) if t.lower() in real
              and any(c["name"].lower() == col.name.lower() for c in schema.tables[real[t.lower()]].get("columns", []))]
    return owners[0] if len(set(owners)) == 1 else None


def _is_empty_literal(node) -> bool:
    return isinstance(node, exp.Literal) and node.is_string and str(node.this).strip() == ""


def rewrite(sql: str, schema, engine, dialect: str | None = None, protected=None) -> tuple[str, list]:
    """Returns (sql, notes). `protected(table, column)` -> True for columns whose values the user may not filter on (masked)."""
    if engine is None or getattr(schema, "dialect", "") == "mongodb":
        return sql, []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql, []
    aliases = _aliases(tree)
    notes, changed = [], False

    def info(col):
        table = _owner(col, aliases, schema)
        if not table or not _text_column(schema, table, col.name):
            return None, None
        return table, _counts(engine, schema, table, col.name)

    for node in list(tree.find_all(exp.EQ, exp.Is)):
        if isinstance(node, exp.EQ):
            def column_side(side):
                if isinstance(side, exp.Trim) and isinstance(side.this, exp.Column) and not side.args.get("expression"):
                    return side.this       # TRIM(x) = '' (plain TRIM only; TRIM with characters is a different test)
                return side if isinstance(side, exp.Column) else None
            col, lit = (column_side(node.left), node.right) if column_side(node.left) is not None else (column_side(node.right), node.left)
            if not (isinstance(col, exp.Column) and _is_empty_literal(lit)):
                continue
            table, counts = info(col)
            if not counts:
                continue
            n_null, n_empty = counts
            if n_null == 0 and n_empty > 0:
                continue                     # missing values are stored as empty text only: the SQL is already right
            is_null = exp.Is(this=col.copy(), expression=exp.Null())
            if n_empty == 0:
                # no empty texts: "x = ''" and "x IS NULL" select the same records when nothing is missing, and the intended ones
                # when NULLs exist; the presence test also needs no comparison of the value itself
                node.replace(is_null)
                if n_null:
                    notes.append(f"'{col.name} = empty text' was read as 'no {col.name} recorded': {table}.{col.name} stores missing "
                                 f"values as NULL ({n_null:,} records), not as empty text.")
            else:
                node.replace(exp.Paren(this=exp.or_(is_null, node.copy())))
                notes.append(f"Records without a {col.name} include both NULL ({n_null:,}) and empty text ({n_empty:,}) in {table}.")
            changed = True
        else:  # IS NULL / IS NOT NULL
            col = node.this
            if not (isinstance(col, exp.Column) and isinstance(node.expression, exp.Null)):
                continue
            table, counts = info(col)
            if not counts or counts[1] == 0:
                continue
            n_null, n_empty = counts
            negated = isinstance(node.parent, exp.Not)
            if protected is not None and protected(table, col.name):
                notes.append(f"{n_empty:,} records of {table} hold an empty text in {col.name}; they are counted as having a value, "
                             "because that column cannot be compared for your role.")
                continue
            empty = exp.EQ(this=exp.Trim(this=col.copy()), expression=exp.Literal.string(""))
            if negated:
                target = node.parent
                target.replace(exp.Paren(this=exp.and_(target.copy(), exp.NEQ(this=exp.Trim(this=col.copy()),
                                                                                 expression=exp.Literal.string("")))))
                notes.append(f"{n_empty:,} records of {table} hold an empty text in {col.name}; they were treated as having no value.")
            else:
                node.replace(exp.Paren(this=exp.or_(node.copy(), empty)))
                notes.append(f"{n_empty:,} records of {table} hold an empty text in {col.name}; they were counted as having no value "
                             f"(together with {n_null:,} NULL).")
            changed = True
    return (tree.sql(dialect=dialect or None) if changed else sql), list(dict.fromkeys(notes))
