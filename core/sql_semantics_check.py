"""Deterministic semantic checks on generated SQL, run after syntax/safety validation and before execution.

They catch errors that execute fine but return a wrong answer, and that recur across databases:

  fan-out     SUM/AVG over a table's column while that table is joined (directly or through further joins) to a side whose join
              key is NOT unique: every row is repeated once per matching row, so the total is inflated (the classic "fan trap",
              e.g. summing invoice amounts after joining payments).
  ungrounded  an equality / IN filter on a text value the question never mentions (e.g. status = 'ACTIVE' for "balance of each
              account"), or a date range in a question that names no time at all. Generated SQL must not narrow the answer on its
              own. Negative filters (<>, NOT IN) are not checked: "overdue" legitimately becomes status <> 'PAID'.

A finding is returned as text for ONE repair round (text_to_sql calls these checks on the first SQL only), so a check can never
cause an endless loop and a repair that keeps the construct is accepted. Nothing here is specific to a database or a benchmark:
uniqueness comes from declared keys or a bounded duplicate probe; grounding uses the question words and abbreviation expansion."""
from __future__ import annotations

import logging
import re
from functools import lru_cache

import sqlglot
from sqlglot import exp

from config import Config
from core import db_connector
from core.rag import lexicon

log = logging.getLogger("datapilot.sqlcheck")

_TIME_CUES = re.compile(r"(?i)\b((19|20)\d{2}|jan\w*|feb\w*|mar(ch)?|apr\w*|may|jun\w*|jul\w*|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*|q[1-4]|"
                        r"today|yesterday|tomorrow|day|days|daily|week\w*|month\w*|quarter\w*|year\w*|annual\w*|date|dates|since|"
                        r"before|after|ago|last|recent\w*|current\w*|overdue|due|past|future|period|ytd|mtd|time|when|during|until|"
                        r"between|latest|earliest|newest|oldest|expired|expiring)\b")
_DATE_LIT = re.compile(r"^\d{4}-\d{2}-\d{2}")
_CALENDAR_PART = re.compile(r"(?i)\b(day|days)\s+of\s+(?:the|each|a|every)?\s*(month|week|year)\b")
_EXPLICIT_PERIOD = re.compile(r"(?i)\b((19|20)\d{2}|january|february|march|april|may|june|july|august|september|october|november|"
                              r"december|this|last|next|previous|current|ago|today|yesterday|since)\b")
_probe_cache: dict = {}
UNIQUENESS_PROBE_SECONDS = 5


def _scope_tables(select: exp.Select) -> dict:
    """alias -> table name for the tables of this SELECT scope (not of nested subqueries)."""
    out = {}
    sources = []
    frm = select.args.get("from_") or select.args.get("from")  # sqlglot >= 26 names it "from_"
    if frm is not None:
        sources.append(frm.this)
    sources += [j.this for j in select.args.get("joins") or []]
    for s in sources:
        if isinstance(s, exp.Table):
            out[(s.alias_or_name or s.name).lower()] = s.name
    return out


def _column_table(col: exp.Column, aliases: dict, schema) -> str | None:
    if col.table:
        return aliases.get(col.table.lower())
    owners = [t for t in set(aliases.values()) if any(c["name"].lower() == col.name.lower() for c in schema.tables.get(t, {}).get("columns", []))]
    return owners[0] if len(owners) == 1 else None


def _is_unique(engine, schema, table: str, column: str) -> bool | None:
    info = schema.tables.get(table) or {}
    pk = [c.lower() for c in info.get("primary_key") or []]
    if pk == [column.lower()]:
        return True
    for u in info.get("unique_constraints") or []:
        if [c.lower() for c in u.get("columns") or []] == [column.lower()]:
            return True
    key = (getattr(schema, "fingerprint", None), table, column.lower())
    if key in _probe_cache:
        return _probe_cache[key]
    q = db_connector.quote_ident
    sql = db_connector.limit_select(engine, f"SELECT 1 FROM {q(engine, table)} WHERE {q(engine, column)} IS NOT NULL "
                                          f"GROUP BY {q(engine, column)} HAVING COUNT(*) > 1", 1)
    try:
        # read-only and time-limited like every other probe (a GROUP BY over a large table must not hold up the question)
        with db_connector.read_only_connection(engine, UNIQUENESS_PROBE_SECONDS) as conn:
            dup = conn.exec_driver_sql(sql).first() is not None
    except Exception as exc:  # noqa: BLE001 - unknown uniqueness (also on timeout): no finding (never a false alarm from a failed probe)
        log.info("Uniqueness probe skipped for %s.%s: %s", table, column, type(exc).__name__)
        return None
    _probe_cache[key] = not dup
    return not dup


def _same_column_elsewhere(select, aliases: dict, schema, other: str) -> str:
    """When the query reads a column of the row-repeating table `other` (outside its join condition) that another table of the same
    query also has, name that column: reading it there needs no join to `other` (lft grouped by k_trm.strm while the joined bn_reg
    records strm per bin)."""
    keys = set()
    for j in select.args.get("joins") or []:
        on = j.args.get("on")
        keys |= {id(c) for c in (on.find_all(exp.Column) if on is not None else [])}
    used = sorted({c.name.lower() for c in select.find_all(exp.Column)
                   if id(c) not in keys and c.find_ancestor(exp.Select) is select and c.find_ancestor(exp.AggFunc) is None
                   and _column_table(c, aliases, schema) == other})
    tips = []
    for col in used:
        owners = sorted(t for t in set(aliases.values()) if t != other and col in {c["name"].lower() for c in (schema.tables.get(t) or {}).get("columns", [])})
        if owners:
            tips.append(f"{other}.{col} is also recorded as {owners[0]}.{col}, which is already in the query: use {owners[0]}.{col} "
                        f"and drop the join to {other}")
    return (" " + "; ".join(tips[:2]) + ".") if tips else ""


def fanout_findings(sql: str, schema, engine, dialect: str | None = None) -> list[str]:
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001 - unparsable SQL is the validator's business
        return []
    findings = []
    for select in tree.find_all(exp.Select):
        aliases = _scope_tables(select)
        if len(aliases) < 2:
            continue
        edges = []
        for j in select.args.get("joins") or []:
            on = j.args.get("on")
            for eq in (on.find_all(exp.EQ) if on is not None else []):
                if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                    a, b = _column_table(eq.left, aliases, schema), _column_table(eq.right, aliases, schema)
                    if a and b and a != b:
                        edges.append((a, eq.left.name, b, eq.right.name))
        if not edges:
            continue
        aggregated = set()
        for fn in list(select.find_all(exp.Sum)) + list(select.find_all(exp.Avg)):
            if fn.find_ancestor(exp.Select) is not select:
                continue
            cols = list(fn.find_all(exp.Column))
            if len(cols) == 1:
                t = _column_table(cols[0], aliases, schema)
                if t:
                    aggregated.add((t, cols[0].name, fn.key.upper()))
        for table, column, func in sorted(aggregated):
            # walk the join graph from `table`; crossing an edge into a non-unique key multiplies `table`'s rows
            seen, frontier = {table}, [table]
            while frontier:
                cur = frontier.pop()
                for a, ac, b, bc in edges:
                    for src, other, other_col in ((a, b, bc), (b, a, ac)):
                        if src != cur or other in seen:
                            continue
                        seen.add(other)
                        frontier.append(other)
                        if _is_unique(engine, schema, other, other_col) is False:
                            findings.append(f"Fan-out: {table} is joined to {other} on {other}.{other_col}, which repeats {table} rows "
                                            f"(several {other} rows per {table} row), so {func}({table}.{column}) counts values more "
                                            f"than once. Aggregate {table} on its own (e.g. in a subquery) or aggregate {other} before "
                                            f"joining." + _same_column_elsewhere(select, aliases, schema, other))
        if findings:
            break
    return findings[:2]


def _relationship_graph(schema, relationships: list | None = None) -> tuple[set, dict]:
    """(edges, adjacency) over declared foreign keys plus discovered relationships, all names lower-case."""
    edges = set()
    adj: dict = {}

    real = {t.lower(): t for t in schema.tables}

    def add(a, ac, b, bc):
        cond = f"{real.get(a.lower(), a)}.{ac} = {real.get(b.lower(), b)}.{bc}"  # the database's own spelling
        a, ac, b, bc = a.lower(), ac.lower(), b.lower(), bc.lower()
        edges.add((a, ac, b, bc))
        edges.add((b, bc, a, ac))
        adj.setdefault(a, []).append((b, cond))
        adj.setdefault(b, []).append((a, cond))
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            add(t, fk["column"], fk["ref_table"], fk["ref_column"])
    for r in relationships or []:
        r = r if isinstance(r, (list, tuple)) else (r.get("child_table"), r.get("child_column"), r.get("parent_table"), r.get("parent_column"))
        if all(r[:4]):
            add(*r[:4])
    return edges, adj


def _shortest_path(adj: dict, a: str, b: str, max_hops: int = 3) -> list | None:
    """Join conditions of the shortest known path a -> b (breadth first), or None."""
    a, b = a.lower(), b.lower()
    seen, frontier = {a}, [(a, [])]
    while frontier:
        nxt = []
        for node, steps in frontier:
            for other, cond in adj.get(node, []):
                if other in seen or len(steps) >= max_hops:
                    continue
                seen.add(other)
                if other == b:
                    return steps + [cond]
                nxt.append((other, steps + [cond]))
        frontier = nxt
    return None


def _directed_edges(schema, relationships: list | None = None) -> list:
    """(child, child_col, parent, parent_col) over declared foreign keys and discovered relationships, real spelling."""
    real = {t.lower(): t for t in schema.tables}
    out = []
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            if fk.get("ref_table", "").lower() in real:
                out.append((t, fk["column"], real[fk["ref_table"].lower()], fk["ref_column"]))
    for r in relationships or []:
        if isinstance(r, dict):
            if r.get("ambiguous") or r.get("child_columns"):
                continue
            r = (r.get("child_table"), r.get("child_column"), r.get("parent_table"), r.get("parent_column"))
        r = tuple(r[:4])
        if len(r) == 4 and all(r) and r[0].lower() in real and r[2].lower() in real:
            out.append((real[r[0].lower()], r[1], real[r[2].lower()], r[3]))
    return list(dict.fromkeys(out))


def lookup_path(schema, relationships, a: str, b: str, max_hops: int = 3) -> list | None:
    """The UNIQUE shortest path a -> b that only moves from a child row to its parent (each step finds at most one row, so the rows
    of `a` are never repeated), as a list of (table joined, join condition) steps; None when there is none or two exist."""
    a, b = a.lower(), b.lower()
    adj: dict = {}
    for c, cc, p, pc in _directed_edges(schema, relationships):
        adj.setdefault(c.lower(), []).append((p, f"{c}.{cc} = {p}.{pc}"))
    frontier, seen = [(a, [])], {a}
    for _depth in range(max_hops):
        found, nxt = [], []
        for node, steps in frontier:
            for parent, cond in adj.get(node, []):
                if parent.lower() == b:
                    found.append(steps + [(parent, cond)])
                elif parent.lower() not in seen:
                    nxt.append((parent.lower(), steps + [(parent, cond)]))
        if found:
            return found[0] if len({tuple(found_p) for found_p in found}) == 1 else None
        for node, _s in nxt:
            seen.add(node)
        frontier = nxt
    return None


_JOIN_GENERIC = {"id", "no", "cd", "code", "ref", "key", "nbr", "num", "number", "nr"}
_JOIN_DATA_CACHE: dict = {}


def _join_tokens(*names) -> set:
    out = set()
    for n in names:
        for t in lexicon.identifier_tokens(n or ""):
            t = t.lower()
            if len(t) >= 3 and t not in _JOIN_GENERIC:
                out.add(t)
    return out


def join_supported_by_data(engine, schema, a: str, ac: str, b: str, bc: str) -> bool:
    """E12 (2026-11-28): a join that no discovered relationship supports is still a reference when the data and the names say so:
    one side is unique (a key), at least 98 % of the other side's distinct values are found in it (at least two distinct values),
    and the referencing column shares a name part with the key's table or column (CR_ACCT_ID -> CM_CRACCT.CRA_ID, PLSTC_ID ->
    CM_PLSTC.PL_ID). Measured offline against the truth relationships of seven databases: 96 of 120 true references accepted,
    1 of 393 coincidental id pairs accepted (data alone, without the name part: 82 of 393). Read-only, cached per engine."""
    if engine is None or schema is None:
        return False
    real = {t.lower(): t for t in schema.tables}
    ta, tb = real.get(str(a).lower()), real.get(str(b).lower())
    if not ta or not tb:
        return False
    cols = {t: {c["name"].lower(): c["name"] for c in schema.tables[t]["columns"]} for t in (ta, tb)}
    ca, cb = cols[ta].get(str(ac).lower()), cols[tb].get(str(bc).lower())
    if not ca or not cb:
        return False
    key = (id(engine), ta, ca, tb, cb)
    if key in _JOIN_DATA_CACHE:
        return _JOIN_DATA_CACHE[key]
    q = engine.dialect.identifier_preparer.quote
    ok = False
    try:
        with db_connector.read_only_connection(engine, timeout_seconds=10) as conn:   # query_only + time limit
            for ft, fc, kt, kc in ((ta, ca, tb, cb), (tb, cb, ta, ca)):
                if not (_join_tokens(fc) and any(x == y or x in y or y in x for x in _join_tokens(fc) for y in _join_tokens(kt, kc))):
                    continue
                n, d = conn.exec_driver_sql(f"SELECT COUNT({q(kc)}), COUNT(DISTINCT {q(kc)}) FROM {q(kt)}").fetchone()
                if not n or n != d:
                    continue
                tot = conn.exec_driver_sql(f"SELECT COUNT(DISTINCT {q(fc)}) FROM {q(ft)} WHERE {q(fc)} IS NOT NULL").fetchone()[0]
                if tot < 2:
                    continue
                hit = conn.exec_driver_sql(f"SELECT COUNT(DISTINCT {q(fc)}) FROM {q(ft)} WHERE {q(fc)} IN "
                                           f"(SELECT {q(kc)} FROM {q(kt)})").fetchone()[0]
                if hit / tot >= 0.98:
                    ok = True
                    break
    except Exception as exc:  # noqa: BLE001 - no evidence: the finding stays
        log.info("Join data check skipped: %s", type(exc).__name__)
    _JOIN_DATA_CACHE[key] = ok
    return ok


def unknown_join_findings(joins: list, schema, relationships: list | None = None, engine=None) -> list[str]:
    """An equi-join between differently named columns that no declared or discovered relationship supports (e.g. loans.cpy_id =
    titles.ttl_id: two integer ids overlap by coincidence) usually skips a table. The finding names the known path between the two
    tables when there is one. Same-named columns (a.k = b.k) are not flagged: they are the common, usually intended join.
    With `engine` (E12), a join that the data and the names support as a reference is not flagged."""
    edges, adj = _relationship_graph(schema, relationships)
    findings = []
    for j in joins or []:
        a, ac, b, bc = (str(j.get(k) or "").lower() for k in ("left_table", "left_column", "right_table", "right_column"))
        if not (a and b) or a == b or ac == bc or (a, ac, b, bc) in edges:
            continue
        if Config.SQL_JOIN_DATA_CHECK and join_supported_by_data(engine, schema, a, ac, b, bc):
            continue
        path = _shortest_path(adj, a, b)
        msg = f"The join {a}.{ac} = {b}.{bc} does not follow any known relationship (different columns that may match by coincidence)."
        if path:
            msg += " Known join path: " + ", ".join(path) + "."
        findings.append(msg)
    return findings[:2]


def referenced_tables(sql: str, schema, dialect: str | None = None) -> set:
    """Schema tables (exact names) that a statement reads, including inside subqueries."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return set()
    by_lower = {t.lower(): t for t in schema.tables}
    return {by_lower[t.name.lower()] for t in tree.find_all(exp.Table) if t.name and t.name.lower() in by_lower}


def qualify_equijoined_columns(sql: str, schema, dialect: str | None = None) -> str:
    """Qualifies an unqualified column that exists in several tables of the same SELECT when all those tables are equi-joined on that
    very column (`... JOIN b ON a.k = b.k`): every candidate has the same value, so qualifying with the first one cannot change the
    answer. Any other ambiguity is left for validation and repair. Returns the SQL unchanged when there is nothing to do."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    changed = False
    for select in tree.find_all(exp.Select):
        aliases = _scope_tables(select)
        if len(aliases) < 2:
            continue
        joined_on = {}
        for j in select.args.get("joins") or []:
            on = j.args.get("on")
            for eq in (on.find_all(exp.EQ) if on is not None else []):
                if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column) and eq.left.name.lower() == eq.right.name.lower():
                    for c in (eq.left, eq.right):
                        if c.table:
                            joined_on.setdefault(c.name.lower(), set()).add(c.table.lower())
        for col in select.find_all(exp.Column):
            if col.table or col.find_ancestor(exp.Select) is not select:
                continue
            owners = [a for a, t in aliases.items() if any(c["name"].lower() == col.name.lower() for c in schema.tables.get(t, {}).get("columns", []))]
            if len(owners) > 1 and set(owners) <= joined_on.get(col.name.lower(), set()):
                col.set("table", exp.to_identifier(owners[0]))
                changed = True
    return tree.sql(dialect=dialect or None) if changed else sql


_UNKNOWN_COL = re.compile(r"(?i)(?:unknown column:?\s*|column\s+')([A-Za-z_][\w.]*)")


_UNKNOWN_TABLE = re.compile(r"(?i)unknown table\(?s?\)?:?\s*([^\n.]+)")


def _unknown_table_hint(names: str, schema) -> str:
    """The model invented a table (rents, TN): name the real tables whose names abbreviate or resemble it (RNT_PMT for rents)."""
    import difflib
    from core.rag import abbrev
    hints = []
    tables = list(schema.tables)
    for raw in [n.strip().strip("'\"`[]") for n in names.split(",") if n.strip()][:2]:
        word = lexicon.singularize(raw.lower().split(".")[-1])
        toks = [w for w in re.split(r"[^a-z0-9]+", word) if w]

        def score(t):
            ttoks = [x for x in re.split(r"[^a-z0-9]+", t.lower()) if x]
            orth = max((abbrev.ortho(x, w) for x in ttoks for w in toks if len(w) >= 3 and x.isalpha() and w.isalpha()), default=0.0)
            return max(orth, difflib.SequenceMatcher(None, word, t.lower()).ratio())
        ranked = sorted(tables, key=score, reverse=True)
        ranked = [t for t in ranked if score(t) >= 0.6][:4]
        if ranked:
            hints.append(f"There is no table {raw}. Use one of the existing tables; closest by name: {', '.join(ranked)}.")
        else:
            hints.append(f"There is no table {raw}. Use only the tables listed in the context.")
    return " ".join(hints)


def repair_hints(error: str, sql: str, schema, relationships: list | None = None, dialect: str | None = None) -> str:
    """Concrete, schema-derived guidance for a repair: where an unknown column really is and how to join to it, or the closest
    existing column names. Small local models fix SQL from such facts far more often than from the bare error."""
    t = _UNKNOWN_TABLE.search(error or "")
    if t:
        return _unknown_table_hint(t.group(1), schema)
    if re.search(r"(?i)misuse of aggregate|aggregate functions? (?:are|is) not allowed|cannot (?:be )?nest|nested aggregate", error or ""):
        return ("An aggregate cannot contain another aggregate. Compute the inner aggregate per record in a subquery or CTE "
                "(for example SELECT id, SUM(x) AS paid FROM t GROUP BY id), join that result, and apply the outer aggregate or "
                "arithmetic to its column.")
    m = _UNKNOWN_COL.search(error or "")
    if not m:
        return ""
    name = m.group(1).split(".")[-1].lower()
    cols = {t: [c["name"] for c in info.get("columns", [])] for t, info in schema.tables.items()}
    lower_cols = {t.lower(): {c.lower() for c in cs} for t, cs in cols.items()}
    real_name = {t.lower(): t for t in cols}
    misplaced = []  # tables the SQL qualifies the column with although they do not have it (e.g. FN_LDG.mbr_id)
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
        used = {t.name.lower() for t in tree.find_all(exp.Table)}
        aliases = {(t.alias or t.name).lower(): t.name.lower() for t in tree.find_all(exp.Table)}
        for c in tree.find_all(exp.Column):
            t = aliases.get((c.table or "").lower())
            if c.name.lower() == name and t and name not in lower_cols.get(t, set()) and t not in misplaced:
                misplaced.append(t)
        # X.c = Y.d in a join where X has no column c: the SQL means to join X to Y. When exactly one chain of child-to-parent
        # lookups connects them, that chain is the join (2026-11-20: prj.cst_ref = acct_mst.cst_id where the customer is reached
        # through the site; the alternative through invoices repeats every job once per invoice).
        chains = []
        for j in tree.find_all(exp.Join):
            on = j.args.get("on")
            for eq in (on.find_all(exp.EQ) if on is not None else []):
                l, r = eq.this, eq.expression
                if not (isinstance(l, exp.Column) and isinstance(r, exp.Column)):
                    continue
                for bad, other in ((l, r), (r, l)):
                    bt, ot = aliases.get((bad.table or "").lower()), aliases.get((other.table or "").lower())
                    if (bad.name.lower() == name and bt and ot and bt != ot and name not in lower_cols.get(bt, set())
                            and other.name.lower() in lower_cols.get(ot, set())):
                        p = lookup_path(schema, relationships, bt, ot) or lookup_path(schema, relationships, ot, bt)
                        if p:
                            src = bt if lookup_path(schema, relationships, bt, ot) else ot
                            via = [t for t, _c in p[:-1]]
                            chains.append(f"Table {real_name.get(bt, bt)} has no column {name}. Connect {real_name.get(src, src)} and "
                                          f"{p[-1][0]}" + (f" through {', '.join(via)}" if via else "") + " (one matching record "
                                          "per step, so no rows are repeated), joining on " + " and ".join(c for _t, c in p) + ".")
        if chains:
            return " ".join(dict.fromkeys(chains))
    except Exception:  # noqa: BLE001
        used = set()
    edges = [tuple(r[:4]) for r in relationships or []]
    for t, info in schema.tables.items():
        edges += [(t, fk["column"], fk["ref_table"], fk["ref_column"]) for fk in info.get("foreign_keys", [])]
    owners = [t for t, cs in cols.items() if any(c.lower() == name for c in cs)]
    hints = []
    if misplaced and owners:
        _edges, adj = _relationship_graph(schema, relationships)
        targets = [o for o in owners if o.lower() in used] or owners
        for wrong in misplaced[:2]:
            for target in targets[:2]:
                path = _shortest_path(adj, wrong, target)
                if path and len(path) > 1:
                    hints.append(f"Table {real_name.get(wrong, wrong)} has no column {name}; it reaches {target} only through other "
                                 f"tables: JOIN along {', '.join(path)}.")
                    break
        if hints:
            return " ".join(hints)
    for owner in owners[:3]:
        if owner.lower() in used:
            hints.append(f"Column {name} is in table {owner}: qualify it as {owner}.{name}.")
            continue
        links = [e for e in edges if {e[0].lower(), e[2].lower()} & used and owner.lower() in (e[0].lower(), e[2].lower())]
        if links:
            a, ac, b, bc = links[0]
            hints.append(f"Column {name} is in table {owner}, not in {', '.join(sorted(used))}: JOIN {owner} ON {a}.{ac} = {b}.{bc}.")
        elif used:
            # the only table with that column is not linked to the query's tables: it may be an unrelated table that happens to
            # share the name (2026-11-20: grnt.decision invented; only the warranty table has 'decision'). The columns of the
            # queried tables and their direct neighbours are listed so the repair can pick the column the question means.
            near = {u for u in used}
            for a, _ac, b, _bc in edges:
                if a.lower() in used:
                    near.add(b.lower())
                if b.lower() in used:
                    near.add(a.lower())
            near.discard(owner.lower())
            avail = [f"{real_name.get(t, t)}.{c}" for t in sorted(near) if t in real_name for c in cols[real_name[t]]][:24]
            hints.append(f"Column {name} exists only in table {owner}, which is not joined to {', '.join(sorted(used))}. If {owner} "
                         f"is not what the question is about, use one of these columns instead: {', '.join(avail)}.")
        else:
            hints.append(f"Column {name} is in table {owner}.")
    if not owners:
        import difflib
        pool = [f"{t}.{c}" for t in cols if t.lower() in used for c in cols[t]]
        toks = set(re.findall(r"[a-z0-9]+", name))

        def score(p):
            ctoks = set(re.findall(r"[a-z0-9]+", p.rsplit(".", 1)[1].lower()))
            share = len(ctoks & toks) / max(1, len(ctoks))  # 'seg' for 'cust_seg' -> 1.0; 'cust_id' -> 0.5
            return (share, difflib.SequenceMatcher(None, name, p.rsplit(".", 1)[1].lower()).ratio())
        ranked = sorted((p for p in pool if score(p)[0] > 0 or score(p)[1] >= 0.6), key=score, reverse=True)
        if ranked:
            hints.append(f"There is no column {name}. Existing columns with similar names: {', '.join(ranked[:4])}.")
    return " ".join(hints)


@lru_cache(maxsize=4096)
def _variants(value: str) -> frozenset:
    v = value.strip().lower()
    toks = set(re.findall(r"[a-z0-9]+", v))
    for t in list(toks):
        toks.update(w.lower() for w in lexicon.expand_identifier(t))
    return frozenset(t for t in toks if len(t) >= 2)


# Lifecycle states that are written with different words in a question and in stored codes: "completed installations" is the
# stored status DONE, "cancelled orders" is VOID. General English equivalence (2026-11-20, from the fresh-database failure
# analysis: a correct sts = 'DONE' filter for "completed" was flagged as not asked for and removed by the repair).
_STATE_GROUPS = (
    frozenset({"done", "complete", "completed", "finished", "fulfilled", "closed"}),
    frozenset({"cancelled", "canceled", "cancel", "cancellation", "void", "voided", "aborted", "withdrawn"}),
    frozenset({"lost", "rejected", "declined", "refused", "denied", "failed", "unsuccessful"}),
    frozenset({"approved", "accepted", "granted"}),
    frozenset({"open", "opened", "pending", "outstanding", "unpaid", "unresolved", "awaiting"}),
    frozenset({"active", "current", "live", "enabled", "ongoing"}),
    frozenset({"inactive", "disabled", "dormant", "suspended", "expired", "lapsed", "terminated"}),
    frozenset({"paid", "settled"}),
    frozenset({"signed", "contracted", "confirmed"}),
    frozenset({"quoted", "quote", "proposed", "draft"}),
)


def _same_state(tokens, qwords) -> bool:
    q = set(qwords) | {lexicon.singularize(w) for w in qwords}
    return any(g & set(tokens) and g & q for g in _STATE_GROUPS)


_ABBREV_SKIP = {"a", "an", "as", "at", "by", "for", "in", "of", "on", "the", "to", "and", "or", "were", "was", "is", "are", "be"}


def _subsequence(code: str, text: str) -> bool:
    it = iter(text)
    return all(ch in it for ch in code)


def _abbreviates(value: str, question: str) -> bool:
    """E10 (2026-11-28): a stored code that abbreviates words of the question: its letters appear in order, starting at a word's
    first letter, within that word or up to three adjacent words joined (EML for 'email', DCL for 'declined', ECM for
    'e-commerce', CCN for 'call center', JOD for 'Jordanian dinar'). General abbreviation shape only; no database is known here.
    A two-letter code must start the word it abbreviates or give the initials of two adjacent words ('CF' for 'confirmed
    fraud'), so that it is not matched by any word that merely contains its two letters."""
    code = re.sub(r"[^a-z]", "", value.lower())
    if len(code) < 2:
        return False
    # short connecting words do not take part in an abbreviation ('CF' for 'confirmed as fraud')
    words = [w for w in re.findall(r"[a-z]+", question.lower()) if w not in _ABBREV_SKIP]
    for i, w in enumerate(words):
        if not w.startswith(code[0]):
            continue
        for span in (1, 2, 3):
            if i + span > len(words):
                break
            group = words[i:i + span]
            if len(code) == 2:
                if (span == 1 and w.startswith(code)) or (span == 2 and group[1].startswith(code[1])):
                    return True
                continue
            if _subsequence(code[1:], "".join(group)[1:]):
                return True
    return False


def _grounded(value: str, question: str) -> bool:
    v = str(value).strip().lower()
    if len(v) <= 1 or v.replace(".", "").isdigit() or v in question.lower():
        return True  # single-letter codes and numbers cannot be judged from wording
    qwords = [w for w in re.findall(r"[a-z0-9]+", question.lower()) if len(w) >= 3]
    if _same_state(_variants(v), qwords):
        return True
    for t in _variants(v):
        for w in qwords:
            if w.startswith(t) or (len(t) >= 4 and t.startswith(w)) or (len(t) >= 5 and w[:5] == t[:5]):
                return True
    if Config.SQL_GROUND_ABBREVIATIONS and _abbreviates(v, question):
        return True
    return False


_NOW_SQL = re.compile(r"(?i)'now'|\bcurrent_(?:date|timestamp|time)\b|\bnow\s*\(\s*\)|\bgetdate\s*\(")
_PRESENT_WORDS = re.compile(r"(?i)\b(today|now|current|currently|present|presently|so far|to date|as of|this (?:year|month|week|quarter)|"
                            r"(?:last|past|next) \d+|recent|recently|ago|overdue|outstanding|still|yet|age|aged|old|older|remaining|"
                            r"upcoming|expir\w*|since|until|active|open)\b")


_UNITS = {  # unit named in a question -> how column names abbreviate it (general conventions, no database is known here)
    "litre": {"l", "lt", "ltr", "ltrs", "litre", "litres", "liter", "liters"}, "kilogram": {"kg", "kgs", "kilo", "kilos"},
    "tonne": {"t", "tn", "tns", "ton", "tons", "tonne", "tonnes"}, "kilometre": {"km", "kms"}, "metre": {"m", "mtr", "mtrs"},
    "hour": {"h", "hr", "hrs", "hour", "hours"}, "minute": {"min", "mins", "minute", "minutes"}, "mile": {"mi", "mile", "miles"},
    "gram": {"g", "gr", "grm"}, "kwh": {"kwh"}, "second": {"s", "sec", "secs"}}
_UNIT_WORDS = re.compile(r"(?i)\b(litres?|liters?|kilograms?|kg|tonnes?|tons?|kilometres?|kilometers?|km|metres?|meters?|hours?|hrs?|"
                         r"minutes?|mins?|miles?|grams?|kwh|seconds?)\b")
_UNIT_OF_WORD = {"liter": "litre", "kg": "kilogram", "ton": "tonne", "kilometer": "kilometre", "km": "kilometre", "meter": "metre",
                 "hr": "hour", "min": "minute"}


def unit_scaling_findings(sql: str, question: str, dialect: str | None = None) -> list[str]:
    """A column whose name already states the unit the question asks for (cap_l for 'in litres', wt_kg for 'in kg'), multiplied or
    divided by a constant: the value is converted although it is already in that unit. Percentages (x 100) are not conversions."""
    asked = set()
    for w in _UNIT_WORDS.findall(question or ""):
        w = w.lower()
        base = w[:-1] if w.endswith("s") and w not in {"kms", "hrs", "mins"} else w
        asked.add(_UNIT_OF_WORD.get(base, _UNIT_OF_WORD.get(w, base)))
    asked = {u for u in asked if u in _UNITS}
    if not asked:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for op in list(tree.find_all(exp.Mul)) + list(tree.find_all(exp.Div)):
        sides = [op.left, op.right]
        lits = [s for s in sides if isinstance(s, exp.Literal) and not s.is_string]
        cols = [s if isinstance(s, exp.Column) else s.this for s in sides
                if isinstance(s, exp.Column) or (isinstance(s, exp.AggFunc) and isinstance(s.this, exp.Column))]
        if len(lits) != 1 or len(cols) != 1:
            continue
        try:
            factor = float(lits[0].this)
        except ValueError:
            continue
        if factor in (1.0, 100.0):
            continue
        toks = set(re.split(r"[_\W]+", cols[0].name.lower()))
        hit = next((u for u in asked if toks & _UNITS[u]), None)
        if hit and f"{cols[0].name}" not in " ".join(out):
            out.append(f"{cols[0].name} already holds {hit}s (its name says so) and the question asks for {hit}s: do not multiply "
                       f"or divide it by {lits[0].this}; use the column's values as they are.")
    return out[:2]


_HIERARCHY_Q = re.compile(r"(?i)\b(report(?:s|ing)? (?:to|directly to)|reportees?|direct reports?|subordinates?|(?:are )?managed by|"
                          r"supervised by|under (?:them|him|her|each)|(?:who|that) (?:they|he|she) (?:manage|supervise|lead)s?)\b")


def hierarchy_findings(sql: str, question: str, schema, relationships: list | None = None, dialect: str | None = None) -> list[str]:
    """'Which supervisors have at least 5 people reporting to them?': the people reporting to someone are rows of the same table whose
    self-reference (lead_emp -> emp_id) points at that person, so the count needs a self-join on that column. A query that never
    uses a self-reference the database has cannot answer it; the finding names the self-join."""
    if not _HIERARCHY_Q.search(question or ""):
        return []
    selfrefs = []
    for r in relationships or []:   # relationship dicts, or [child_table, child_column, parent_table, parent_column, ...] keys
        if isinstance(r, dict):
            r = (r.get("child_table"), r.get("child_column"), r.get("parent_table"), r.get("parent_column"))
        if isinstance(r, (list, tuple)) and len(r) >= 4 and r[0] and r[0] == r[2]:
            selfrefs.append((r[0], r[1], r[3]))
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            if fk.get("ref_table") == t:
                selfrefs.append((t, fk["column"], fk["ref_column"]))
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    used_tables = {t.name.lower() for t in tree.find_all(exp.Table)}
    used_cols = {c.name.lower() for c in tree.find_all(exp.Column)}
    for t, child, parent in selfrefs:
        if t and t.lower() in used_tables and child and child.lower() not in used_cols:
            return [f"The question counts who reports to whom: in {t}, {child} points at the {parent} of the person they report to. "
                    f"Use a self-join: FROM {t} AS boss JOIN {t} AS member ON member.{child} = boss.{parent}, then GROUP BY the boss "
                    f"and count the members."]
    return []


def _date_columns_near(sql: str, schema, relationships: list | None, dialect: str | None) -> list[str]:
    """Date-like columns of the tables the SQL reads and of the tables directly linked to them (with the link), so a repair can
    find the recorded date the question means (a payment date kept in a receipts table that references the invoice)."""
    try:
        used = {t.name.lower() for t in sqlglot.parse_one(sql, read=dialect or None).find_all(exp.Table)}
    except Exception:  # noqa: BLE001
        return []
    names = {t.lower(): t for t in schema.tables}

    def dates(t):
        info = schema.tables.get(names.get(t, t)) or {}
        return [c["name"] for c in info.get("columns", []) if re.search(r"(?i)date|time|\bdt\b|_dt$|_on$|_at$|^dt_|day", c["name"])
                or re.search(r"(?i)date|time", str(c.get("type", "")))]
    out = [f"{names.get(t, t)}.{c}" for t in sorted(used) for c in dates(t)]
    for r in relationships or []:
        if not isinstance(r, dict):
            continue
        a, b = str(r.get("child_table", "")).lower(), str(r.get("parent_table", "")).lower()
        for near, far in ((a, b), (b, a)):
            if far in used and near not in used and near in names:
                out += [f"{names[near]}.{c} (linked: {r['child_table']}.{r['child_column']} -> {r['parent_table']}.{r['parent_column']})"
                        for c in dates(near)]
    return list(dict.fromkeys(out))[:10]


_NEVER_Q = re.compile(r"(?i)\b(never|not (?:even )?once|without (?:any|a single|ever)|have not (?:yet )?(?:had|made|received|placed|"
                      r"bought|ordered)|has not (?:yet )?(?:had|made|received|placed|bought|ordered)|no (?:\w+ )?(?:ever|at all))\b")


def never_findings(sql: str, question: str, dialect: str | None = None) -> list[str]:
    """'How many members have never received a payment?': the answer is the entities with NO matching record, which needs an anti-join
    (NOT EXISTS / NOT IN / LEFT JOIN ... IS NULL / EXCEPT) against the full list of those entities. A filter on the records that
    exist (pd_on IS NULL, contam = 'N') counts something else."""
    if not _NEVER_Q.search(question or ""):
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    if any(isinstance(n, exp.Exists) and isinstance(n.parent, exp.Not) for n in tree.find_all(exp.Exists)):
        return []
    if any(isinstance(n, exp.In) and isinstance(n.parent, exp.Not) for n in tree.find_all(exp.In)):
        return []
    if tree.find(exp.Except):
        return []
    for j in tree.find_all(exp.Join):
        if (j.args.get("side") or "").upper() == "LEFT" and any(isinstance(n.this, exp.Column) for n in tree.find_all(exp.Is)):
            return []
    if re.search(r"(?i)\bHAVING\s+(?:SUM|COUNT)\s*\([^)]*\)\s*=\s*0\b", sql or ""):
        return []
    return ["The question asks for those that NEVER had something: take the full list of those entities and keep the ones with no "
            "matching record (NOT EXISTS, NOT IN, or LEFT JOIN ... WHERE <matching key> IS NULL). A filter on the records that do "
            "exist does not find them."]


def current_date_findings(sql: str, question: str, schema=None, relationships: list | None = None,
                          dialect: str | None = None) -> list[str]:
    """SQL that compares with the current date ('now', CURRENT_DATE, or today's date written out) for a question that does not refer
    to the present: the answer then depends on the day it is asked. 'Paid only after their due date' compares two recorded dates,
    not a date with today. The finding lists the recorded date columns nearby (the payment date may be in a linked table)."""
    import datetime
    today = datetime.date.today().isoformat()
    uses_today = bool(_NOW_SQL.search(sql or "")) or today in (sql or "")
    if not uses_today or _PRESENT_WORDS.search(question or ""):
        return []
    near = _date_columns_near(sql, schema, relationships, dialect) if schema is not None else []
    return ["The SQL compares with the current date, but the question does not refer to the present: compare the recorded dates the "
            "question names (for example the date something happened against its due or start date) instead of today."
            + (f" Recorded date columns here: {'; '.join(near)}." if near else "")]


def ungrounded_findings(sql: str, question: str, dialect: str | None = None) -> list[str]:
    if not question:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    findings, dates = [], []
    for where in list(tree.find_all(exp.Where)) + list(tree.find_all(exp.Having)):
        for node in where.find_all(exp.EQ, exp.In):
            col = node.this if isinstance(node, exp.In) else (node.left if isinstance(node.left, exp.Column) else node.right)
            if not isinstance(col, exp.Column):
                continue
            values = (node.expressions if isinstance(node, exp.In) else [node.right if col is node.left else node.left])
            for lit in values:
                if isinstance(lit, exp.Literal) and lit.is_string:
                    if _DATE_LIT.match(lit.this):
                        dates.append(lit.this)
                    elif not _grounded(lit.this, question):
                        findings.append(f"The filter {col.sql()} = '{lit.this}' is not asked for in the question. Do not add "
                                        "conditions the question does not state; filter only on values the question mentions.")
        for node in where.find_all(exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
            for lit in node.find_all(exp.Literal):
                if lit.is_string and _DATE_LIT.match(lit.this):
                    dates.append(lit.this)
    if dates and _CALENDAR_PART.search(question) and not _EXPLICIT_PERIOD.search(question):
        # "later than the 3rd day of the month" names a calendar PART of every date, not one calendar date (2026-11-20: answered
        # with rd_dt > '2026-11-03', a date built from today's month)
        part = _CALENDAR_PART.search(question).group(2).lower()
        fmt = {"month": "%d", "week": "%w", "year": "%j"}[part]
        findings.append(f"The question asks about the day of the {part} of each date, not about one calendar date, but the SQL "
                        f"compares with {', '.join(sorted(set(dates))[:2])}. Compare the day number instead, e.g. "
                        f"CAST(strftime('{fmt}', <date column>) AS INTEGER).")
    elif dates and not _TIME_CUES.search(question):
        findings.append(f"The question names no date or period, but the SQL restricts dates ({', '.join(sorted(set(dates))[:3])}). "
                        "Do not invent a date range; use all rows unless the question asks for a period.")
    return findings[:3]


def degenerate_count_findings(sql: str, dialect: str | None = None) -> list[str]:
    """COUNT(DISTINCT x) inside a query grouped by x is 1 in every group, so the query lists groups instead of counting them
    (e.g. "how many titles have more than 2 holds" answered with one row per title). Certain, so it is always checked."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    findings = []
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        if not group:
            continue
        keys = {(c.table or "").lower() + "." + c.name.lower() for c in group.find_all(exp.Column)}
        names = {k.split(".", 1)[1] for k in keys}
        for cnt in select.find_all(exp.Count):
            if cnt.find_ancestor(exp.Select) is not select or not isinstance(cnt.this, exp.Distinct):
                continue
            cols = list(cnt.this.find_all(exp.Column))
            def grouped(c):  # same column as a GROUP BY key (an unqualified side matches by name)
                n, t = c.name.lower(), (c.table or "").lower()
                return n in names and (not t or f"{t}.{n}" in keys or f".{n}" in keys)
            if cols and all(grouped(c) for c in cols):
                findings.append(f"{cnt.sql()} is always 1 because the query is grouped by the same column, so it lists groups instead "
                                "of counting them. To count the groups that pass the condition, wrap the grouped query: "
                                "SELECT COUNT(*) FROM (SELECT ... GROUP BY ... HAVING ...) AS g.")
    return findings[:1]


_COUNT_MARKERS = {"n", "cnt", "count", "num", "nbr", "no", "qty", "quantity"}
_TOTAL_CUE = re.compile(r"(?i)\b(total|sum|overall)\b")


def aggregation_choice_findings(sql: str, question: str, schema, dialect: str | None = None) -> list[str]:
    """"Total visitors per floor" answered with COUNT(*) although a queried table stores the number of visitors per row (vis_n,
    att_cnt): counting rows is then not the asked total. Flagged only when the question asks for a total, the query counts rows
    and sums nothing, and a numeric count column of a queried table is named after a word of the question. Heuristic, so it is a
    soft finding (one repair round, the first SQL is kept if the repair fails)."""
    if not question or not _TOTAL_CUE.search(question):
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    if not tree.find(exp.Count) or tree.find(exp.Sum):
        return []
    qwords = [w for w in re.findall(r"[a-z]+", question.lower()) if len(w) >= 3]
    real = {t.lower(): t for t in schema.tables}
    used = [real[t.name.lower()] for t in tree.find_all(exp.Table) if t.name.lower() in real]
    for t in dict.fromkeys(used):
        for c in schema.tables[t].get("columns", []):
            typ = str(c.get("type", "")).upper()
            if not any(k in typ for k in ("INT", "NUM", "DEC", "REAL", "FLOAT", "DOUBLE")):
                continue
            toks = [x for x in re.split(r"[^a-z0-9]+", c["name"].lower()) if x]
            if not (set(toks) & _COUNT_MARKERS) or len(toks) < 2:
                continue
            nouns = [x for x in toks if x not in _COUNT_MARKERS and len(x) >= 3]
            if any(w.startswith(n) or n.startswith(w) for n in nouns for w in qwords):
                return [f"The question asks for a total, but the query counts rows. {t}.{c['name']} holds a count per row; if the "
                        f"question means that quantity, the total is SUM({t}.{c['name']}), not COUNT(*)."]
    return []


_AGG_CUE = re.compile(r"(?i)\b(total|sum|average|avg|mean|how many|number of|count of)\b")


def missing_aggregation_findings(sql: str, question: str, dialect: str | None = None) -> list[str]:
    """A question that asks for a total, an average or a count answered by a query with no aggregate at all (e.g. "Total roaming
    charges by visited network" -> SELECT roam_chg, vplmn FROM ...): the rows are listed instead of being added up. Soft finding."""
    if not question or not _AGG_CUE.search(question):
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    if tree.find(exp.AggFunc):
        return []
    cue = _AGG_CUE.search(question).group(1).lower()
    return [f"The question asks for '{cue}', but the query has no aggregate (SUM, COUNT, AVG): it lists rows instead of computing "
            "the requested figure. Aggregate the measure and GROUP BY the dimension the question names."]


_DISTINCT_CUE = re.compile(r"(?i)\bhow many (different|distinct|unique)\b|\bnumber of (different|distinct|unique)\b")


def distinct_count_findings(sql: str, question: str, dialect: str | None = None) -> list[str]:
    """"How many different objects were loaned ..." answered with COUNT(*) or COUNT(col) counts the loans, not the objects. Flagged
    when the question asks for different/distinct/unique things and no COUNT in the query is DISTINCT (or a GROUP BY subquery).
    Soft finding."""
    if not question or not _DISTINCT_CUE.search(question):
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    counts = list(tree.find_all(exp.Count))
    if not counts or any(isinstance(c.this, exp.Distinct) for c in counts) or tree.find(exp.Subquery):
        return []
    return ["The question asks how many DIFFERENT items there are, but the query counts rows; use COUNT(DISTINCT <the item's id>) "
            "so an item that appears in several rows is counted once."]


def rewrite_degenerate_count(sql: str, dialect: str | None = None) -> str:
    """SELECT COUNT(DISTINCT x) FROM ... [WHERE ...] GROUP BY x [HAVING ...] can only mean "how many x pass the condition": every
    group yields 1, so the literal result is never the intended answer. Rewritten to count the groups:
    SELECT COUNT(*) FROM (SELECT x FROM ... GROUP BY x HAVING ...) AS g. Anything else is returned unchanged."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or len(tree.expressions) != 1 or not tree.args.get("group"):
        return sql
    proj = tree.expressions[0]
    cnt = proj.this if isinstance(proj, exp.Alias) else proj
    if not (isinstance(cnt, exp.Count) and isinstance(cnt.this, exp.Distinct)) or not degenerate_count_findings(sql, dialect):
        return sql
    keys = list(tree.args["group"].expressions)
    inner = tree.copy()
    inner.set("expressions", [k.copy() for k in keys])
    limit = inner.args.get("limit")
    inner.set("limit", None)
    inner.set("order", None)
    outer = exp.select(exp.Count(this=exp.Star()).as_(proj.alias or "count")).from_(inner.subquery("g"))
    if limit is not None:
        outer.set("limit", limit)
    return outer.sql(dialect=dialect or None)


def rewrite_scalar_fanout(sql: str, schema, dialect: str | None = None) -> str:
    """Deterministic repair of a fan-out in a query WITHOUT grouping: SELECT SUM(a.x), SUM(b.y) FROM a JOIN b ON ... adds every a-row
    once per matching b-row. When every output column is one aggregate over the columns of a single table, and every WHERE condition
    refers to a single table, each aggregate is computed over its own table as a scalar subquery (pre-aggregation):
    SELECT (SELECT SUM(x) FROM a), (SELECT SUM(y) FROM b). Anything else is returned unchanged (and left to the repair loop)."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or tree.args.get("group") or tree.args.get("having") or tree.find(exp.Subquery):
        return sql
    tables = {(t.alias or t.name).lower(): t for t in tree.find_all(exp.Table)}
    if len(tables) < 2:
        return sql
    real = {t.lower(): t for t in schema.tables}
    owner_cache: dict = {}

    def owner(col: exp.Column) -> str | None:
        if col.table:
            return col.table.lower() if col.table.lower() in tables else None
        key = col.name.lower()
        if key not in owner_cache:
            hits = [a for a, t in tables.items()
                    if any(c["name"].lower() == key for c in schema.tables.get(real.get(t.name.lower(), ""), {}).get("columns", []))]
            owner_cache[key] = hits[0] if len(hits) == 1 else None
        return owner_cache[key]

    # RC-21 (RC-20 full run, 2026-11-26): a joined table that carries no aggregate restricts the rows (an inner join and its WHERE
    # conditions: 'balance of DELINQUENT accounts'). Splitting into per-table scalar subqueries dropped that restriction and returned
    # the overall total (3 wrong answers). With one aggregated table that has a single-column key, the restriction is kept as a
    # semi-join on that key (each row counted once, still restricted); otherwise the query is left to the repair loop.
    agg_owners = set()
    for proj in tree.expressions:
        agg = proj.this if isinstance(proj, exp.Alias) else proj
        if not isinstance(agg, exp.AggFunc):
            return sql
        owners = {owner(c) for c in agg.find_all(exp.Column)}
        if len(owners) != 1 or None in owners:
            return sql
        agg_owners |= owners
    if set(tables) - agg_owners:
        if len(agg_owners) != 1:
            return sql
        alias = next(iter(agg_owners))
        t = tables[alias]
        info = schema.tables.get(real.get(t.name.lower(), ""), {})
        pk = info.get("primary_key") or []
        if len(pk) != 1:
            return sql
        where = tree.args.get("where")
        if where is not None:
            for p in (list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]):
                owners = {owner(c) for c in p.find_all(exp.Column)}
                if len(owners) != 1 or None in owners:
                    return sql     # a condition across tables: left to the repair loop, as before
        inner = tree.copy()
        inner.set("expressions", [exp.column(pk[0], table=alias)])
        inner.set("limit", None)
        inner.set("order", None)
        exprs = []
        for proj in tree.expressions:
            p2 = proj.copy()
            for c in p2.find_all(exp.Column):
                c.set("table", None)
            exprs.append(p2)
        out = exp.select(*exprs).from_(exp.to_table(t.name)).where(exp.In(this=exp.column(pk[0]), query=inner.subquery()))
        if tree.args.get("limit") is not None:
            out.set("limit", tree.args["limit"].copy())
        return out.sql(dialect=dialect or None)

    conds: dict = {}
    where = tree.args.get("where")
    if where is not None:
        parts = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
        for p in parts:
            owners = {owner(c) for c in p.find_all(exp.Column)}
            if len(owners) != 1 or None in owners:
                return sql
            conds.setdefault(owners.pop(), []).append(p)
    new_exprs = []
    for proj in tree.expressions:
        agg = proj.this if isinstance(proj, exp.Alias) else proj
        if not isinstance(agg, exp.AggFunc):
            return sql
        owners = {owner(c) for c in agg.find_all(exp.Column)}
        if len(owners) != 1 or None in owners:
            return sql
        alias = owners.pop()
        t = tables[alias]
        inner = agg.copy()
        for c in inner.find_all(exp.Column):
            c.set("table", None)
        sub = exp.select(inner).from_(exp.to_table(t.name))
        for cond in conds.get(alias, []):
            cc = cond.copy()
            for c in cc.find_all(exp.Column):
                c.set("table", None)
            sub = sub.where(cc)
        name = proj.alias if isinstance(proj, exp.Alias) else agg.sql(dialect=dialect or None)
        new_exprs.append(exp.alias_(exp.Subquery(this=sub), name, quoted=not isinstance(proj, exp.Alias)))
    out = exp.select(*new_exprs)
    if tree.args.get("limit") is not None:
        out.set("limit", tree.args["limit"].copy())
    return out.sql(dialect=dialect or None)


_DIM_PHRASE = re.compile(r"(?i)\b(?:by|per|for each|each)\s+([a-z][a-z ]{0,48}?)(?=\s+(?:with|in|for|where|that|who|which|from|over|"
                         r"during|between|since|before|after|whose|are|is|were|was|have|has|had)\b|[?,.;]|$)")
_DIM_STOP = {"the", "a", "an", "their", "its", "each", "every", "all", "month", "months", "monthly", "year", "years", "yearly", "day",
             "days", "daily", "week", "weeks", "weekly", "quarter", "quarters", "quarterly", "date", "time", "total", "number",
             "last", "next", "this", "previous", "current", "past", "ago"}
_RANK_CUE = re.compile(r"(?i)\b(top|highest|largest|biggest|lowest|smallest|most|least|best|worst|rank|ranked|ranking|sort|sorted|order|ordered)\b")
_MEASURE_HEADS = {"amount", "amounts", "total", "totals", "value", "values", "revenue", "sales", "cost", "costs", "price", "prices",
                  "spend", "spending", "quantity", "quantities", "count", "sum", "average", "size", "balance", "balances", "profit"}
# Verbs that end an "each X ..." phrase ("each branch hold", "each customer book", "each team play").
_DIM_VERBS = {"hold", "holds", "book", "booked", "play", "played", "make", "made", "have", "has", "had", "get", "got", "own", "owns",
              "use", "used", "sell", "sold", "buy", "bought", "place", "placed", "take", "took", "receive", "received", "contain",
              "contains", "do", "does", "did", "spend", "spent", "earn", "earned", "pay", "paid", "generate", "generated", "process",
              "processed", "handle", "handled", "serve", "served", "carry", "carried", "register", "registered", "sign", "signed",
              "issue", "issued", "open", "opened", "close", "closed", "run", "ran", "log", "logged", "record", "recorded", "attend",
              "attended", "win", "won", "score", "scored", "visit", "visited", "need", "needs", "owe", "owes", "show", "shows",
              "perform", "performed", "complete", "completed", "submit", "submitted", "ship", "shipped", "send", "sent"}


def _word_matches_token(word: str, token: str) -> bool:
    from core.rag import abbrev
    word, token = word.lower(), token.lower()
    if not token or not word:
        return False
    if token == word or lexicon.singularize(word) == token:
        return True
    if word in {w.lower() for w in lexicon.expand_identifier(token)} or lexicon.singularize(word) in {
            lexicon.singularize(w.lower()) for w in lexicon.expand_identifier(token)}:
        return True
    return len(token) >= 3 and abbrev.ortho(token, lexicon.singularize(word)) >= 0.75


def dimension_phrases(question: str) -> list[list[str]]:
    """The grouping dimensions a question names: "by branch and currency" -> [['branch'], ['currency']],
    "by GL account type" -> [['gl', 'account', 'type']]. Time words (monthly, per month) are not dimensions here."""
    out = []
    for m in _DIM_PHRASE.finditer(question or ""):
        before = (question or "")[:m.start()].lower()
        if _RANK_CUE.search(before):  # "top customers by amount", "rank products by revenue": a ranking criterion, not a group
            continue
        for part in re.split(r"\s+and\s+|\s+or\s+", m.group(1).strip()):
            words = []
            for w in re.findall(r"[a-z]+", part.lower()):
                if w in _DIM_VERBS:
                    break
                if w not in _DIM_STOP and len(w) >= 2:
                    words.append(w)
            if words and words[-1] not in _MEASURE_HEADS:  # "by amount", "by total revenue": a measure, not a dimension
                out.append(words)
    return out


def grouping_findings(sql: str, question: str, schema, dialect: str | None = None) -> list[str]:
    """Grouping grounded in the question. For each dimension the question names ("by X", "per X", "for each X"):
      wrong column    a column of a queried table matches the dimension's head noun ('type' -> gl_typ) but the query groups that
                      table by another column (gl_name) and not by the matching one;
      missing         the query has a GROUP BY, the dimension matches a column or table of the database, and nothing grouped
                      matches it (neither a grouped column nor the table a grouped column belongs to).
    Heuristic, so a soft finding (one repair round; the first SQL is kept if the repair fails)."""
    dims = dimension_phrases(question)
    if not dims:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None or not select.args.get("group"):
        return []
    real = {t.lower(): t for t in schema.tables}
    aliases = {(t.alias or t.name).lower(): real.get(t.name.lower()) for t in tree.find_all(exp.Table)}
    used = [t for t in dict.fromkeys(aliases.values()) if t]
    cols_of = {t: [c["name"] for c in schema.tables[t].get("columns", [])] for t in used}

    def col_owner(c: exp.Column) -> str | None:
        if c.table:
            return aliases.get(c.table.lower())
        hits = [t for t in used if any(n.lower() == c.name.lower() for n in cols_of[t])]
        return hits[0] if len(hits) == 1 else None

    grouped = []  # (table, column)
    for g in select.args["group"].expressions:
        for c in g.find_all(exp.Column):
            grouped.append((col_owner(c), c.name))

    def toks(name: str) -> list[str]:
        return [x for x in re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower()) if x]

    def matches(words: list[str], name: str) -> bool:
        return any(_word_matches_token(w, t) for w in words for t in toks(name))

    measured = set()  # tables whose columns are aggregated: "average days out per injury" means per row of INJ_REC, not a group
    for agg in select.find_all(exp.AggFunc):
        for c in agg.find_all(exp.Column):
            if col_owner(c):
                measured.add(col_owner(c))
    findings = []
    for words in dims:
        head = words[-1:]
        grouped_hit = any(matches(head, col) or (t and matches(head, t)) for t, col in grouped)
        if grouped_hit or any(matches(head, t) for t in measured):
            continue
        # wrong column: a non-grouped column of a queried table names the head noun
        cands = [(t, c) for t in used for c in cols_of[t] if matches(head, c) and (t, c) not in grouped]
        same_table = [(t, c) for t, c in cands if any(gt == t for gt, _ in grouped)]
        if same_table:
            t, c = same_table[0]
            other = next(col for gt, col in grouped if gt == t)
            findings.append(f"The question groups by '{' '.join(words)}': {t}.{c} matches it, but the query does not group by it "
                            f"(it groups {t} by {other}). Add {t}.{c} to the SELECT list and GROUP BY, or use it instead of {other} if "
                            f"{other} is not asked for.")
            continue
        anywhere = cands or [(t, None) for t in schema.tables if matches(head, t)] or \
            [(t, c["name"]) for t, info in schema.tables.items() for c in info.get("columns", []) if matches(head, c["name"])][:3]
        if anywhere:
            where = ", ".join(sorted({f"{t}.{c}" if c else t for t, c in anywhere})[:3])
            findings.append(f"The question asks for results by '{' '.join(words)}', but the query does not group by it "
                            f"(candidates: {where}). Add it to the SELECT list and GROUP BY.")
    return findings[:2]


def requalify_misplaced_columns(sql: str, schema, dialect: str | None = None) -> str:
    """T2.A11 where T2 is client but A11 belongs to district (also in the query): a qualified column that its table does not have,
    and that exactly ONE other table of the same SELECT has, is re-qualified with that table's alias. Valid columns are never
    changed, and an ambiguous or absent owner leaves the SQL as it is (for validation and repair)."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    real = {t.lower(): t for t in schema.tables}
    cols = {t.lower(): {c["name"].lower() for c in info.get("columns", [])} for t, info in schema.tables.items()}
    changed = False
    for select in tree.find_all(exp.Select):
        scope = {}
        for t in select.find_all(exp.Table):
            if t.find_ancestor(exp.Select) is select and t.name.lower() in real:
                scope[(t.alias or t.name).lower()] = t.name.lower()
        if len(scope) < 2:
            continue
        for c in select.find_all(exp.Column):
            if c.find_ancestor(exp.Select) is not select or not c.table:
                continue
            # a column compared with another column (a join condition) names a MISSING table when its own table lacks it:
            # re-qualifying would turn the detectable error into a self-join tautology, so such columns are left alone
            eq = c.find_ancestor(exp.EQ)
            if eq is not None and isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                continue
            if c.find_ancestor(exp.Join) is not None:
                continue
            owner = scope.get(c.table.lower())
            name = c.name.lower()
            if owner is None or name in cols.get(owner, set()):
                continue
            others = [a for a, t in scope.items() if name in cols.get(t, set())]
            if len(others) == 1:
                c.set("table", exp.to_identifier(others[0]))
                changed = True
    if not changed:
        return sql
    for eq in tree.find_all(exp.EQ):  # never produce a self-comparison
        if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column) and                 (eq.left.table or "").lower() == (eq.right.table or "").lower() and eq.left.name.lower() == eq.right.name.lower():
            return sql
    return tree.sql(dialect=dialect or None)


def fix_integer_division(sql: str, dialect: str | None = None) -> str:
    """COUNT(...) / COUNT(...) (or SUM / COUNT) truncates to an integer in SQLite and PostgreSQL, so a ratio of 0.066 becomes 0.
    When both sides of a division contain an aggregate and neither side is already non-integer (a CAST to a real type or a decimal
    literal), the numerator is cast to REAL. MySQL / MariaDB divide as decimals and are left unchanged."""
    if (dialect or "sqlite").lower() in ("mysql", "mariadb"):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql

    def has_agg(node) -> bool:
        return isinstance(node, exp.AggFunc) or node.find(exp.AggFunc) is not None

    def non_integer(node) -> bool:
        for c in [node, *node.find_all(exp.Cast, exp.Literal)]:
            if isinstance(c, exp.Cast) and str(c.args.get("to")).upper() in ("REAL", "FLOAT", "DOUBLE", "DOUBLE PRECISION", "NUMERIC", "DECIMAL"):
                return True
            if isinstance(c, exp.Literal) and not c.is_string and "." in str(c.this):
                return True
        return False
    changed = False
    for div in list(tree.find_all(exp.Div)):
        left, right = div.left, div.right
        if has_agg(left) and has_agg(right) and not non_integer(left) and not non_integer(right):
            div.set("this", exp.Cast(this=left.copy(), to=exp.DataType.build("REAL")))
            changed = True
    return tree.sql(dialect=dialect or None) if changed else sql


def wrap_compound_arms(sql: str, dialect: str | None = None) -> str:
    """`SELECT .. ORDER BY a LIMIT 10 UNION ALL SELECT .. ORDER BY a DESC LIMIT 10` is rejected by SQLite / PostgreSQL / SQL Server
    (ORDER BY and LIMIT belong to the whole compound statement). When an arm before the last has its own ORDER BY / LIMIT, the
    intent is per arm, so the trailing ORDER BY / LIMIT is given back to the last arm and every arm that orders or limits is wrapped
    as `SELECT * FROM (<arm>) AS _armN`, which every engine accepts and which keeps each arm's own top-N."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    setops = (exp.Union, exp.Intersect, exp.Except)
    if not isinstance(tree, setops):
        return sql

    def arms(node) -> list:
        if isinstance(node, setops) and not node.args.get("order") and not node.args.get("limit"):
            return arms(node.this) + arms(node.expression)
        return [node]
    left_arms = arms(tree.this)
    # parenthesised arms ('(SELECT .. LIMIT 10) UNION ALL (SELECT .. LIMIT 10)') are a syntax error in SQLite: each becomes
    # SELECT * FROM (<arm>) AS _parN, which keeps its own ORDER BY / LIMIT and is accepted by every engine
    parens = [a for a in left_arms + [tree.expression] if isinstance(a, exp.Subquery) and isinstance(a.this, exp.Select)]
    if parens:
        for i, arm in enumerate(parens, 1):
            arm.replace(exp.select("*").from_(exp.Subquery(this=arm.this.copy(),
                                                            alias=exp.TableAlias(this=exp.to_identifier(f"_par{i}")))))
        return wrap_compound_arms(tree.sql(dialect=dialect or None), dialect)
    if not any(isinstance(a, exp.Select) and (a.args.get("order") or a.args.get("limit")) for a in left_arms):
        return sql
    last = tree.expression
    if isinstance(last, exp.Select):
        for k in ("order", "limit"):
            if tree.args.get(k) is not None and last.args.get(k) is None:
                last.set(k, tree.args[k].copy())
                tree.set(k, None)
    n = 0
    for arm in left_arms + [last]:
        if isinstance(arm, exp.Select) and (arm.args.get("order") or arm.args.get("limit")):
            n += 1
            wrapped = exp.select("*").from_(exp.Subquery(this=arm.copy(), alias=exp.TableAlias(this=exp.to_identifier(f"_arm{n}"))))
            arm.replace(wrapped)
    return tree.sql(dialect=dialect or None)


_ATTR_REQ = re.compile(r"(?i)\b([a-z]+(?:\s+[a-z]+)?)\s+(names?|titles?)\b")
_LABEL_WORDS = {"name", "title", "label", "description", "desc", "caption"}


def _singular_words(name: str) -> list:
    from core.rag import lexicon
    return [lexicon.singularize(w) for w in lexicon.split_words(name) if w]


def requested_entity_findings(sql: str, question: str, schema, dialect: str | None = None) -> list[str]:
    """The question asks for "<entity> name / title" ("each track with its album title, artist name and genre name") of an entity
    that is a table of the database (Artist), but the query never reads that table, so the requested attribute is missing from the
    answer. Only exact table-name matches count (an opaque schema never triggers it). Heuristic, so a soft finding."""
    used = {t.lower() for t in referenced_tables(sql, schema, dialect)}
    if not used:
        return []
    by_words = {}
    for t in schema.tables:
        ws = tuple(_singular_words(t.split(".")[-1]))
        if ws:
            by_words.setdefault(ws, []).append(t)
    out = []
    for m in _ATTR_REQ.finditer(question or ""):
        words = [w for w in _singular_words(m.group(1)) if w not in ("the", "its", "their", "his", "her", "with", "and", "of")]
        for n in (2, 1):
            key = tuple(words[-n:]) if len(words) >= n else None
            tables = by_words.get(key) if key else None
            if tables:
                if not any(t.lower() in used for t in tables):
                    out.append(f"The question asks for the {' '.join(key)} {m.group(2).lower()}, but the query does not read "
                               f"{tables[0]}; join {tables[0]} through its relationship and return its {m.group(2).lower().rstrip('s')}.")
                break
    return list(dict.fromkeys(out))[:3]


def requested_entity_certain_findings(sql: str, question: str, schema, dialect: str | None = None) -> list[str]:
    """The certain subset of requested_entity_findings, checked on EVERY attempt (core/text_to_sql.py raises a CertainFinding, so an
    answer without the requested attribute is never presented as complete). Certain only when:
      * the question asks for "<entity> name / title" and <entity> is exactly the name of a table X that the query never reads;
      * X has a column that holds that attribute (a name / title / label column), so the answer is available;
      * no table the query reads has its own copy of it (a column naming both the entity and the attribute, e.g. artist_name in a
        denormalised table) - then the query may already answer it without X."""
    found = requested_entity_findings(sql, question, schema, dialect)
    if not found:
        return []
    used = {t.lower() for t in referenced_tables(sql, schema, dialect)}
    lower = {t.lower(): t for t in schema.tables}
    out = []
    for f in found:
        m = re.match(r"The question asks for the (.+?) (names?|titles?), but the query does not read (.+?); join", f)
        if not m:
            continue
        ent, table = m.group(1).split(), m.group(3)
        info = schema.tables.get(table) or schema.tables.get(lower.get(table.lower(), ""), {})
        cols = [c["name"] for c in (info or {}).get("columns", [])]
        if not any(set(_singular_words(c)) & _LABEL_WORDS for c in cols):
            continue
        copy = False
        for u in used:
            for c in (schema.tables.get(lower.get(u, u)) or {}).get("columns", []):
                ws = set(_singular_words(c["name"]))
                if set(ent) <= ws and ws & _LABEL_WORDS:
                    copy = True
        if not copy:
            out.append(f)
    return out


def label_grouping_findings(sql: str, schema, engine=None, dialect: str | None = None) -> list[str]:
    """GROUP BY a name / title column of a table that has its own key, without the key: different records that share a name
    (two tracks called 'Untitled') are merged into one group, so their counts and totals are added together. Reported only when the
    name really repeats in the table (checked on the data). Heuristic, so a soft finding."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        if not group:
            continue
        real = {t.lower(): t for t in schema.tables}
        aliases = {a: real.get(str(t).lower()) for a, t in _scope_tables(select).items()}
        grouped = [c for g in group.expressions for c in g.find_all(exp.Column)]
        for c in grouped:
            owners = {t for t in aliases.values() if t}
            table = aliases.get((c.table or "").lower()) if c.table else (next(iter(owners)) if len(owners) == 1 else None)
            info = schema.tables.get(table) if table else None
            if not info or not set(_singular_words(c.name)) & _LABEL_WORDS:
                continue
            pk = [p.lower() for p in info.get("primary_key") or []]
            if len(pk) != 1 or pk[0] == c.name.lower():
                continue
            if any(g.name.lower() == pk[0] and (not g.table or aliases.get(g.table.lower()) == table) for g in grouped):
                continue
            if engine is not None:
                try:
                    from core import db_connector, query_executor
                    q = (f"SELECT COUNT({db_connector.quote_ident(engine, c.name)}) AS n, COUNT(DISTINCT {db_connector.quote_ident(engine, c.name)})"
                         f" AS d FROM {db_connector.quote_ident(engine, table)}")
                    r = query_executor.execute_query(engine, q, 5, 1)["rows"][0]
                    if int(r["n"]) == int(r["d"]):
                        continue
                except Exception:  # noqa: BLE001 - unknown: say nothing
                    continue
            out.append(f"The query groups by {table}.{c.name}, which is not unique: different {table} records with the same "
                       f"{c.name} are merged and their figures added together. Group by {table}.{info['primary_key'][0]} as well "
                       f"(and still show {c.name}).")
    return list(dict.fromkeys(out))[:2]


_FIRST_N = re.compile(r"(?i)\b(first|earliest|oldest)\s+(\d+|ten|five|twenty|hundred)\b")


_HOW_MANY = re.compile(r"(?i)^\s*(?:for|in|on|at|from)?\s*how many\b")
_BREAKDOWN = re.compile(r"(?i)\b(each|per|every|by|broken down|breakdown|list|show|which|respectively|separately|group(?:ed)?)\b")
_WHICH_TOP = re.compile(r"(?i)^\s*(?:which|what|who)\b")
_SUPERLATIVE = re.compile(r"(?i)\b(most|highest|largest|biggest|greatest|lowest|smallest|least|fewest|maximum|minimum)\b")
_SEVERAL = re.compile(r"(?i)\b(tie|ties|tied|all of them|top|first|last|\d+|two|three|four|five|six|seven|eight|nine|ten|several)\b")


def count_grouped_rows(sql: str, question: str, dialect: str | None = None) -> str:
    """RC-24 (RC-20 full run, 2026-11-26): 'How many employees have had more than two assignments?' answered with one row per
    employee (GROUP BY emp HAVING COUNT(*) > 2): the question asks for ONE number, the count of those groups. When a 'how many'
    question names no breakdown (each / per / by / list / show ...) and the outer query groups, the groups are counted:
    SELECT COUNT(*) FROM (<query>) g. Anything else is unchanged."""
    q = question or ""
    if not _HOW_MANY.search(q) or _BREAKDOWN.search(q):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or not tree.args.get("group"):
        return sql
    inner = tree.copy()
    limit = inner.args.get("limit")
    inner.set("limit", None)
    inner.set("order", None)
    out = exp.select(exp.Count(this=exp.Star()).as_("count")).from_(inner.subquery("g"))
    if limit is not None:
        out.set("limit", limit)
    return out.sql(dialect=dialect or None)


def limit_single_superlative(sql: str, question: str, dialect: str | None = None, cap: int | None = None) -> str:
    """RC-25 (RC-20 full run, 2026-11-26): 'Which organisational unit owns the most work queues?' answered with every unit in
    ranked order (ORDER BY COUNT(*) DESC, no LIMIT): the question asks for the one at the top. For a which/what/who question
    with a superlative, a singular subject and no number, tie or 'top' wording, a ranked query without its own limit (or only the
    application's row cap) returns its first row. Anything else is unchanged."""
    q = question or ""
    m = _WHICH_TOP.search(q)
    if not m or not _SUPERLATIVE.search(q) or _SEVERAL.search(q):
        return sql
    # singular subject: 'Which branch holds' / 'Which card product allows'; a plural first word ('Which employees', 'What are')
    # asks for several rows and is left unchanged
    first = (re.findall(r"[a-z]+", q[m.end():].lower()) or [""])[0]
    if first in ("are", "were", "have") or (first not in ("is", "was", "has") and lexicon.singularize(first) != first
                                              and not first.endswith("ss")):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or not tree.args.get("order"):
        return sql
    order = tree.args["order"]
    if not any(isinstance(o, exp.Ordered) and o.args.get("desc") or o.find(exp.AggFunc) for o in order.expressions)             and not tree.args.get("group"):
        return sql
    lim = tree.args.get("limit")
    if lim is not None:
        v = lim.expression
        if not (isinstance(v, exp.Literal) and v.is_int and cap is not None and int(v.name) >= cap):
            return sql
    tree.set("limit", exp.Limit(expression=exp.Literal.number(1)))
    return tree.sql(dialect=dialect or None)


def order_first_n(sql: str, question: str, schema, dialect: str | None = None) -> str:
    """"Show the first 10 customers" with `LIMIT 10` and no ORDER BY returns ten rows in no defined order (it can change between
    runs). The first N records of one table are taken in the order of its primary key. Only for a single-table SELECT with a LIMIT
    and no ORDER BY, whose table has a primary key."""
    if not _FIRST_N.search(question or ""):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or tree.args.get("order") or not tree.args.get("limit") or tree.args.get("joins") \
            or tree.args.get("group") or tree.find(exp.AggFunc):
        return sql
    tables = [t for t in tree.find_all(exp.Table)]
    if len(tables) != 1:
        return sql
    info = {k.lower(): v for k, v in schema.tables.items()}.get(tables[0].name.lower())
    pk = (info or {}).get("primary_key") or []
    if not pk:
        return sql
    alias = tables[0].alias
    return tree.order_by(*[exp.column(p, table=alias or None) for p in pk]).sql(dialect=dialect or None)


def _key_columns(schema, relationships: list | None = None) -> set:
    """(table, column) pairs, lower-case, that identify rows: primary-key columns and both ends of declared or established
    references. Their numbers name records; adding them up or averaging them is never a business figure."""
    edges, _ = _relationship_graph(schema, relationships)
    keys = {(a, ac) for a, ac, _b, _bc in edges}
    for t, info in schema.tables.items():
        for c in info.get("primary_key") or []:
            keys.add((t.lower(), c.lower()))
    return keys


def key_measure_findings(sql: str, schema, relationships: list | None = None, dialect: str | None = None) -> list[str]:
    """SUM(pay_k) / AVG(mtr_k) where pay_k is a key: a record number was added up instead of the measure the question names (the
    amount, the kWh). Flagged for SUM and AVG over a primary-key column or a column of a known reference. Soft finding."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    keys = _key_columns(schema, relationships)
    out = []
    for select in tree.find_all(exp.Select):
        aliases = _scope_tables(select)
        for agg in select.find_all(exp.Sum, exp.Avg):
            if agg.find_ancestor(exp.Select) is not select:
                continue
            arg = agg.this
            if isinstance(arg, exp.Distinct):
                arg = arg.expressions[0] if arg.expressions else None
            if not isinstance(arg, exp.Column):
                continue
            t = _column_table(arg, aliases, schema)
            if t and (t.lower(), arg.name.lower()) in keys:
                out.append(f"{agg.key.upper()}({t}.{arg.name}) adds up a key: {t}.{arg.name} identifies records, it is not a "
                           f"quantity or an amount. Aggregate the measure column the question asks for (an amount, a quantity, "
                           f"a duration), or COUNT the records.")
    return out[:1]


_COUNT_THRESHOLD = re.compile(r"(?i)\b(more than|over|at least|fewer than|less than|exactly)\s+(\d+)\s+([a-z][a-z-]+)")


def count_threshold_findings(sql: str, question: str, schema, relationships: list | None = None,
                             dialect: str | None = None) -> list[str]:
    """"How many flights have more than 5 bookings?" answered with WHERE bkg_id > 5: a key compared with the number of records
    the question counts. Such a threshold is a count per entity (GROUP BY the entity HAVING COUNT(*) > 5). Soft finding."""
    m = _COUNT_THRESHOLD.search(question or "")
    if not m:
        return []
    n = m.group(2)
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    keys = _key_columns(schema, relationships)
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is None:
            continue
        aliases = _scope_tables(select)
        for cmp in where.find_all(exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ):
            col, lit = cmp.this, cmp.expression
            if not (isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and not lit.is_string and lit.name == n):
                continue
            t = _column_table(col, aliases, schema)
            if t and (t.lower(), col.name.lower()) in keys:
                return [f"The question counts {m.group(3)} per entity ('{m.group(0)}'), but the query compares the key "
                        f"{t}.{col.name} with {n}. Count the records per entity instead: GROUP BY the entity's key HAVING "
                        f"COUNT(*) {'>' if m.group(1).lower() in ('more than', 'over') else '>=' if m.group(1).lower() == 'at least' else '<' if m.group(1).lower() in ('fewer than', 'less than') else '='} {n}, "
                        "then count or list those entities."]
    return []


def rewrite_literal_case(sql: str, schema, engine, dialect: str | None = None, protected=None) -> str:
    """col = 'PhD' where the column stores 'PHD': a comparison that can only differ from a stored value by letter case is rewritten
    to the stored spelling. Only when the literal itself is not stored and exactly ONE stored value equals it ignoring case (one
    read-only, time-limited probe per literal); columns under data protection are never probed. Deterministic and disclosed by
    the caller."""
    if engine is None:
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    q = db_connector.quote_ident
    changed = False
    for select in tree.find_all(exp.Select):
        aliases = _scope_tables(select)
        for node in list(select.find_all(exp.EQ, exp.In)):
            if node.find_ancestor(exp.Select) is not select:
                continue
            col = node.this
            lits = [node.expression] if isinstance(node, exp.EQ) else list(node.expressions)
            if not isinstance(col, exp.Column) or not lits or not all(isinstance(x, exp.Literal) and x.is_string for x in lits):
                continue
            t = _column_table(col, aliases, schema)
            if not t or (protected is not None and protected(t, col.name)):
                continue
            for lit in lits:
                v = lit.name
                try:
                    with db_connector.read_only_connection(engine, UNIQUENESS_PROBE_SECONDS) as conn:
                        rows = conn.exec_driver_sql(
                            f"SELECT DISTINCT {q(engine, col.name)} FROM {q(engine, t)} WHERE LOWER({q(engine, col.name)}) = LOWER(?) LIMIT 3",
                            (v,)).fetchall()
                except Exception:  # noqa: BLE001 - no probe, no rewrite
                    continue
                stored = [r[0] for r in rows if isinstance(r[0], str)]
                if v not in stored and len(stored) == 1:
                    lit.replace(exp.Literal.string(stored[0]))
                    changed = True
    return tree.sql(dialect=dialect or None) if changed else sql


ABSENT_VALUE_MAX_DISTINCT = 30


QUALIFIER_MIN_FIT = 0.75
_QUAL_CACHE: dict = {}


def _stored_codes(engine, table: str, column: str) -> list | None:
    """Distinct stored values of a short text code column (at most ABSENT_VALUE_MAX_DISTINCT), read-only and time-limited; None when
    the column is not such a column or cannot be read."""
    key = (id(engine), table, column)
    if key in _QUAL_CACHE:
        return _QUAL_CACHE[key]
    q = db_connector.quote_ident
    vals = None
    try:
        with db_connector.read_only_connection(engine, UNIQUENESS_PROBE_SECONDS) as conn:
            rows = conn.exec_driver_sql(db_connector.limit_select(
                engine, f"SELECT DISTINCT {q(engine, column)} FROM {q(engine, table)} WHERE {q(engine, column)} IS NOT NULL",
                ABSENT_VALUE_MAX_DISTINCT + 1)).fetchall()
        got = [r[0] for r in rows]
        if got and len(got) <= ABSENT_VALUE_MAX_DISTINCT and all(isinstance(v, str) and 0 < len(v) <= 24 for v in got):
            vals = got
    except Exception:  # noqa: BLE001 - no probe, no finding
        vals = None
    _QUAL_CACHE[key] = vals
    return vals


def _spells(code: str, word: str) -> float:
    """How clearly a stored code spells a question word: the word itself, a prefix of it (SAV / savings), or its letters in order
    with the same first letter (DCL / declined, FRZN / frozen); 0 when not."""
    from core.rag import abbrev
    c = code.lower()
    if not c.isalpha() or len(c) < 3:
        return 0.0
    if c == word:
        return 1.0
    if lexicon.is_english(c):
        return 0.0             # PASS is the word 'pass', not an abbreviation of 'passport'
    if word.startswith(c):
        return 0.95
    return abbrev.ortho(c, word) if len(word) > len(c) else 0.0


def qualifier_value_findings(sql: str, question: str, schema, engine, dialect: str | None = None, protected=None) -> list[str]:
    """RC-19 (RC-7 full run, 2026-11-25): the model filtered a code column with another stored code ('open' -> RSV instead of
    OPN, 'chain' -> RTL instead of CHN) although the column of a table the query already uses stores a code that spells the question's word. Checked after generation:
    only columns of the query's own tables, only short code columns (at most ABSENT_VALUE_MAX_DISTINCT distinct short text values),
    only when exactly one stored code of the column spells the word clearly, and never for a word the query's table names already
    carry (an entity, not a qualifier). Reported as a soft finding: one repair decides. Protected columns are never probed.
    Refined after the paired replay (2026-11-25): a column the query does not filter at all is not reported. That variant
    ('frozen' accounts without a status filter) added redundant filters on 4 questions ('International' network -> also
    NTWK_TYP = 'INT'; 'cash-like' -> also a group code) and fixed none; only a column already filtered with a non-matching code is
    reported."""
    if engine is None or not question:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    from core.rag import abbrev
    words = sorted({lexicon.singularize(w) for w in re.findall(r"[a-z]{4,}", question.lower())} - lexicon.STOPWORDS)
    lower = {t.lower(): t for t in schema.tables}
    tables = sorted({lower[t.name.lower()] for t in tree.find_all(exp.Table) if t.name.lower() in lower})
    entity = {tok for t in tables for tok in lexicon.identifier_tokens(t) if len(tok) >= 3}
    words = [w for w in words if not any(w.startswith(e) or abbrev.ortho(e, w) >= QUALIFIER_MIN_FIT for e in entity)]
    # a word a column name of the query's tables already spells is an attribute or event of the row ('issued' <- ISS_DT, 'expired'
    # <- EXP_DT, 'currency' <- CCY_CD), handled by that column - not a coded value to filter on
    col_toks = {tok for t in tables for c in schema.tables[t]["columns"] for tok in lexicon.identifier_tokens(c["name"]) if len(tok) >= 3}
    col_words = {w for tok in col_toks for w in lexicon.expand_identifier(tok)} | col_toks
    words = [w for w in words if not any(w == x or w.startswith(x) or (len(x) >= 3 and abbrev.ortho(x, w) >= 0.8) for x in col_words)]
    if not words or not tables:
        return []
    filters: dict = {}          # column (lower) -> set of string literals compared with it
    for node in tree.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike):
        col = node.this if isinstance(node.this, exp.Column) else (node.expression if isinstance(getattr(node, "expression", None), exp.Column) else None)
        if col is None:
            continue
        lits = [x for x in node.find_all(exp.Literal) if x.is_string]
        filters.setdefault(col.name.lower(), set()).update(x.name.lower() for x in lits)
    all_lits = {v for s in filters.values() for v in s}
    out, used_words = [], set()
    for t in tables:
        for c in schema.tables[t]["columns"]:
            ctype = str(c.get("type") or "").lower()
            if ctype and not any(k in ctype for k in ("char", "text", "string", "clob")):
                continue
            if protected is not None and protected(t, c["name"]):
                continue
            used = filters.get(c["name"].lower())
            if used is None:
                continue              # not filtered by the query: adding a filter is the model's call (see the docstring)
            codes = None
            for w in words:
                if w in used_words or any(_spells(v, w) >= QUALIFIER_MIN_FIT for v in all_lits if v.isalpha()):
                    continue          # the query already uses a value that means this word
                codes = codes if codes is not None else _stored_codes(engine, t, c["name"])
                if not codes:
                    break
                fits = [v for v in codes if _spells(v, w) >= QUALIFIER_MIN_FIT]
                if len(fits) != 1:
                    continue
                if any(_spells(u, x) >= QUALIFIER_MIN_FIT for u in used for x in words):
                    continue          # the column is filtered with a value that means one of the question's words
                used_words.add(w)
                out.append(f"The question says '{w}', and {t}.{c['name']} stores '{fits[0]}' for it, but the query filters "
                           f"{t}.{c['name']} with {', '.join(repr(u) for u in sorted(used))}. Use the stored value that means what the "
                           "question asks.")
    return out[:3]


def encoded_date_findings(sql: str, schema, engine, dialect: str | None = None, protected=None) -> list[str]:
    """RC-20 (RC-7 full run, 2026-11-25): strftime / date functions applied to an INTEGER column that stores dates as YYYYDDD
    (2025001 = 1 January 2025) or YYYYMMDD: the function returns NULL and the filter matches nothing. Detected from the column's own
    values (read-only, time-limited); reported with the encoding so one repair compares the numbers instead."""
    if engine is None:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    out, seen = [], set()
    q = db_connector.quote_ident
    for select in tree.find_all(exp.Select):
        aliases = _scope_tables(select)
        for fn in select.find_all(exp.Anonymous, exp.TimeToStr, exp.StrToTime, exp.Date, exp.Year, exp.Month, exp.Extract):
            name = (fn.name if isinstance(fn, exp.Anonymous) else type(fn).__name__).lower()
            if isinstance(fn, exp.Anonymous) and name not in ("strftime", "date", "datetime", "julianday"):
                continue
            for col in fn.find_all(exp.Column):
                t = _column_table(col, aliases, schema)
                if not t or (t, col.name.lower()) in seen or (protected is not None and protected(t, col.name)):
                    continue
                info = next((c for c in schema.tables[t]["columns"] if c["name"].lower() == col.name.lower()), None)
                if not info or not any(k in str(info.get("type") or "").lower() for k in ("int", "num", "dec")):
                    continue
                try:
                    with db_connector.read_only_connection(engine, UNIQUENESS_PROBE_SECONDS) as conn:
                        lo, hi = conn.exec_driver_sql(f"SELECT MIN({q(engine, col.name)}), MAX({q(engine, col.name)}) FROM {q(engine, t)}").fetchone()
                except Exception:  # noqa: BLE001
                    continue
                if lo is None or hi is None:
                    continue
                lo, hi = int(lo), int(hi)
                fmt = None
                if 1900001 <= lo and hi <= 2100366 and lo % 1000 >= 1 and hi % 1000 <= 366:
                    fmt, ex = "YYYYDDD (year and day of year)", f"{col.name} BETWEEN 2025001 AND 2025365 for the year 2025"
                elif 19000101 <= lo and hi <= 21001231:
                    fmt, ex = "YYYYMMDD", f"{col.name} BETWEEN 20250101 AND 20251231 for the year 2025"
                if fmt:
                    seen.add((t, col.name.lower()))
                    out.append(f"{t}.{col.name} stores dates as {fmt} integers (from {lo} to {hi}), not as date text: date functions "
                               f"return nothing for it. Compare the numbers instead, e.g. {ex}.")
    return out


def absent_value_findings(sql: str, schema, engine, dialect: str | None = None, protected=None) -> list[str]:
    """A filter compares a short code-like text column with a value the column never holds (col = 'DECLINED' where the column
    stores 'D', 'A', 'P'; col LIKE '%Passport%' where it stores 'PSPT', 'NID'): the query runs and silently matches nothing it was
    meant to. Reported with the column's stored values, so one repair can use the stored code that means what the question asks
    (or say that no such records exist). Only columns with at most ABSENT_VALUE_MAX_DISTINCT distinct values (codes, statuses,
    types, flags) are checked; columns under data protection are never probed; each probe is read-only and time-limited.
    Nothing depends on table or column names."""
    if engine is None:
        return []
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return []
    q = db_connector.quote_ident
    out, seen = [], set()
    for select in tree.find_all(exp.Select):
        aliases = _scope_tables(select)
        for node in list(select.find_all(exp.EQ, exp.In, exp.Like, exp.ILike)):
            if node.find_ancestor(exp.Select) is not select:
                continue
            col = node.this
            lits = [node.expression] if not isinstance(node, exp.In) else list(node.expressions)
            if not isinstance(col, exp.Column) or not lits or not all(isinstance(x, exp.Literal) and x.is_string for x in lits):
                continue
            t = _column_table(col, aliases, schema)
            # the column must exist in that table: SQLite reads a double-quoted unknown name as a text constant, so probing a
            # column the table does not have would "find" the column name itself as the only stored value
            if not t or not any(c["name"].lower() == col.name.lower() for c in schema.tables.get(t, {}).get("columns", [])):
                continue
            if (protected is not None and protected(t, col.name)) or (t, col.name.lower()) in seen:
                continue
            try:
                with db_connector.read_only_connection(engine, UNIQUENESS_PROBE_SECONDS) as conn:
                    rows = conn.exec_driver_sql(db_connector.limit_select(
                        engine, f"SELECT {q(engine, col.name)}, COUNT(*) FROM {q(engine, t)} WHERE {q(engine, col.name)} IS NOT NULL "
                        f"GROUP BY {q(engine, col.name)}", ABSENT_VALUE_MAX_DISTINCT + 1)).fetchall()
            except Exception:  # noqa: BLE001 - no probe, no finding
                continue
            stored = [r[0] for r in rows]
            if stored and len(stored) > ABSENT_VALUE_MAX_DISTINCT and isinstance(node, exp.EQ) and all(isinstance(v, str) for v in stored):
                hit = _close_stored_name(engine, t, col.name, lits[0].name)
                if hit:
                    seen.add((t, col.name.lower()))
                    out.append(f"The filter on {t}.{col.name} uses '{lits[0].name}', which matches no record; the column stores "
                               f"'{hit}'. Use the stored value if it is the one the question means.")
                continue
            if not stored or len(stored) > ABSENT_VALUE_MAX_DISTINCT or not all(isinstance(v, str) for v in stored):
                continue
            low = [v.lower() for v in stored]
            like = isinstance(node, (exp.Like, exp.ILike))
            missing = []
            for lit in lits:
                v = lit.name
                if like:
                    rx = re.compile("^" + re.escape(v.lower()).replace("%", ".*").replace("_", ".") + "$", re.S)
                    if not any(rx.match(s) for s in low):
                        missing.append(v)
                elif v.lower() not in low:
                    missing.append(v)
            if not missing:
                continue
            seen.add((t, col.name.lower()))
            shown = ", ".join(f"'{v}' ({n} records)" for v, n in sorted(rows, key=lambda r: -r[1]))
            what = " or ".join(f"'{m}'" for m in missing)
            out.append(f"The filter on {t}.{col.name} uses {what}, which matches no record: the column only holds {shown}. Use the "
                       "stored value that means what the question asks for (stored values are often codes or abbreviations); if "
                       "none of them means it, the answer is that there are no such records.")
    return out


def _close_stored_name(engine, table: str, column: str, literal: str) -> str | None:
    """RC-23 (RC-20 full run, 2026-11-26): a name filter written in the question's words ('Cards Center operations branch') where
    the column stores the name differently ('Cards Center - Operations'): the query runs and matches nothing. For a column with
    many distinct names, the stored value is looked up by the literal's words: exactly one stored value that contains at least two
    of them and all but at most one, and more of them than any other value. Read-only and time-limited; None when the literal is
    stored, or no single value is clearly meant."""
    q = db_connector.quote_ident
    words = [w for w in re.findall(r"[a-z0-9]+", literal.lower()) if len(w) >= 3]
    if len(words) < 2:
        return None
    try:
        with db_connector.read_only_connection(engine, UNIQUENESS_PROBE_SECONDS) as conn:
            from sqlalchemy import text as _text
            if conn.execute(_text(db_connector.limit_select(
                    engine, f"SELECT 1 FROM {q(engine, table)} WHERE {q(engine, column)} = :lit", 1)), {"lit": literal}).fetchall():
                return None
            cond = " OR ".join(f"LOWER({q(engine, column)}) LIKE :w{i}" for i in range(len(words)))
            rows = conn.execute(_text(db_connector.limit_select(
                engine, f"SELECT DISTINCT {q(engine, column)} FROM {q(engine, table)} WHERE {cond}", 200)),
                {f"w{i}": f"%{w}%" for i, w in enumerate(words)}).fetchall()
    except Exception:  # noqa: BLE001 - no probe, no finding
        return None
    scored = []
    for (v,) in rows:
        if isinstance(v, str):
            vw = set(re.findall(r"[a-z0-9]+", v.lower()))
            scored.append((sum(1 for w in words if w in vw), v))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < max(2, len(words) - 1) or (len(scored) > 1 and scored[1][0] == scored[0][0]):
        return None
    return scored[0][1]


def _name_tokens(name: str) -> list:
    return [x for x in re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"_", name).lower()) if x]


def _counts_records_of(noun: str, table: str, column: str) -> bool:
    """"more than 5 services" compared with svcCost of svcLog: the counted noun names the table's records (service ~ svcLog) and
    not the compared column's own quantity (cost): the number is a count of records, not a value of the column."""
    tt = _name_tokens(table)
    own = [x for x in _name_tokens(column) if x not in tt and not any(_word_matches_token(w, x) for w in tt if len(w) >= 3)]
    names_table = any(_word_matches_token(noun, x) for x in tt)
    names_column = any(_word_matches_token(noun, x) for x in own)
    return names_table and not names_column and bool(own)


def rewrite_count_threshold(sql: str, question: str, schema, relationships: list | None = None, dialect: str | None = None) -> str:
    """SELECT COUNT(DISTINCT flt_id) FROM bkg WHERE bkg_id > 5 for "how many flights have more than 5 bookings": the key of the
    counted records compared with the number of records is provably not the question (a record number is not a count). Rewritten
    to the count per entity: SELECT COUNT(*) FROM (SELECT flt_id FROM bkg WHERE <other filters> GROUP BY flt_id HAVING COUNT(*) > 5).
    Only for one table, no grouping, COUNT(DISTINCT entity), and a comparison of a KEY with exactly the question's number."""
    m = _COUNT_THRESHOLD.search(question or "")
    if not m:
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or tree.args.get("group") or len(tree.args.get("joins") or []) or len(tree.expressions) != 1:
        return sql
    cnt = tree.expressions[0].unalias()
    if not (isinstance(cnt, exp.Count) and isinstance(cnt.this, exp.Distinct) and len(cnt.this.expressions) == 1
            and isinstance(cnt.this.expressions[0], exp.Column)):
        return sql
    where = tree.args.get("where")
    if where is None or tree.find(exp.Subquery):
        return sql
    aliases = _scope_tables(tree)
    keys = _key_columns(schema, relationships)
    ops = {"more than": ">", "over": ">", "at least": ">=", "fewer than": "<", "less than": "<", "exactly": "="}
    target = None
    for cmp in where.find_all(exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ):
        col, lit = cmp.this, cmp.expression
        if isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and not lit.is_string and lit.name == m.group(2):
            t = _column_table(col, aliases, schema)
            if t and (t.lower(), col.name.lower()) in keys:
                target = cmp
    if target is None:
        return sql
    parent = target.parent
    if isinstance(parent, exp.Where):
        rest = None
    elif isinstance(parent, exp.And) and isinstance(parent.parent, exp.Where):
        rest = parent.expression if parent.this is target else parent.this
    else:
        return sql
    g = cnt.this.expressions[0].copy()
    inner = exp.select(g).from_(tree.args["from"].this.copy() if tree.args.get("from") else tree.args["from_"].this.copy())
    if rest is not None:
        inner = inner.where(rest.copy())
    inner = inner.group_by(g.copy()).having(f"COUNT(*) {ops[m.group(1).lower()]} {m.group(2)}")
    out = exp.select(exp.Count(this=exp.Star())).from_(exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier("_per"))))
    lim = tree.args.get("limit")
    if lim is not None:
        out.set("limit", lim.copy())
    return out.sql(dialect=dialect or None)
