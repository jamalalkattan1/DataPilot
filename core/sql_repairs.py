"""Deterministic repairs of generated SQL whose intent is provable (final phase, 2026-11-18). Each function returns the SQL unchanged
when the pattern is not certain, so a repair can only fix, never invent. The caller discloses every applied repair, and the
repaired SQL still passes every validation, fan-out, data-protection and safety check like any other SQL.

  rebuild_join_path      a join on a column its table does not have, or a column read from a table that does not hold it (a skipped
                         bridge table; such SQL cannot run): the FROM / JOIN clause is rebuilt as the
                         shortest established path (declared foreign keys and join-path relationships only) connecting the tables
                         whose columns the query really uses; bridge tables are added, no joined table is ever dropped.
  rank_projection        "Which 3 doctors generated the highest ..." returning the doctor AND the total: the question asks for the
                         entities, so the ranking measure stays in ORDER BY and leaves the SELECT list (unless the question also
                         asks for the amount).
  drop_extra_grouping    "visits per doctor specialty" grouped by (doctor name, specialty): a grouping column the question names is
                         grouped together with columns it never mentions; the unrequested columns make the grain finer than asked
                         and are removed from GROUP BY and SELECT.
"""
from __future__ import annotations

import re
from collections import deque

import sqlglot
from sqlglot import exp

from core import sql_semantics_check as S

_RANK_Q = re.compile(r"(?i)^\s*(which|what|list|name|show)\b.*\b(most|highest|lowest|least|top|best|worst|largest|smallest|biggest|"
                     r"fewest|greatest|maximum|minimum)\b")
_ASKS_AMOUNT = re.compile(r"(?i)\b(how much|how many|and (the|their|its) (total|amount|number|count|sum|value)s?|with (the|their|its) "
                          r"(total|amount|number|count|sum|value)s?|show(ing)? (the )?(total|amount|value)s?|along with)\b")
_LABEL = re.compile(r"(?i)(^|_)(id|no|nr|num|key|k|nm|name|title|code|cd)$|(id|no|name|nm|key|code|title)$")


def _edges(schema, relationships) -> list:
    """Established relationships (real names): declared foreign keys and the join-path relationships the caller passes."""
    real = {t.lower(): t for t in schema.tables}
    out = []
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys") or []:
            if fk.get("ref_table") in schema.tables:
                out.append((t, fk["column"], fk["ref_table"], fk["ref_column"]))
    for r in relationships or []:
        if isinstance(r, dict):
            if r.get("ambiguous") or r.get("child_columns"):
                continue
            r = (r.get("child_table"), r.get("child_column"), r.get("parent_table"), r.get("parent_column"))
        r = tuple(r[:4])
        if all(r) and r[0].lower() in real and r[2].lower() in real:
            out.append((real[r[0].lower()], r[1], real[r[2].lower()], r[3]))
    return list(dict.fromkeys(out))


def _cols(schema, table) -> dict:
    return {c["name"].lower(): c["name"] for c in schema.tables.get(table, {}).get("columns", [])}


def _path(adj, sources: set, target: str):
    """The UNIQUE shortest edge list from the tables of `sources` to `target` over established edges; None when there is no path
    or when two different shortest paths exist (the intended one is then not provable)."""
    found, frontier, seen = [], [(s, []) for s in sources], set(sources)
    for _depth in range(5):
        nxt = []
        for node, steps in frontier:
            for other, edge in adj.get(node, []):
                if other == target:
                    found.append(steps + [(node, other, edge)])
                elif other not in seen:
                    nxt.append((other, steps + [(node, other, edge)]))
        if found:
            uniq = {tuple(e for _a, _b, e in p) for p in found}
            if len(uniq) == 1:
                return found[0]
            # two routes of equal length: the one made only of child-to-parent lookups keeps every source row once, while a
            # route through a child table repeats rows (a fan-out). When exactly one such route exists, it is the intended join.
            lookups = [p for p in found if all(a == e[0] and b == e[2] and a != b for a, b, e in p)]
            if len({tuple(e for _a, _b, e in p) for p in lookups}) == 1:
                return lookups[0]
            return None
        for other, _st in nxt:
            seen.add(other)
        frontier = nxt
    return None


def rebuild_join_path(sql: str, schema, relationships: list | None = None, dialect: str | None = None) -> str:
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or tree.find(exp.Subquery) or tree.args.get("with"):
        return sql
    frm = tree.args.get("from_") or tree.args.get("from")
    joins = tree.args.get("joins") or []
    if frm is None or not isinstance(frm.this, exp.Table) or any(not isinstance(j.this, exp.Table) for j in joins):
        return sql
    if any(j.args.get("side") or (j.args.get("kind") or "").upper() in ("CROSS", "OUTER") for j in joins):
        return sql                                                     # outer joins keep their meaning: never rebuilt
    real = {t.lower(): t for t in schema.tables}
    alias_of, table_of = {}, {}
    for src in [frm.this] + [j.this for j in joins]:
        t = real.get(src.name.lower())
        if t is None:
            return sql
        a = (src.alias_or_name or src.name).lower()
        table_of[a] = t
        alias_of.setdefault(t, src.alias_or_name or src.name)
    on_cols = {id(c) for j in joins for c in (j.args.get("on").find_all(exp.Column) if j.args.get("on") is not None else [])}
    edges = _edges(schema, relationships)
    edge_set = {(a.lower(), ac.lower(), b.lower(), bc.lower()) for a, ac, b, bc in edges}
    edge_set |= {(b, bc, a, ac) for a, ac, b, bc in edge_set}
    broken = False
    links: list = []          # (table the model attached a missing column to, table that really holds it)
    kept_tables: list = []    # tables joined by a valid established condition: the model's own route, kept
    # 1. every column outside the join conditions must belong to the table it names (or to exactly one queried table)
    owners_needed: dict = {}
    for c in tree.find_all(exp.Column):
        if id(c) in on_cols or not c.name:
            continue
        name = c.name.lower()
        if c.table:
            t = table_of.get(c.table.lower())
            if t is None:
                return sql
            if name in _cols(schema, t):
                owners_needed[id(c)] = (c, t)
                continue
        else:
            hits = [t for t in dict.fromkeys(table_of.values()) if name in _cols(schema, t)]
            if len(hits) == 1:
                owners_needed[id(c)] = (c, hits[0])
                continue
            if len(hits) > 1:
                return sql                                             # ambiguous: left to validation
            if tree.find(exp.Alias) and any(a.alias.lower() == name for a in tree.find_all(exp.Alias)):
                continue                                               # an output alias (ORDER BY total)
        everywhere = [t for t in schema.tables if name in _cols(schema, t)]
        if len(everywhere) != 1:
            return sql
        if everywhere[0] not in table_of.values():
            # the only table holding a column of that name is not part of the query: the model most likely invented the column
            # (cert_lnk.ded_amt for a fee), and routing to an unrelated table that happens to share the name would answer a
            # different question. Left to validation, whose 'unknown column' message lets the repair pick the right column.
            return sql
        owners_needed[id(c)] = (c, everywhere[0])
        if c.table and table_of.get(c.table.lower()):
            links.append((table_of[c.table.lower()], everywhere[0]))      # the model reads it "from" this table: reach it from there
        broken = True
    # 2. every join condition must use existing columns and follow an established relationship
    for j in joins:
        on = j.args.get("on")
        if on is None:
            return sql
        for eq in on.find_all(exp.EQ):
            l, r = eq.this, eq.expression
            if not (isinstance(l, exp.Column) and isinstance(r, exp.Column)):
                return sql
            lt, rt = table_of.get((l.table or "").lower()), table_of.get((r.table or "").lower())
            if lt is None or rt is None:
                return sql
            lmiss, rmiss = l.name.lower() not in _cols(schema, lt), r.name.lower() not in _cols(schema, rt)
            # only a join on a column that does not exist is rebuilt; a join of existing columns that follows no relationship
            # keeps its own handling (one repair round, then the answer with a warning)
            if lmiss or rmiss:
                broken = True
                if lmiss != rmiss:
                    links.append((lt, rt) if lmiss else (rt, lt))       # X.c = Y.d with X lacking c: Y is reached from X
            else:
                kept_tables += [lt, rt]
    if not broken:
        return sql
    needed = list(dict.fromkeys(t for _c, t in owners_needed.values()))
    if not needed:
        return sql
    adj: dict = {}
    for a, ac, b, bc in edges:
        adj.setdefault(a, []).append((b, (a, ac, b, bc)))
        adj.setdefault(b, []).append((a, (a, ac, b, bc)))
    # anchor: the table whose columns are aggregated (the measured facts), else the first needed table
    agg_tables = [t for c, t in owners_needed.values() if c.find_ancestor(exp.AggFunc) is not None]
    anchor = agg_tables[0] if agg_tables else needed[0]
    tree_tables, steps = {anchor}, []
    for t in kept_tables:
        if t not in tree_tables and any(t == a for a, _b in links):
            needed.append(t)
    for a, b in links:
        for t in (a,):
            if t in needed and t not in tree_tables:
                p = _path(adj, tree_tables, t)
                if p is None:
                    return sql
                for _f, to_t, edge in p:
                    if to_t not in tree_tables:
                        steps.append((to_t, edge))
                        tree_tables.add(to_t)
        if a in tree_tables and b not in tree_tables:
            p = _path(adj, {a}, b)
            if p is None:
                return sql
            for _f, to_t, edge in p:
                if to_t not in tree_tables:
                    steps.append((to_t, edge))
                    tree_tables.add(to_t)
    for t in needed:
        if t in tree_tables:
            continue
        p = _path(adj, tree_tables, t)
        if p is None:
            return sql                                                 # no established path: nothing is invented
        for frm_t, to_t, edge in p:
            if to_t not in tree_tables:
                steps.append((to_t, edge))
                tree_tables.add(to_t)
    if len(tree_tables) > 6 or not set(table_of.values()) <= tree_tables:
        return sql                       # a table the query joins would be dropped: that changes rows, so it is left to repair
    used_alias = {}
    for t in tree_tables:
        used_alias[t] = alias_of.get(t) or t
    for c, t in owners_needed.values():
        c.set("table", exp.to_identifier(used_alias[t]))

    def q(name):
        return exp.to_identifier(name)
    new = tree.copy()
    new.set("joins", [])
    new.set("from_" if "from_" in tree.args else "from",
            exp.From(this=exp.Table(this=q(anchor), alias=exp.TableAlias(this=q(used_alias[anchor])) if used_alias[anchor] != anchor else None)))
    for to_t, (a, ac, b, bc) in steps:
        cond = exp.EQ(this=exp.Column(this=q(ac), table=q(used_alias[a])), expression=exp.Column(this=q(bc), table=q(used_alias[b])))
        tbl = exp.Table(this=q(to_t), alias=exp.TableAlias(this=q(used_alias[to_t])) if used_alias[to_t] != to_t else None)
        new = new.join(tbl, on=cond)
    return new.sql(dialect=dialect or None)


def rank_projection(sql: str, question: str, dialect: str | None = None) -> str:
    if not _RANK_Q.search(question or "") or _ASKS_AMOUNT.search(question or ""):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or tree.args.get("limit") is None or not tree.args.get("order"):
        return sql
    if any(isinstance(o.this, exp.Literal) for o in tree.args["order"].expressions):
        return sql                                                     # ORDER BY 2: positions would shift
    keep, dropped = [], {}
    for e in tree.expressions:
        inner = e.unalias()
        if inner.find(exp.AggFunc) is not None or (isinstance(inner, exp.Column) and any(
                isinstance(o.this, exp.Column) and o.this.name.lower() == inner.name.lower() for o in tree.args["order"].expressions)
                and len(tree.expressions) > 1 and not inner.name.lower().endswith(("name", "nm", "title", "label", "code", "cd"))
                and inner.find_ancestor(exp.Group) is None and not tree.args.get("group")):
            if isinstance(e, exp.Alias):
                dropped[e.alias.lower()] = inner
            dropped[inner.sql().lower()] = inner
            continue
        keep.append(e)
    if not dropped or not keep:
        return sql
    for o in tree.args["order"].expressions:
        if isinstance(o.this, exp.Column) and not o.this.table and o.this.name.lower() in dropped:
            o.set("this", dropped[o.this.name.lower()].copy())
    tree.set("expressions", keep)
    return tree.sql(dialect=dialect or None)


def drop_extra_grouping(sql: str, question: str, schema, dialect: str | None = None) -> str:
    dims = S.dimension_phrases(question)
    if not dims or re.search(r"(?i)\beach\s+\w+\s+(and|per|by)\b", question or ""):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or not tree.args.get("group") or tree.args.get("order"):
        return sql
    group = tree.args["group"].expressions
    if len(group) < 2 or not all(isinstance(g, exp.Column) for g in group):
        return sql
    def toks(name):
        return [x for x in re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower()) if x]

    heads = [d[-1] for d in dims]
    matching = [g for g in group if any(S._word_matches_token(h, t) for h in heads for t in toks(g.name))]
    # a record's own label / identifier grouped next to the requested dimension: the grain of single records, not of the dimension
    extra = [g for g in group if g not in matching and _LABEL.search(g.name)]
    if not matching or not extra or len(matching) + len(extra) != len(group):
        return sql
    drop = {g.sql().lower() for g in extra} | {g.name.lower() for g in extra}
    tree.args["group"].set("expressions", matching)
    keep = [e for e in tree.expressions if not (isinstance(e.unalias(), exp.Column) and (
        e.unalias().sql().lower() in drop or e.unalias().name.lower() in drop))]
    if not keep:
        return sql
    tree.set("expressions", keep)
    return tree.sql(dialect=dialect or None)


_ASKS_IDS = re.compile(r"(?i)\b(ids?|identifiers?|keys?|numbers?|codes?|no\.?)\b")


def drop_key_beside_label(sql: str, question: str, schema, relationships: list | None = None, dialect: str | None = None) -> str:
    """SELECT fac_id, fac_nm, COUNT(*) ... GROUP BY fac_id, fac_nm for "students per faculty": the question asks for the faculty,
    which its name shows; the record key printed beside the name is not requested. The key leaves the SELECT list only, so the
    grouping (one row per faculty, even for equal names) is unchanged. Not when the question asks for ids, numbers or codes."""
    if _ASKS_IDS.search(question or ""):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or len(tree.expressions) < 2:
        return sql
    if tree.args.get("order") and any(isinstance(o.this, exp.Literal) for o in tree.args["order"].expressions):
        return sql
    keys = S._key_columns(schema, relationships)
    aliases = S._scope_tables(tree)
    proj = []
    for e in tree.expressions:
        inner = e.unalias()
        t = S._column_table(inner, aliases, schema) if isinstance(inner, exp.Column) else None
        proj.append((e, inner, t))
    labels = {t for e, inner, t in proj if t and isinstance(inner, exp.Column) and _LABEL.search(inner.name)
              and (t.lower(), inner.name.lower()) not in keys}
    keep = []
    dropped = False
    for e, inner, t in proj:
        if t and t in labels and isinstance(inner, exp.Column) and (t.lower(), inner.name.lower()) in keys:
            dropped = True
            continue
        keep.append(e)
    if not dropped or not keep:
        return sql
    tree.set("expressions", keep)
    return tree.sql(dialect=dialect or None)


_HOW_MANY_HAVE = re.compile(r"(?i)\bhow many\s+([a-z][a-z-]+)\b.*\b(more than|over|at least|fewer than|less than|exactly)\s+\d+")


def count_entities_not_records(sql: str, question: str, schema, dialect: str | None = None) -> str:
    """SELECT COUNT(*) FROM bkg WHERE flt_id IN (SELECT flt_id FROM bkg GROUP BY flt_id HAVING COUNT(*) > 5) for "how many flights
    have more than 5 bookings": the outer COUNT(*) counts the bookings of those flights, the question counts the flights. When the
    outer table is the subquery's table and the IN column is its grouping column, the count becomes COUNT(DISTINCT that column),
    unless the counted noun names the outer table's own records."""
    m = _HOW_MANY_HAVE.search(question or "")
    if not m:
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or tree.args.get("group") or len(tree.expressions) != 1 or tree.args.get("joins"):
        return sql
    cnt = tree.expressions[0].unalias()
    frm = tree.args.get("from_") or tree.args.get("from")
    where = tree.args.get("where")
    if not (isinstance(cnt, exp.Count) and isinstance(cnt.this, exp.Star)) or frm is None or where is None:
        return sql
    cond = where.this
    if not isinstance(cond, exp.In) or not isinstance(cond.this, exp.Column):
        return sql
    sub = cond.args.get("query")
    sub = sub.this if isinstance(sub, exp.Subquery) else sub
    if not isinstance(sub, exp.Select) or not sub.args.get("having") or not sub.args.get("group"):
        return sql
    sfrm = sub.args.get("from_") or sub.args.get("from")
    if sfrm is None or not isinstance(sfrm.this, exp.Table) or not isinstance(frm.this, exp.Table) or \
            sfrm.this.name.lower() != frm.this.name.lower():
        return sql
    gcols = [g for g in sub.args["group"].expressions if isinstance(g, exp.Column)]
    if len(gcols) != 1 or gcols[0].name.lower() != cond.this.name.lower():
        return sql
    noun = m.group(1)
    toks = [x for x in re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", frm.this.name).lower()) if x]
    if any(S._word_matches_token(noun, x) for x in toks):
        return sql                                                     # "how many bookings ..." counts the records themselves
    tree.expressions[0].replace(exp.Count(this=exp.Distinct(expressions=[cond.this.copy()])))
    return tree.sql(dialect=dialect or None)
