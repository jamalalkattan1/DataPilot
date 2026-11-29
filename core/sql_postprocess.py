"""OPT-6 candidates (2026-11-28): deterministic post-processing of generated SQL, measured offline before any adoption
(scratchpad/opt2/simulate.py: every changed answer is executed and judged with the harness's strict comparison).

drop_unrequested_code_filters: with the stored codes visible (OPT-1) the model sometimes adds an equality filter on a status / flag /
type column that the question never mentions (tknSts = 'A', vrfdFlag = 'Y', finalFlag = 'Y'). A top-level AND condition
`column = 'code'` (or IN a list of codes) is dropped when neither the code nor the column's own words relate to any word of the
question. Words that also name the column's table (the entity) and generic attribute words (status, flag, type, code) do not count
as the column's own words.

ungroup_aggregated_columns: GROUP BY a column that the same query aggregates (GROUP BY dspAmt, caseTyp with AVG(dspAmt)) makes every
group a single value; the column is removed from GROUP BY and from the plain SELECT list."""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from core.rag import abbrev, lexicon

_GENERIC = {"status", "state", "flag", "flg", "fl", "code", "cd", "type", "typ", "ind", "indicator", "sts", "kind", "category",
            "class", "cls", "id", "no", "nbr", "num", "number", "is", "has"}
_STOP = {"how", "many", "what", "which", "who", "the", "and", "for", "with", "are", "was", "were", "has", "have", "had", "been",
         "each", "all", "per", "show", "give", "total", "number", "average", "count", "list", "that", "this", "their", "there",
         "from", "into", "they", "them", "its", "any", "did", "does", "made", "make"}


def _qwords(question: str) -> set:
    return {lexicon.singularize(w.lower()) for w in re.findall(r"[A-Za-z]{2,}", question or "")} - _STOP


def _related(token: str, words: set) -> bool:
    t = token.lower()
    if not t:
        return False
    for w in words:
        if t == w or w.startswith(t) or (len(t) >= 4 and len(w) >= 4 and (t.startswith(w[:4]) or w.startswith(t[:4]))):
            return True
        if len(t) >= 3 and abbrev.ortho(t, w) >= 0.75:
            return True
    return False


def _ident_words(name: str) -> set:
    out = set()
    for tok in lexicon.identifier_tokens(name or ""):
        out.add(tok.lower())
        for w in (lexicon.expand_identifier(tok) or []):
            out.update(x.lower() for x in str(w).split())
    return {w for w in out if len(w) >= 2}


def _conjuncts(node):
    if isinstance(node, exp.And):
        return _conjuncts(node.left) + _conjuncts(node.right)
    if isinstance(node, exp.Paren) and isinstance(node.this, exp.And):
        return _conjuncts(node.this)
    return [node]


def _code_condition(c):
    """(column, [codes]) for `col = 'x'` or `col IN ('x', 'y')` with short string codes; else None."""
    if isinstance(c, exp.EQ):
        col, lit = (c.left, c.right) if isinstance(c.left, exp.Column) else (c.right, c.left)
        if isinstance(col, exp.Column) and isinstance(lit, exp.Literal) and lit.is_string and 0 < len(lit.name) <= 10:
            return col, [lit.name]
    if isinstance(c, exp.In) and isinstance(c.this, exp.Column) and c.expressions \
            and all(isinstance(e, exp.Literal) and e.is_string and 0 < len(e.name) <= 10 for e in c.expressions):
        return c.this, [e.name for e in c.expressions]
    return None


def _table_of(col: exp.Column, select: exp.Select, schema) -> str | None:
    alias = {}
    for t in select.find_all(exp.Table):
        alias[(t.alias_or_name or t.name).lower()] = t.name
    tq = (col.table or "").lower()
    if tq and tq in alias:
        return alias[tq]
    names = [t for t in alias.values() if t in schema.tables
             and any(c["name"].lower() == col.name.lower() for c in schema.tables[t]["columns"])]
    return names[0] if len(names) == 1 else None


def drop_unrequested_code_filters(sql: str, question: str, schema, dialect: str = "sqlite") -> str:
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001
        return sql
    sel = tree if isinstance(tree, exp.Select) else None
    if sel is None or sel.args.get("where") is None:
        return sql
    words = _qwords(question)
    conds = _conjuncts(sel.args["where"].this)
    keep, dropped = [], False
    for c in conds:
        cc = _code_condition(c)
        if cc is None:
            keep.append(c)
            continue
        col, codes = cc
        table = _table_of(col, sel, schema)
        own = _ident_words(col.name) - _GENERIC - (_ident_words(table) if table else set())
        related = any(_related(x, words) for code in codes for x in re.findall(r"[A-Za-z]+", code) or [code]) or \
            any(_related(w, words) for w in own)
        if related:
            keep.append(c)
        else:
            dropped = True
    if not dropped:
        return sql
    if keep:
        new_where = keep[0]
        for c in keep[1:]:
            new_where = exp.and_(new_where, c)
        sel.set("where", exp.Where(this=new_where))
    else:
        sel.set("where", None)
    return tree.sql(dialect=dialect)


def ungroup_aggregated_columns(sql: str, question: str, schema, dialect: str = "sqlite") -> str:
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001
        return sql
    if not isinstance(tree, exp.Select) or tree.args.get("group") is None:
        return sql
    agg_cols = {c.sql().lower() for a in tree.find_all(exp.AggFunc) for c in a.find_all(exp.Column)}
    group = tree.args["group"].expressions
    bad = [g for g in group if isinstance(g, exp.Column) and g.sql().lower() in agg_cols]
    if not bad or len(bad) == len(group):
        return sql
    tree.args["group"].set("expressions", [g for g in group if g not in bad])
    bad_sql = {g.sql().lower() for g in bad}
    tree.set("expressions", [e for e in tree.expressions
                             if not (isinstance(e, exp.Column) and e.sql().lower() in bad_sql)])
    return tree.sql(dialect=dialect)
