"""
Section 9 of the spec: "SQL Query Validation and Safety Layer".

The AI is only ever allowed to produce SELECT/WITH (read-only) statements.
This module is the last line of defense before anything the model writes
touches a real database: it strips markdown fences, rejects multiple
statements, blocks any write/DDL/admin keyword, checks that only known
tables/columns are referenced, and enforces a row limit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, SqlglotError, TokenError
from sqlglot.optimizer.qualify import qualify

BLOCKED_KEYWORDS = [
    "insert", "update", "delete", "drop", "alter", "truncate", "create",
    "grant", "revoke", "attach", "detach", "pragma", "exec", "execute",
    "call", "merge", "replace", "vacuum", "reindex", "into outfile",
    "load_file", "xp_cmdshell", "shutdown",
]

# LIMIT works on sqlite / postgresql / mysql / mariadb, which is everything
# this app supports connecting to.
LIMIT_RE = re.compile(r"\blimit\s+\d+", re.IGNORECASE)

BLOCKED_FUNCTIONS = {
    "pg_sleep", "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "lo_import",
    "lo_export", "dblink", "dblink_exec", "pg_terminate_backend", "pg_cancel_backend",
    "set_config", "pg_reload_conf", "copy", "sleep", "benchmark", "load_file", "get_lock",
    "load_extension", "readfile", "writefile", "fts3_tokenizer", "sys_exec", "sys_eval",
}

# table-valued functions that read the engine catalog (SQLite pragma_table_info('t'), pragma_index_list ...): they expose the
# structure of any table, also tables and columns outside the role's visible catalog. Database-structure questions are answered
# from DataPilot's own catalog instead (core/catalog_answer.py).
CATALOG_FUNCTION_PREFIXES = ("pragma_",)

_WRITE_NODE_NAMES = [
    "Insert", "Update", "Delete", "Drop", "Create", "Alter", "AlterTable", "Command", "Merge",
    "TruncateTable", "Pragma", "Set", "Use", "Copy", "Into", "Lock", "Grant", "Revoke",
    "Transaction", "Commit", "Rollback", "Attach", "Detach", "Analyze", "LoadData",
]
WRITE_NODES = tuple(getattr(exp, n) for n in _WRITE_NODE_NAMES if hasattr(exp, n))

_SQLGLOT_DIALECTS = {"sqlite": "sqlite", "postgresql": "postgres", "mysql": "mysql", "mariadb": "mysql", "mssql": "tsql"}

# Phase 5.6 SQL Server: extra checks applied only to the tsql dialect, so SQLite / PostgreSQL behaviour is unchanged.
# Keywords: T-SQL statements with side effects or server control that are not covered by the write-node walk.
TSQL_BLOCKED_KEYWORDS = ["waitfor", "dbcc", "reconfigure", "bulk", "openrowset", "opendatasource", "openquery", "backup",
                         "restore", "kill", "deny", "checkpoint", "readtext", "writetext", "updatetext"]
# Functions / procedures that read files or other servers, run commands, or expose server internals.
TSQL_BLOCKED_FUNCTIONS = {"openrowset", "opendatasource", "openquery", "openxml", "xp_cmdshell", "xp_dirtree", "xp_fileexist",
                          "xp_regread", "xp_subdirs", "sp_executesql", "sp_oacreate", "sp_oamethod", "fn_get_audit_file",
                          "fn_xe_file_target_read_file", "fn_trace_gettable", "pwdencrypt", "pwdcompare"}


def _check_tsql(sql: str, tree: exp.Expression) -> None:
    lowered = _strip_literals_and_comments(sql).lower()
    for kw in TSQL_BLOCKED_KEYWORDS:
        if re.search(rf"\b{re.escape(kw)}\b", lowered):
            raise SQLValidationError(f"Query blocked: contains disallowed keyword '{kw}'.")
    for func in tree.find_all(exp.Func):
        name = str(func.sql_name() if not isinstance(func, exp.Anonymous) else func.this).lower()
        if name in TSQL_BLOCKED_FUNCTIONS or name.startswith(("xp_", "sp_")):
            raise SQLValidationError(f"Query blocked: function '{name}' is not allowed.")
    # three-part names reach other databases, four-part names linked servers: only the connected database may be queried
    for table in tree.find_all(exp.Table):
        if table.args.get("catalog") is not None:
            raise SQLValidationError("Query blocked: references to other databases or linked servers are not allowed.")


class SQLValidationError(Exception):
    pass


class FixableSQLError(SQLValidationError):
    pass


@dataclass
class ValidatedQuery:
    sql: str
    tables: list = field(default_factory=list)
    joins: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    limit_added: bool = False   # the validator appended LIMIT max_rows: a full result may have been cut off there


def strip_markdown_fences(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(sql)?", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"```$", "", text).strip()
    return text


_STRING_RE = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`")
_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


def _strip_literals_and_comments(sql: str) -> str:
    return _STRING_RE.sub("''", _COMMENT_RE.sub(" ", sql))


def _check_blocked_keywords(sql: str) -> None:
    lowered = _strip_literals_and_comments(sql).lower()
    for kw in BLOCKED_KEYWORDS:
        pattern = rf"\b{re.escape(kw)}\b"
        if kw == "replace":
            pattern += r"(?!\s*\()"
        # word-boundary match so e.g. "created_at" doesn't trip "create"
        if re.search(pattern, lowered):
            raise SQLValidationError(f"Query blocked: contains disallowed keyword '{kw}'.")


def _parse_single(sql: str, dialect: str | None):
    glot_dialect = _SQLGLOT_DIALECTS.get(dialect or "", None)
    try:
        statements = [s for s in sqlglot.parse(sql, read=glot_dialect) if s is not None]
    except (ParseError, TokenError) as exc:
        lowered = sql.lower().lstrip()
        if not (lowered.startswith("select") or lowered.startswith("with")):
            raise SQLValidationError("Only read-only SELECT queries are allowed.") from exc
        detail = re.sub(r"<Token token_type: [^,]+, text: ([^,]*),[^>]*>", r"'\1'",
                        str(exc).splitlines()[0][:300] if str(exc) else "could not be parsed")
        raise FixableSQLError(f"The SQL is not valid {dialect or 'SQL'} syntax: {detail}") from exc
    if len(statements) != 1:
        raise SQLValidationError("Only a single SELECT statement is allowed.")
    return statements[0], glot_dialect


def _lowercase_identifiers(tree: exp.Expression) -> exp.Expression:
    def _lower(node):
        if isinstance(node, exp.Identifier) and isinstance(node.this, str):
            node.set("this", node.this.lower())
        return node
    return tree.transform(_lower)


def _cte_names(tree: exp.Expression) -> set[str]:
    return {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}


def _referenced_tables(tree: exp.Expression) -> tuple[list, bool]:
    ctes = _cte_names(tree)
    found, has_table_function = [], False
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            fname = (table.this.sql_name() if isinstance(table.this, exp.Func) and not isinstance(table.this, exp.Anonymous)
                     else str(getattr(table.this, "this", "") or table.this.sql())).lower()
            if fname.startswith(CATALOG_FUNCTION_PREFIXES):
                # engine catalog functions read any table's structure, including tables and columns the role may not see
                raise FixableSQLError("Engine catalog functions (" + fname.split("(")[0] + ") are not available. Query only the tables "
                                      "and columns listed in the context.")
            has_table_function = True
            continue
        name = table.name
        if not table.db and name.lower() in ctes:
            continue
        found.append((table.db or "", name))
    if any(tree.find_all(exp.Unnest, exp.Lateral)):
        has_table_function = True
    return found, has_table_function


def _check_functions(tree: exp.Expression) -> None:
    for func in tree.find_all(exp.Func):
        name = func.sql_name() if not isinstance(func, exp.Anonymous) else str(func.this)
        if str(name).lower() in BLOCKED_FUNCTIONS:
            raise SQLValidationError(f"Query blocked: function '{str(name).lower()}' is not allowed.")


def _namespaced(schema) -> tuple[set, set]:
    """(bare names of default-namespace tables, {(namespace, name)} of tables in other namespaces) - Phase 5.5 keys are
    `<namespace>.<table>` for non-default namespaces (info["schema"] set) and bare names otherwise."""
    bare, qualified = set(), set()
    for key, info in schema.tables.items():
        ns = info.get("schema")
        if ns:
            qualified.add((ns.lower(), key.lower()[len(ns) + 1:] if key.lower().startswith(ns.lower() + ".") else key.lower()))
        else:
            bare.add(key.lower())
    return bare, qualified


def _check_tables(found: list, schema, known_identifiers: set | None) -> list:
    keys = []
    if schema is not None and schema.tables:
        bare, qualified = _namespaced(schema)
        allowed_dbs = {d.lower() for d in (schema.default_schema, "main") if d}
        unknown = []
        for db, name in found:
            d, n = (db or "").lower(), name.lower()
            if (not d or d in allowed_dbs) and n in bare:
                keys.append(name)
            elif d and (d, n) in qualified:
                keys.append(f"{db}.{name}")
            else:
                unknown.append(f"{db}.{name}" if db else name)
    elif known_identifiers:
        known = {t.lower() for t in known_identifiers}
        unknown = [name for _db, name in found if name.lower() not in known]
        keys = [name for _db, name in found]
    else:
        unknown = []
        keys = [name for _db, name in found]
    if unknown:
        raise FixableSQLError(
            "Query references unknown table(s): " + ", ".join(sorted({u.lower() for u in unknown}))
        )
    return sorted(set(keys))


def _nested_schema(schema) -> tuple[dict, str]:
    default = (schema.default_schema or "main").lower()
    nested: dict = {default: {}}
    for tname, info in schema.tables.items():
        ns = (info.get("schema") or "").lower()
        cols = {c["name"].lower(): (c["type"] or "TEXT") for c in info["columns"]}
        if ns:
            name = tname.lower()[len(ns) + 1:] if tname.lower().startswith(ns + ".") else tname.lower()
            nested.setdefault(ns, {})[name] = cols
        else:
            nested[default][tname.lower()] = cols
    return nested, default


def _column_equalities(node: exp.Expression, alias_to_table: dict) -> list:
    pairs = []
    for eq in node.find_all(exp.EQ):
        left, right = eq.left, eq.right
        if isinstance(left, exp.Column) and isinstance(right, exp.Column):
            lt = alias_to_table.get(left.table.lower()) if left.table else None
            rt = alias_to_table.get(right.table.lower()) if right.table else None
            if lt and rt and (lt, left.name.lower()) != (rt, right.name.lower()):
                pairs.append({
                    "left_alias": left.table.lower(), "right_alias": right.table.lower(),
                    "left_table": lt, "left_column": left.name.lower(),
                    "right_table": rt, "right_column": right.name.lower(),
                })
    return pairs


def _extract_joins(qualified: exp.Expression, alias_to_table: dict) -> tuple[list, int]:
    joins, unconstrained = [], 0
    where_pairs = []
    for where in qualified.find_all(exp.Where):
        where_pairs.extend(_column_equalities(where, alias_to_table))
    where_aliases = {p["left_alias"] for p in where_pairs} | {p["right_alias"] for p in where_pairs}

    for join in qualified.find_all(exp.Join):
        on = join.args.get("on")
        using = join.args.get("using")
        joined_alias = (join.this.alias_or_name or "").lower() if isinstance(join.this, exp.Table) else ""
        trivially_true = on is None or (isinstance(on, exp.Boolean) and on.this is True)
        if trivially_true and not using and joined_alias not in where_aliases:
            unconstrained += 1
        if on is not None:
            joins.extend(_column_equalities(on, alias_to_table))
    joins.extend(where_pairs)

    unique, seen = [], set()
    for j in joins:
        key = (j["left_table"], j["left_column"], j["right_table"], j["right_column"])
        if key not in seen:
            seen.add(key)
            unique.append({k: v for k, v in j.items() if not k.endswith("_alias")})
    return unique, unconstrained


UNKNOWN_COLUMN_OWNERS_SHOWN = 4
UNKNOWN_COLUMN_SIMILAR_SHOWN = 4


def unknown_column_hint(message: str, used_tables: list, schema) -> str:
    """RC-10 (banking full run, 2026-11-22): 10 of 14 'unknown column' failures used a column that exists, but in another table of
    the context (a ledger balance placed on the account master instead of the balance table), and three repair rounds told the
    model only 'Unknown column: ldgr_bal'. The repair now says which tables hold that column and which columns of the tables the
    query uses have similar names. Only the schema the caller passed (the user's visible schema) is consulted."""
    import difflib
    m = re.search(r"(?:Unknown column: |Column ')([A-Za-z0-9_$#@]+)", message or "")
    if not m or schema is None or not getattr(schema, "tables", None):
        return ""
    col = m.group(1).lower()
    used = {t.lower() for t in used_tables}
    owners = [t for t, info in schema.tables.items() if any(c["name"].lower() == col for c in info.get("columns", []))]
    bits = []
    if owners:
        shown = sorted(owners, key=lambda t: (t.lower() in used, t))[:UNKNOWN_COLUMN_OWNERS_SHOWN]
        real = next(c["name"] for c in schema.tables[shown[0]]["columns"] if c["name"].lower() == col)
        bits.append(f"{real} is not a column of the table it was used with; it is a column of " + ", ".join(shown)
                    + (" (join that table on a listed relationship, or qualify the column with it)" if not set(o.lower() for o in owners) <= used
                       else " (qualify it with that table's alias)"))
    else:
        bits.append(f"no table has a column named {m.group(1)}")
    near = []
    for t, info in schema.tables.items():
        if t.lower() not in used:
            continue
        names = [c["name"] for c in info.get("columns", [])]
        for n in difflib.get_close_matches(col, [x.lower() for x in names], n=2, cutoff=0.6):
            near.append(f"{t}.{next(x for x in names if x.lower() == n)}")
    if near:
        bits.append("similar columns of the tables used: " + ", ".join(near[:UNKNOWN_COLUMN_SIMILAR_SHOWN]))
    return "; ".join(bits) + "."


CLOSE_NAME_MIN_RATIO = 0.8
CLOSE_NAME_MARGIN = 0.08


def correct_unknown_columns(sql: str, schema, dialect: str | None = None) -> tuple[str | None, list]:
    """RC-17 (RC-7 full run, 2026-11-25): 11 answers stayed blocked on an 'unknown column' after two model repairs - a misspelled
    name (NTLTY for NTNLTY) or a real column qualified with the wrong table of the same query. Corrected deterministically, from
    `schema` only (the caller passes the user's visible schema) and only among the tables the query already uses:
      - an unqualified or wrongly qualified column that exactly one used table has is qualified with that table;
      - otherwise a name whose closest match among the used tables' columns is clearly the closest (ratio >= CLOSE_NAME_MIN_RATIO and
        ahead of the next by CLOSE_NAME_MARGIN) is replaced by it.
    Anything ambiguous is left alone (None): the model repair then runs as before. Returns (corrected SQL or None, notes)."""
    import difflib
    if schema is None or not getattr(schema, "tables", None):
        return None, []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return None, []
    lower = {t.lower(): t for t in schema.tables}
    cols_of = {t: {c["name"].lower(): c["name"] for c in schema.tables[t]["columns"]} for t in schema.tables}
    alias_tab: dict = {}
    ctes = _cte_names(tree)
    for tb in tree.find_all(exp.Table):
        real = lower.get(tb.name.lower())
        if real and tb.name.lower() not in ctes:
            alias_tab[(tb.alias or tb.name).lower()] = real
    if not alias_tab:
        return None, []
    derived = {a.alias.lower() for a in tree.find_all(exp.Alias) if a.alias} | {s.alias.lower() for s in tree.find_all(exp.Subquery) if s.alias}
    used = sorted(set(alias_tab.values()))
    notes, changed = [], False
    for col in list(tree.find_all(exp.Column)):
        name = col.name.lower()
        if not name or name in derived:
            continue
        qual = col.table.lower() if col.table else None
        if qual and qual not in alias_tab:
            continue                                  # a CTE / subquery alias: not checked here
        target_tables = [alias_tab[qual]] if qual else used
        if any(name in cols_of[t] for t in target_tables):
            continue
        owners = [t for t in used if name in cols_of[t]]
        if len(owners) == 1:
            alias = next(a for a, t in alias_tab.items() if t == owners[0])
            col.set("table", exp.to_identifier(alias))
            col.set("this", exp.to_identifier(cols_of[owners[0]][name]))
            notes.append(f"{col.name} belongs to {owners[0]}; the query was corrected to use that table's column.")
            changed = True
            continue
        if owners:
            return None, []                           # several used tables have it: ambiguous
        pool = [(t, c) for t in target_tables for c in cols_of[t]]
        scored = sorted(((difflib.SequenceMatcher(None, name, c).ratio(), t, c) for t, c in pool), reverse=True)
        if not scored or scored[0][0] < CLOSE_NAME_MIN_RATIO or (len(scored) > 1 and scored[0][0] - scored[1][0] < CLOSE_NAME_MARGIN):
            return None, []
        _r, t, c = scored[0]
        real = cols_of[t][c]
        notes.append(f"{col.name} does not exist; the closest column of {t}, {real}, was used.")
        col.set("this", exp.to_identifier(real))
        changed = True
    # RC-22 (RC-20 full run, 2026-11-26): a join key named on the wrong table (CM_CRD_LMT.APPL_ID) was moved to the only used table
    # that has it, turning 'ON CM_CRD_LMT.APPL_ID = CAP_APPL.APPL_ID' into 'CAP_APPL.APPL_ID = cap_appl.APPL_ID' - always true, a
    # silent cross join (5 wrong answers). A correction that leaves any comparison of a column with itself is not made: the
    # model repair (with the unknown-column hint) decides, as before RC-17.
    if changed:
        for eq in tree.find_all(exp.EQ):
            l, r = eq.left, eq.right
            if (isinstance(l, exp.Column) and isinstance(r, exp.Column) and l.name.lower() == r.name.lower()
                    and (l.table or "").lower() == (r.table or "").lower()):
                return None, []
    return (tree.sql(dialect=dialect or None) if changed else None), notes


def validate_query(sql: str, schema=None, dialect: str | None = None,
                    known_identifiers: set | None = None, max_rows: int = 500, hint_schema=None) -> ValidatedQuery:
    """hint_schema: the schema the user may see; only it is used to say where an unknown column lives (never the full schema,
    which can hold tables and columns hidden from the role). None: no hint."""
    sql = strip_markdown_fences(sql)
    if not sql:
        raise SQLValidationError("The model did not return a SQL query.")
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise SQLValidationError("The model did not return a SQL query.")

    dialect = dialect or (schema.dialect if schema is not None else None)
    tree, glot_dialect = _parse_single(sql, dialect)

    if not isinstance(tree, exp.Query):
        raise SQLValidationError("Only read-only SELECT queries are allowed.")
    if any(tree.find_all(*WRITE_NODES)):
        raise SQLValidationError("Only read-only SELECT queries are allowed.")

    _check_blocked_keywords(sql)
    _check_functions(tree)
    if glot_dialect == "tsql":
        _check_tsql(sql, tree)

    warnings: list[str] = []
    found, has_table_function = _referenced_tables(tree)
    tables = _check_tables(found, schema, known_identifiers)

    joins: list = []
    if schema is not None and schema.tables:
        if has_table_function:
            warnings.append("Column-level validation skipped (query uses table-valued functions).")
        else:
            nested, default_db = _nested_schema(schema)
            try:
                lowered = _lowercase_identifiers(tree.copy())
                qualified = qualify(
                    lowered, schema=nested, db=default_db, dialect=glot_dialect,
                    validate_qualify_columns=True, expand_stars=True,
                    quote_identifiers=False, identify=False,
                )
                alias_to_table = {}
                for table in qualified.find_all(exp.Table):
                    if isinstance(table.this, exp.Identifier):
                        tdb = (table.db or "").lower()
                        tkey = f"{tdb}.{table.name.lower()}" if tdb and tdb != default_db else table.name.lower()
                        alias_to_table[(table.alias or table.name).lower()] = tkey
                joins, unconstrained = _extract_joins(qualified, alias_to_table)
                if unconstrained:
                    warnings.append(
                        f"{unconstrained} join(s) have no join condition; the result may be a cartesian product.")
            except OptimizeError as exc:
                message = str(exc).split(". Line")[0][:200]
                hint = unknown_column_hint(message, [n for _db, n in found], hint_schema) if hint_schema is not None else ""
                raise FixableSQLError(f"Query references an unknown or ambiguous column: {message}" + (f" ({hint})" if hint else "")) from exc
            except (SqlglotError, RecursionError, KeyError, AttributeError):
                warnings.append("Column-level validation could not be completed for this query.")

    limit_added = tree.args.get("limit") is None
    if limit_added and glot_dialect == "tsql":
        # SQL Server has no LIMIT: the row cap is added to the parsed statement and rendered as TOP (n) by sqlglot
        sql = tree.copy().limit(max_rows).sql(dialect="tsql")
    elif limit_added:
        sql = sql.rstrip().rstrip(";") + f"\nLIMIT {max_rows}"

    return ValidatedQuery(sql=sql, tables=tables, joins=joins, warnings=warnings, limit_added=limit_added)


def validate_and_prepare(sql: str, known_identifiers: set[str], max_rows: int,
                          schema=None, dialect: str | None = None) -> str:
    """Raises SQLValidationError if the query is unsafe. Otherwise returns a
    cleaned-up, row-capped version of the query ready to execute."""
    return validate_query(sql, schema=schema, dialect=dialect,
                          known_identifiers=known_identifiers, max_rows=max_rows).sql
