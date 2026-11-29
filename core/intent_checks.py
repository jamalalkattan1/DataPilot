"""Business-intent checks on generated SQL (root cause 3).

Generated SQL can run, return a complete result, and still answer a different business question. These checks compare what the
question asks for with what the statement computes, using the question's words, the statement's structure, the schema and (for one
check) a bounded read-only count. Each returns plain findings that drive one repair round, like the other semantic checks
(text_to_sql treats them as soft findings: a failed repair keeps the first SQL with a "Check this answer" warning).

  entity scope   the question asks which / what entities ("customers who spent the most"), but the statement returns one total over
                 all records (an aggregate without GROUP BY and without the entity's key)
  time grain     the question asks for yearly / monthly / quarterly / weekly / daily figures, but the statement does not group by a
                 date part
  entity label   a per-group result is keyed by a code that refers to another table with a readable name, which the question names,
                 and that name is not shown
  sales measure  the question is about sales / revenue / purchases / best-selling, but no table that records transactions (a money
                 column together with a quantity or a date) is read
  zero groups    "for each X" counted from the table of X's rows only, so X without rows is missing (core/result_completeness)

`relax_masked_grouping()` is a rewrite, not a check: a masked column grouped next to its own table's key adds nothing to the grouping
(one row per key already), so it is dropped from GROUP BY and stays a plain, masked output column. This removes refusals that were
caused only by the grouping, without allowing any value of the masked column to be grouped, filtered, sorted or compared.
SQLite only (it accepts non-aggregated columns that depend on a grouped key)."""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from core.rag import lexicon

_ENTITY_Q = [
    re.compile(r"(?i)\b(?:which|what)\s+([a-z]+)"),
    re.compile(r"(?i)\b([a-z]+)\s+(?:who|that|which)\s+(?:spent|bought|purchased|made|have|has|had|generated|sold|placed|received|earned)\b"),
    re.compile(r"(?i)\b(?:top|bottom)\s+(?:\d+\s+|[a-z]+\s+)?([a-z]+)"),
    re.compile(r"(?i)\bthe\s+([a-z]+)\s+(?:with|having|that has|who has)\s+the\s+(?:most|highest|largest|lowest|fewest|least|biggest|smallest)"),
    re.compile(r"(?i)\b(?:best|worst)[- ](?:selling|performing)\s+([a-z]+)"),
    re.compile(r"(?i)\b([a-z]+)\s+(?:generating|producing|with)\s+the\s+(?:most|highest|largest|lowest)\b"),
]
_GRAIN = {"year": re.compile(r"(?i)\b(yearly|annual(?:ly)?|per year|by year|each year|year[- ]by[- ]year|year over year)\b"),
          "month": re.compile(r"(?i)\b(monthly|per month|by month|each month|month[- ]by[- ]month)\b"),
          "quarter": re.compile(r"(?i)\b(quarterly|per quarter|by quarter|each quarter)\b"),
          "week": re.compile(r"(?i)\b(weekly|per week|by week|each week)\b"),
          "day": re.compile(r"(?i)\b(daily|per day|by day|each day)\b")}
_DATE_PART_FUNCS = (exp.TimeToStr, exp.Year, exp.Month, exp.Quarter, exp.Week, exp.Day, exp.DateTrunc, exp.TimestampTrunc,
                    exp.Extract, exp.Date, exp.StrToTime, exp.Substring)
_SALES = re.compile(r"(?i)\b(sales|sold|best[- ]selling|top[- ]selling|revenue|turnover|purchased|bought|spent|spend\w*)\b")
_EACH = re.compile(r"(?i)\b(each|every|per|for all)\b")
_LABEL_WORDS = {"name", "title", "label", "description", "caption"}
_QTY_WORDS = {"quantity", "qty", "units", "unit_count", "pieces", "volume"}
_DATE_TYPE = re.compile(r"(?i)date|time")


def _words(name: str) -> set:
    return {lexicon.singularize(w) for w in lexicon.split_words(name) if w}


def _table_for_noun(noun: str, schema) -> str | None:
    n = lexicon.singularize((noun or "").lower())
    if len(n) < 3:
        return None
    hits = [t for t in schema.tables if n in _words(t.split(".")[-1]) and len(_words(t.split(".")[-1])) <= 2]
    exact = [t for t in hits if lexicon.singularize(t.split(".")[-1].lower()) == n]
    return (exact or hits or [None])[0]


def _parse(sql, dialect):
    try:
        return sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        return None


def _aliases(select) -> dict:
    return {(t.alias or t.name).lower(): t.name for t in select.find_all(exp.Table)}


def _real(schema, name):
    return {t.lower(): t for t in schema.tables}.get(str(name or "").lower())


def _referenced(tree, schema) -> set:
    return {r for r in (_real(schema, t.name) for t in tree.find_all(exp.Table)) if r}


def entity_scope_findings(sql: str, question: str, schema, dialect: str | None = None) -> list[str]:
    tree = _parse(sql, dialect)
    if not isinstance(tree, exp.Select) or tree.args.get("group"):
        return []
    if not any(isinstance(i.this if isinstance(i, exp.Alias) else i, exp.AggFunc) for i in tree.expressions):
        return []
    for pat in _ENTITY_Q:
        for m in pat.finditer(question or ""):
            table = _table_for_noun(m.group(1), schema)
            if not table:
                continue
            pk = (schema.tables[table].get("primary_key") or [None])[0]
            shown = {c.name.lower() for c in tree.find_all(exp.Column)}
            if pk and pk.lower() in shown:
                return []
            return [f"The question asks which {m.group(1).lower()} (one answer per {table} record), but the query returns a single total "
                    f"over all records. Group by {table}.{pk or 'its key'}, show what identifies each {table}, and order by the measure."]
    return []


_DATE_FUNC_NAMES = {"strftime", "date", "datetime", "julianday", "year", "month", "quarter", "week", "day", "extract", "date_trunc",
                    "to_char", "date_format", "datepart", "substr", "substring"}


def _has_date_part(node) -> bool:
    for n in node.walk():
        n = n[0] if isinstance(n, tuple) else n
        if isinstance(n, _DATE_PART_FUNCS):
            return True
        if isinstance(n, exp.Anonymous) and str(n.this).lower() in _DATE_FUNC_NAMES:
            return True
    return False


def time_grain_findings(sql: str, question: str, schema, dialect: str | None = None) -> list[str]:
    grains = [g for g, p in _GRAIN.items() if p.search(question or "")]
    if not grains:
        return []
    tree = _parse(sql, dialect)
    if tree is None:
        return []
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None or not list(select.find_all(exp.AggFunc)):
        return []
    group = select.args.get("group")
    if group and any(_has_date_part(g) for g in group.expressions):
        return []
    if group:      # a grouped output alias may itself be the date part (GROUP BY yr)
        outs = {i.alias.lower(): i.this for i in select.expressions if isinstance(i, exp.Alias)}
        for g in group.expressions:
            target = outs.get(g.name.lower()) if isinstance(g, exp.Column) and not g.table else None
            if target is not None and _has_date_part(target):
                return []
    return [f"The question asks for {grains[0]}ly figures, but the query does not group by the {grains[0]} of a date. Add the {grains[0]} "
            f"of the relevant date column (e.g. strftime('%Y', date) for years in SQLite) to the SELECT and the GROUP BY."]


def _fk_parent(schema, relationships, table, column):
    for info_t, info in schema.tables.items():
        if info_t.lower() != table.lower():
            continue
        for fk in info.get("foreign_keys") or []:
            if str(fk.get("column")).lower() == column.lower():
                return fk.get("ref_table")
    for r in relationships or []:
        if str(r.get("child_table", "")).lower() == table.lower() and str(r.get("child_column", "")).lower() == column.lower():
            return r.get("parent_table")
    return None


def entity_label_findings(sql: str, question: str, schema, dialect: str | None = None, relationships: list | None = None) -> list[str]:
    tree = _parse(sql, dialect)
    select = tree if isinstance(tree, exp.Select) else None
    if select is None or not select.args.get("group"):
        return []
    aliases = _aliases(select)
    used = _referenced(select, schema)
    qwords = _words(question or "")
    out = []
    for g in select.args["group"].expressions:
        if not isinstance(g, exp.Column):
            continue
        table = _real(schema, aliases.get((g.table or "").lower())) if g.table else (next(iter(used)) if len(used) == 1 else None)
        if not table:
            continue
        parent = _real(schema, _fk_parent(schema, relationships, table, g.name))
        if not parent or parent in used:
            continue
        labels = [c["name"] for c in schema.tables[parent].get("columns", []) if _words(c["name"]) & _LABEL_WORDS]
        if labels and _words(parent) & qwords:
            out.append(f"The result is grouped by {table}.{g.name}, a code of {parent}, but the question asks about {parent}: join {parent} "
                       f"and show its {labels[0]} next to the code.")
    return out[:2]


def _is_transaction_table(info) -> bool:
    from core import financial_checks
    cols = info.get("columns", [])
    money = any(financial_checks.is_money_column(c["name"]) for c in cols)
    qty = any(_words(c["name"]) & _QTY_WORDS for c in cols)
    dated = any(_DATE_TYPE.search(str(c.get("type") or "")) or _words(c["name"]) & {"date", "time", "dt", "at", "on"} for c in cols)
    return money and (qty or dated)


def sales_measure_findings(sql: str, question: str, schema, dialect: str | None = None) -> list[str]:
    if not _SALES.search(question or ""):
        return []
    tree = _parse(sql, dialect)
    if tree is None or not list(tree.find_all(exp.AggFunc)):
        return []        # the check verifies where a computed measure comes from; a plain listing computes none
    used = _referenced(tree, schema)
    if not used or any(_is_transaction_table(schema.tables[t]) for t in used):
        return []
    candidates = [t for t, info in schema.tables.items() if _is_transaction_table(info)]
    if not candidates:
        return []
    return [f"The question is about sales, but the query reads only {', '.join(sorted(used))}, which record no sales. Use the table that "
            f"records each sale (for example {', '.join(candidates[:3])}) and compute the measure from it."]


def unaggregated_ranking_findings(sql: str, question: str, schema, dialect: str | None = None,
                                  relationships: list | None = None) -> list[str]:
    """A sales ranking of entities ("tracks generating the highest revenue") that sorts the individual sale rows instead of each
    entity's total: one entity appears once per sale and the order is by single sales, not by the entity's revenue."""
    if not _SALES.search(question or ""):
        return []
    tree = _parse(sql, dialect)
    if not isinstance(tree, exp.Select) or tree.args.get("group") or list(tree.find_all(exp.AggFunc)):
        return []
    if not tree.args.get("order") or tree.args.get("limit") is None:
        return []
    aliases = _aliases(tree)
    outs = {i.alias.lower(): i.this for i in tree.expressions if isinstance(i, exp.Alias)}
    order_tables = set()
    for o in tree.args["order"].expressions:
        e = o.this
        e = outs.get(e.name.lower(), e) if isinstance(e, exp.Column) and not e.table else e
        for c in e.find_all(exp.Column) if not isinstance(e, exp.Column) else [e]:
            t = _real(schema, aliases.get((c.table or "").lower())) if c.table else None
            if t:
                order_tables.add(t)
    shown = {_real(schema, aliases.get((c.table or "").lower())) for i in tree.expressions for c in i.find_all(exp.Column) if c.table}
    shown.discard(None)
    for child in order_tables:
        for parent in shown - {child}:
            if _fk_parent(schema, relationships, child, next((fk.get("column") for fk in schema.tables[child].get("foreign_keys") or []
                                                               if str(fk.get("ref_table")).lower() == parent.lower()), "")) or any(
                    str(r.get("child_table", "")).lower() == child.lower() and str(r.get("parent_table", "")).lower() == parent.lower()
                    for r in relationships or []):
                return [f"The ranking sorts single {child} rows, so a {parent} appears once per {child} row. Group by the {parent} key "
                        f"and SUM the measure per {parent}, then order by that total."]
    return []


def zero_group_findings(sql: str, question: str, schema, engine, dialect: str | None = None, relationships: list | None = None,
                        protection=None) -> list[str]:
    if not _EACH.search(question or "") or engine is None:
        return []
    tree = _parse(sql, dialect)
    if not isinstance(tree, exp.Select):
        return []
    from core import result_completeness
    lim = result_completeness._limit_value(tree)
    if lim is not None and (lim in result_completeness._requested_counts(question) or result_completeness._RANK.search(question or "")):
        return []        # a requested top-N is not expected to list every entity (the appended row cap is not such a limit)
    rels = list(relationships or [])
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys") or []:
            rels.append({"child_table": t, "child_column": fk.get("column"), "parent_table": fk.get("ref_table"),
                         "parent_column": fk.get("ref_column")})
    missing = result_completeness._missing_groups(engine, tree, rels, schema, dialect, 10, protection)
    if not missing:
        return []
    return [f"The question asks about each {missing['parent']}, but {missing['missing']} of {missing['parents']} {missing['parent']} records have "
            f"no {missing['child']} rows and are left out. Start FROM {missing['parent']} and LEFT JOIN {missing['child']} so they appear with 0."]


def findings(sql, question, schema, engine, dialect=None, relationships=None, protection=None) -> list[str]:
    # time grain is reported as a warning only (warnings()), not repaired: the project's temporal research keeps grain findings
    # warning-only (core/planning/temporal_checks.py, TEMPORAL_PHASE_A_REPORT)
    out = []
    for f in (lambda: entity_scope_findings(sql, question, schema, dialect),
              lambda: entity_label_findings(sql, question, schema, dialect, relationships),
              lambda: sales_measure_findings(sql, question, schema, dialect),
              lambda: unaggregated_ranking_findings(sql, question, schema, dialect, relationships),
              lambda: zero_group_findings(sql, question, schema, engine, dialect, relationships, protection)):
        try:
            out += f()
        except Exception:  # noqa: BLE001 - a check that cannot run says nothing
            continue
    return out


def warnings(sql, question, schema, dialect=None) -> list[str]:
    """Intent problems that are disclosed but never repaired."""
    try:
        return ["Check this answer: " + w for w in time_grain_findings(sql, question, schema, dialect)]
    except Exception:  # noqa: BLE001
        return []


def relax_masked_grouping(sql: str, schema, dialect: str | None, protected) -> str:
    """Drops masked columns from GROUP BY when the same table's single-column key is grouped too (SQLite only)."""
    if (dialect or "sqlite") != "sqlite" or protected is None:
        return sql
    tree = _parse(sql, dialect)
    if tree is None:
        return sql
    changed = False
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        if not group:
            continue
        aliases = _aliases(select)
        keyed = set()
        for g in group.expressions:
            if isinstance(g, exp.Column):
                table = _real(schema, aliases.get((g.table or "").lower())) if g.table else None
                pk = (schema.tables.get(table) or {}).get("primary_key") or [] if table else []
                if table and len(pk) == 1 and pk[0].lower() == g.name.lower():
                    keyed.add((g.table or "").lower())
        keep = []
        for g in group.expressions:
            if isinstance(g, exp.Column) and g.table and g.table.lower() in keyed:
                table = _real(schema, aliases.get(g.table.lower()))
                pk = (schema.tables.get(table) or {}).get("primary_key") or []
                if g.name.lower() != str(pk[0]).lower() and protected(table, g.name):
                    changed = True
                    continue
            keep.append(g)
        if changed:
            group.set("expressions", keep)
    return tree.sql(dialect=dialect or None) if changed else sql
