"""Query grain and unit analysis: what a query counts, at which grain, in which unit - and whether that matches the question.

Root Cause C (internal design notes (not published)): SQL that runs but answers something else. Instead of one pattern
per shape seen before, every SELECT scope is analysed once:
  * join graph over table ALIASES (self-joins included) with the uniqueness of each join side (declared keys, then a bounded
    read-only probe); a table's rows are MULTIPLIED when a join path from it reaches a non-unique side
  * group grain (a unique key of a table among the GROUP BY keys), aggregate inputs, output grain
  * units of expressions from column meaning (money, quantity, size, duration, identifier) and of grouped date parts
Invariants (each finding is CERTAIN: derived from the structure, the keys and the data, never from a guess):
  I1  a COUNT of the entity the question counts, over rows the joins multiply            (SUM/AVG: sql_semantics_check)
  I2  a COUNT per group of one row (grouped by a table's key, nothing multiplies it): always 1
  I3  a list of one table's rows that the joins repeat - confirmed on the returned rows (result_findings)
  I4  a plural ranking question ("which Xs ... the most", no number) cut to one row
  I5  an aggregate whose unit is invalid (price x bytes, a sum of identifiers) or not the measure the question names
  I6  a different explicit date unit than the question asks for (months for "each quarter")
No table, column, value or question of any particular database is known here: only SQL structure, keys, data and general
English. Unknown uniqueness or unknown units never produce a finding."""
from __future__ import annotations

import logging
import re

import sqlglot
from sqlglot import exp

log = logging.getLogger(__name__)

_SUPERLATIVE = re.compile(r"(?i)\b(most|highest|largest|biggest|greatest|top|best|least|lowest|fewest|smallest|worst|longest|"
                          r"shortest|oldest|newest|earliest|latest|cheapest)\b")
_SINGULAR_AUX = {"is", "was", "has", "does"}
_PLURAL_AUX = {"are", "were", "have", "do"}
_STOP = {"the", "of", "in", "on", "by", "with", "for", "to", "from", "at", "a", "an", "and", "or", "that", "which", "who", "whose"}
_NOT_PLURAL_ENDINGS = ("ss", "us", "is", "ics")
# phrases that count an entity: "how many X", "number / no. / # of X", "percentage / proportion / share / ratio of X", "count X"
_COUNT_NOUN = re.compile(r"(?i)(?:\bhow many|\bnumber of|\bno\.? of|#\s*of|\bnum of|\bcount of|\bcount the|\bcount|\bpercentage of|"
                         r"\bpercent of|\bproportion of|\bshare of|\bratio of|\bfraction of)\s+((?:[a-z-]+\s+){0,2}[a-z-]+)")
_MONEY_Q = re.compile(r"(?i)\b(revenue|sales|turnover|income|earn(?:s|ed|ings)?|spent|spend(?:ing)?|paid|amount|value of sales|money)\b")
_SIZE = {"byte", "bytes", "size", "kb", "mb", "gb", "filesize", "kilobytes", "megabytes"}
_DURATION = {"millisecond", "milliseconds", "ms", "second", "seconds", "secs", "sec", "minute", "minutes", "mins", "hour", "hours",
             "duration"}
_QUANTITY = {"quantity", "qty", "units", "unit_count", "count", "pieces", "volume"}
_GRAIN_ORDER = ["day", "week", "month", "quarter", "year"]


def _words(name: str) -> set:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    return {w for w in re.split(r"[^a-z0-9]+", s.lower()) if w}


def _parse(sql: str, dialect: str | None):
    try:
        return sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001 - unparsable SQL is the validator's business
        return None


# ------------------------------------------------------------------------------------------------------------ structure
def _sources(select: exp.Select) -> dict:
    """alias -> real table name for this scope (derived tables are not real tables and are left out)."""
    out = {}
    frm = select.args.get("from_") or select.args.get("from")
    nodes = ([frm.this] if frm is not None else []) + [j.this for j in select.args.get("joins") or []]
    for s in nodes:
        if isinstance(s, exp.Table) and s.name:
            out[(s.alias_or_name or s.name).lower()] = s.name
    return out


def _owner(col: exp.Column, aliases: dict, schema) -> str | None:
    """The alias a column belongs to (qualified, or the one alias whose table has the column)."""
    if col.table:
        a = col.table.lower()
        return a if a in aliases else None
    owners = [a for a, t in aliases.items()
              if any(c["name"].lower() == col.name.lower() for c in (schema.tables.get(t) or {}).get("columns", []))]
    return owners[0] if len(owners) == 1 else None


def _edges(select: exp.Select, aliases: dict, schema) -> list:
    """(alias_a, col_a, alias_b, col_b) for every equality between columns of two aliases of this scope (ON and WHERE)."""
    conds = [j.args.get("on") for j in select.args.get("joins") or [] if j.args.get("on") is not None]
    where = select.args.get("where")
    if where is not None:
        conds.append(where.this)
    out = []
    for cond in conds:
        for eq in cond.find_all(exp.EQ):
            if eq.find_ancestor(exp.Select) is not select:
                continue
            if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                a, b = _owner(eq.left, aliases, schema), _owner(eq.right, aliases, schema)
                if a and b and a != b:
                    out.append((a, eq.left.name, b, eq.right.name))
    return out


def _unique(engine, schema, table: str, column: str):
    from core import sql_semantics_check
    try:
        return sql_semantics_check._is_unique(engine, schema, table, column)
    except Exception:  # noqa: BLE001
        return None


def multiplied_by(alias: str, aliases: dict, edges: list, engine, schema):
    """(True, other_alias, other_column) when a join path from `alias` reaches a non-unique side; (False, ...) when every side on
    the paths is unique; (None, ...) when a uniqueness is unknown."""
    seen, frontier, unknown = {alias}, [alias], None
    while frontier:
        cur = frontier.pop()
        for a, ac, b, bc in edges:
            for src, other, other_col in ((a, b, bc), (b, a, ac)):
                if src != cur or other in seen:
                    continue
                u = _unique(engine, schema, aliases[other], other_col)
                if u is False:
                    return True, other, other_col
                if u is None:
                    unknown = (other, other_col)
                    continue
                seen.add(other)
                frontier.append(other)
    return (None, *unknown) if unknown else (False, None, None)


def _declared_unique(schema, table: str, column: str) -> bool:
    """Unique by the schema itself: the single-column primary key, a single-column unique constraint or unique index."""
    info = schema.tables.get(table) or {}
    c = column.lower()
    if [x.lower() for x in info.get("primary_key") or []] == [c]:
        return True
    for u in list(info.get("unique_constraints") or []) + [i for i in info.get("indexes") or [] if i.get("unique")]:
        cols = u.get("column_names") or u.get("columns") or []
        if [str(x).lower() for x in cols] == [c]:
            return True
    return False


def _table_key(schema, table: str) -> str | None:
    pk = (schema.tables.get(table) or {}).get("primary_key") or []
    return pk[0] if len(pk) == 1 else None


def _noun_tables(text: str, schema) -> set:
    """Tables a noun phrase names (singular/plural forms of table-name words)."""
    words = {w.lower() for w in re.findall(r"[A-Za-z]+", text or "")}
    forms = set()
    for w in words:
        forms |= {w, w[:-1] if w.endswith("s") else w, w[:-2] if w.endswith("es") else w, w[:-3] + "y" if w.endswith("ies") else w}
    out = set()
    for t in schema.tables:
        tw = _words(t)
        if tw and tw & forms and len(tw & forms) == len(tw - {"tbl", "t"}):
            out.add(t)
    return out


def counted_tables(question: str, schema) -> set:
    out = set()
    for m in _COUNT_NOUN.finditer(question or ""):
        out |= _noun_tables(m.group(1), schema)
    return out


# ------------------------------------------------------------------------------------------------------------ I1, I2
PROBE_SECONDS = 8
PROBE_ROWS = 2000


def _rows(engine, sql: str):
    from core import db_connector
    with db_connector.read_only_connection(engine, PROBE_SECONDS) as conn:
        res = conn.exec_driver_sql(db_connector.limit_select(engine, f"SELECT * FROM ({sql}) AS _q", PROBE_ROWS)).fetchall()
    return sorted(tuple(round(v, 6) if isinstance(v, float) else str(v) for v in r) for r in res)


def _differs_with_distinct(engine, sql: str, count_node, dialect) -> bool:
    """Data confirmation of a structural fan-out: the same query with COUNT(DISTINCT x) gives other results. Unknown (probe
    failed) counts as 'differs' only when the structure is certain - here it returns True so the finding stands."""
    if engine is None:
        return True
    tree = _parse(sql, dialect)
    if tree is None:
        return True
    target = count_node.sql()
    changed = False
    for c in tree.find_all(exp.Count):
        if c.sql() == target and not isinstance(c.this, exp.Distinct):
            c.set("this", exp.Distinct(expressions=[c.this.copy()]))
            changed = True
    if not changed:
        return True
    try:
        return _rows(engine, sql) != _rows(engine, tree.sql(dialect=dialect or None))
    except Exception as exc:  # noqa: BLE001
        log.info("fan-out confirmation probe skipped: %s", type(exc).__name__)
        return True


def count_target(c: exp.Count):
    """The column a COUNT counts: COUNT(x), or the single value column of COUNT(CASE WHEN ... THEN x [ELSE NULL] END)."""
    arg = c.this
    if isinstance(arg, exp.Column):
        return arg
    if isinstance(arg, exp.Case):
        vals = [i.args.get("true") for i in arg.args.get("ifs") or []]
        default = arg.args.get("default")
        if default is not None and not isinstance(default, exp.Null):
            vals.append(default)
        cols = [v for v in vals if isinstance(v, exp.Column)]
        if cols and len(cols) == len(vals) and len({(x.table or "", x.name) for x in cols}) == 1:
            return cols[0]
    return None


def _count_findings(tree, question: str, schema, engine, sql_text: str = "", dialect: str | None = None) -> list:
    out = []
    asked = counted_tables(question, schema)
    for select in tree.find_all(exp.Select):
        aliases = _sources(select)
        if not aliases:
            continue
        edges = _edges(select, aliases, schema)
        counts = [c for c in select.find_all(exp.Count) if c.find_ancestor(exp.Select) is select]
        if not counts:
            continue
        # I1: COUNT(T.x) (not DISTINCT) of the entity the question counts, while T's rows are multiplied by a join
        for c in counts:
            if isinstance(c.this, exp.Distinct):
                continue
            arg = count_target(c)
            if arg is None:
                continue
            a = _owner(arg, aliases, schema)
            if a is None:
                continue
            alias_out = c.parent.alias if isinstance(c.parent, exp.Alias) else ""
            if aliases[a] not in asked and aliases[a] not in _noun_tables(alias_out, schema):
                continue
            mult, other, ocol = multiplied_by(a, aliases, edges, engine, schema) if edges else (False, None, None)
            key = _table_key(schema, aliases[a])
            if mult and key and arg.name.lower() == key.lower():
                continue          # COUNT(T.key): repaired deterministically by rewrite_entity_counts, not a finding
            if mult and sql_text and not _differs_with_distinct(engine, sql_text, c, dialect):
                continue          # filters leave one joined row per record here (e.g. one attribute row per hero): no fan-out in effect
            if mult:
                key = key or arg.name
                out.append(("I1", f"Fan-out: {aliases[a]} rows are repeated by the join to {aliases[other]} (several {aliases[other]} rows "
                                  f"per {aliases[a]} on {aliases[other]}.{ocol}), so {c.sql()} counts {aliases[other]} rows, not "
                                  f"{aliases[a]} records. Count COUNT(DISTINCT {a}.{key}) or count {aliases[a]} in a subquery "
                                  "before joining."))
        # I2: grouped by a table's own unique key, nothing multiplies that table: every group is one row, every COUNT is 1
        group = select.args.get("group")
        if not group:
            continue
        for g in group.find_all(exp.Column):
            a = _owner(g, aliases, schema)
            # declared uniqueness only: a column that merely happens to be unique in today's data (one client per country)
            # gives a correct count of 1 per group - that is a fact about the data, not a degenerate query
            if a is None or not _declared_unique(schema, aliases[a], g.name):
                continue
            mult = multiplied_by(a, aliases, edges, engine, schema)[0] if edges else False
            if mult is False and not any(isinstance(c.this, exp.Distinct) for c in counts):
                out.append(("I2", f"Each group is a single {aliases[a]} row (grouped by its key {a}.{g.name}, and no join repeats it), so "
                                  f"{counts[0].sql()} is 1 in every group and cannot rank or count anything. Join the rows that "
                                  f"should be counted (for example the rows that refer to {aliases[a]}) and count those per "
                                  f"{aliases[a]}."))
                break
    return out[:2]


def rewrite_entity_counts(sql: str, question: str, schema, engine, dialect: str | None) -> str:
    """I1 repaired deterministically where it is provably the intent: COUNT(T.key) of the counted entity T becomes
    COUNT(DISTINCT T.key) (the key is never NULL, so only the repetition changes)."""
    tree = _parse(sql, dialect)
    if tree is None:
        return sql
    asked = counted_tables(question, schema)
    changed = False
    for select in tree.find_all(exp.Select):
        aliases = _sources(select)
        edges = _edges(select, aliases, schema) if aliases else []
        if not edges:
            continue
        for c in list(select.find_all(exp.Count)):
            if c.find_ancestor(exp.Select) is not select or isinstance(c.this, exp.Distinct):
                continue
            target = count_target(c)
            if target is None:
                continue
            a = _owner(target, aliases, schema)
            if a is None:
                continue
            alias_out = c.parent.alias if isinstance(c.parent, exp.Alias) else ""
            if aliases[a] not in asked and aliases[a] not in _noun_tables(alias_out, schema):
                continue
            if _table_key(schema, aliases[a]) is None or target.name.lower() != _table_key(schema, aliases[a]).lower():
                continue
            if multiplied_by(a, aliases, edges, engine, schema)[0]:
                c.set("this", exp.Distinct(expressions=[c.this.copy()]))
                changed = True
    return tree.sql(dialect=dialect or None) if changed else sql


# ------------------------------------------------------------------------------------------------------------ I4
def plural_ranking(question: str) -> bool:
    """'which/what <plural noun> ... most' without a number: the question asks for several ranked answers."""
    q = (question or "").lower()
    if not _SUPERLATIVE.search(q):
        return False
    from core import result_completeness
    if result_completeness._requested_counts(question):
        return False
    m = re.search(r"\b(which|what)\s+(.*)", q)
    if not m:
        return False
    words = re.findall(r"[a-z'&/-]+", m.group(2))[:5]
    for i, w in enumerate(words):
        if w in _SINGULAR_AUX:
            return False
        if w in _PLURAL_AUX:
            return i > 0
        if w in _STOP or _SUPERLATIVE.fullmatch(w) or "'" in w and not w.endswith("s'"):
            return False
        if w.endswith("s'") or (len(w) > 3 and w.endswith("s") and not w.endswith(_NOT_PLURAL_ENDINGS)):
            nxt = words[i + 1] if i + 1 < len(words) else ""
            # RC-26 (RC-20 full run, 2026-11-26): 'Which unit OWNS the most queues', 'Which branch HOLDS the most accounts': after
            # the subject noun, an -s word followed by an article or the superlative is the verb, not a plural subject
            if i > 0 and (nxt in ("the", "a", "an", "its", "their", "more") or _SUPERLATIVE.fullmatch(nxt or "-")):
                return False
            return nxt not in _SINGULAR_AUX
    return False


def _outer_limit_one(tree) -> bool:
    lim = tree.args.get("limit") if isinstance(tree, exp.Select) else None
    if lim is None or not tree.args.get("order"):
        return False
    e = lim.expression if isinstance(lim, exp.Limit) else lim
    return isinstance(e, exp.Literal) and str(e.this) == "1"


def rewrite_plural_ranking(sql: str, question: str, dialect: str | None) -> str:
    """I4 repaired deterministically: the ranking keeps its order and loses the one-row cut (the validator adds the row cap)."""
    if not plural_ranking(question):
        return sql
    tree = _parse(sql, dialect)
    if tree is None or not _outer_limit_one(tree):
        return sql
    tree.set("limit", None)
    return tree.sql(dialect=dialect or None)


# ------------------------------------------------------------------------------------------------------------ I5 units
def _column_unit(col: exp.Column, aliases: dict, schema) -> str | None:
    from core import financial_checks
    name = col.name
    w = _words(name)
    a = _owner(col, aliases, schema)
    t = aliases.get(a) if a else None
    if t:
        info = schema.tables.get(t) or {}
        keys = {c.lower() for c in info.get("primary_key") or []} | {str(fk.get("column") or "").lower() for fk in info.get("foreign_keys") or []}
        if name.lower() in keys:
            return "identifier"
    if w & _SIZE:
        return "size"
    if w & _DURATION:
        return "duration"
    if w & _QUANTITY:
        return "quantity"
    try:
        if financial_checks.is_money_column(name):
            return "money"
    except Exception:  # noqa: BLE001
        pass
    return None


_PER_TIME = {"hour", "hourly", "hours", "minute", "minutes", "second", "daily", "day", "per", "rate", "monthly", "weekly"}
_PER_SIZE = {"gb", "mb", "kb", "byte", "bytes", "per", "rate"}


def _per_unit_price(node, other_unit: str) -> bool:
    """A money column priced per unit of time or size (hourly_price, price_per_gb): multiplying it by that unit is an amount."""
    names = [c.name for c in node.find_all(exp.Column)] if isinstance(node, exp.Expression) else []
    words = set().union(*[_words(n) for n in names]) if names else set()
    return bool(words & (_PER_TIME if other_unit == "duration" else _PER_SIZE))


def unit(node, aliases: dict, schema) -> str | None:
    """money / quantity / size / duration / identifier / scalar / count / invalid / None (unknown)."""
    if isinstance(node, exp.Paren) or isinstance(node, exp.Alias):
        return unit(node.this, aliases, schema)
    if isinstance(node, (exp.Cast, exp.Round)) or (isinstance(node, exp.Anonymous) and str(node.this).lower() in ("round", "abs")):
        inner = node.this if not isinstance(node, exp.Anonymous) else (node.expressions[0] if node.expressions else None)
        return unit(inner, aliases, schema) if inner is not None else None
    if isinstance(node, exp.Coalesce):
        return unit(node.this, aliases, schema)
    if isinstance(node, exp.Literal):
        return "scalar"
    if isinstance(node, exp.Column):
        return _column_unit(node, aliases, schema)
    if isinstance(node, exp.Count):
        return "count"
    if isinstance(node, (exp.Sum, exp.Avg, exp.Min, exp.Max)):
        u = unit(node.this, aliases, schema)
        if u == "identifier" and isinstance(node, (exp.Sum, exp.Avg)):
            return "invalid"
        return u
    if isinstance(node, exp.Mul):
        a, b = unit(node.left, aliases, schema), unit(node.right, aliases, schema)
        if "invalid" in (a, b):
            return "invalid"
        for (x, xn), (y, yn) in (((a, node.left), (b, node.right)), ((b, node.right), (a, node.left))):
            if x == "money" and y in ("quantity", "count", "scalar"):
                return "money"                     # price x quantity, amount x 1.2
            if x == "money" and y == "identifier":
                return "invalid"                   # price x an id
            if x == "money" and y in ("size", "duration") and not _per_unit_price(xn, y):
                return "invalid"                   # price x bytes; a price per hour x hours stays valid
            if x == "money" and y in ("size", "duration"):
                return "money"
            if x == "scalar" and y is not None:
                return y
        return None                                # money x money (amount x rate) and anything unknown: no judgement
    if isinstance(node, exp.Div):
        a, b = unit(node.left, aliases, schema), unit(node.right, aliases, schema)
        if "invalid" in (a, b):
            return "invalid"
        if b == "scalar":
            return a
        if a and a == b:
            return "ratio"
        if a == "money" and b in ("quantity", "count"):
            return "money"
        return None
    if isinstance(node, (exp.Add, exp.Sub)):
        a, b = unit(node.left, aliases, schema), unit(node.right, aliases, schema)
        if "invalid" in (a, b):
            return "invalid"
        known = {x for x in (a, b) if x not in (None, "scalar")}
        if len(known) > 1 and not known <= {"quantity", "count"}:
            return "invalid"
        return known.pop() if known else ("scalar" if a == b == "scalar" else None)
    return None


def _unit_findings(tree, question: str, schema) -> list:
    out = []
    wants_money = bool(_MONEY_Q.search(question or ""))
    for select in tree.find_all(exp.Select):
        aliases = _sources(select)
        if not aliases:
            continue
        for e in select.expressions:
            aggs = [a for a in e.find_all(exp.Sum, exp.Avg) if a.find_ancestor(exp.Select) is select]
            if not aggs:
                continue
            u = unit(e, aliases, schema)
            if u == "invalid":
                cols = sorted({f"{c.name} ({_column_unit(c, aliases, schema) or 'unknown'})" for c in e.find_all(exp.Column)})
                out.append(("I5", f"{e.sql()} combines {', '.join(cols)}; these units do not form a meaningful measure (for example a price "
                                  "times a size, or a sum of identifiers). Compute the measure from columns that record it (for an "
                                  "amount: price x quantity of the rows that record each sale)."))
            elif wants_money and select is tree and u in ("size", "duration", "identifier"):
                out.append(("I5", f"The question asks for an amount of money, but {e.sql()} is measured in {u}. Compute it from the "
                                  "columns that record the money amounts."))
    return out[:1]


# ------------------------------------------------------------------------------------------------------------ I6 date grain
def _format_unit(fmt: str) -> str | None:
    f = fmt or ""
    if any(x in f for x in ("%d", "%j", "%e")):
        return "day"
    if any(x in f for x in ("%W", "%U", "%V", "%u", "%w")):
        return "week"
    if any(x in f for x in ("%m", "%b", "%B")):
        return "month"
    if any(x in f for x in ("%Y", "%y", "%G")):
        return "year"
    return None


def date_units(node) -> set:
    """Units of the date parts in an expression; a month part inside arithmetic dividing by 3 is a quarter."""
    out = set()
    for n in node.walk():
        n = n[0] if isinstance(n, tuple) else n
        u = None
        if isinstance(n, exp.TimeToStr):
            u = _format_unit(str(getattr(n.args.get("format"), "this", n.args.get("format")) or ""))
        elif isinstance(n, (exp.DateTrunc, exp.TimestampTrunc)):
            u = str(getattr(n.args.get("unit"), "this", n.args.get("unit")) or "").lower().strip("'") or None
        elif isinstance(n, exp.Extract):
            u = str(getattr(n.this, "this", n.this) or "").lower() or None
        elif isinstance(n, exp.Substring) or (isinstance(n, exp.Anonymous) and str(n.this).lower() in ("substr", "substring", "left")):
            # substr(date, 1, 4|7|10) / left(date, 4|7|10) of an ISO date: year / month / day
            args = [n.args.get("start"), n.args.get("length")] if isinstance(n, exp.Substring) else list(n.expressions[1:3])
            if isinstance(n, exp.Anonymous) and str(n.this).lower() == "left":
                args = [exp.Literal.number(1)] + list(n.expressions[1:2])
            try:
                start, length = (int(str(a.this)) for a in args[:2])
            except (TypeError, ValueError, AttributeError):
                start, length = None, None
            if start == 1:
                u = {4: "year", 7: "month", 10: "day"}.get(length)
        elif isinstance(n, exp.Quarter):
            u = "quarter"
        elif isinstance(n, exp.Year):
            u = "year"
        elif isinstance(n, exp.Month):
            u = "month"
        elif isinstance(n, exp.Week):
            u = "week"
        elif isinstance(n, exp.Day):
            u = "day"
        if u == "month":
            # (month + 2) / 3, (month - 1) / 3 + 1, CASE ... : month arithmetic that buckets by three is a quarter
            p = n.parent
            for _ in range(5):
                if p is None:
                    break
                if isinstance(p, exp.Div) and isinstance(p.expression, exp.Literal) and str(p.expression.this) == "3":
                    u = "quarter"
                    break
                p = p.parent
        if u in _GRAIN_ORDER:
            out.add(u)
    return out


def _grain_findings(tree, question: str) -> list:
    from core import intent_checks
    asked = [g for g, p in intent_checks._GRAIN.items() if p.search(question or "")]
    if len(asked) != 1:
        return []
    want = asked[0]
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    group = select.args.get("group") if select is not None else None
    if not group:
        return []
    outs = {i.alias.lower(): i.this for i in select.expressions if isinstance(i, exp.Alias)}
    units = set()
    for g in group.expressions:
        target = outs.get(g.name.lower()) if isinstance(g, exp.Column) and not g.table else None
        if isinstance(g, exp.Literal) and g.is_int and 0 < int(g.this) <= len(select.expressions):
            target = select.expressions[int(g.this) - 1]
        units |= date_units(target if target is not None else g)
    if not units or want in units:
        return []
    got = sorted(units, key=_GRAIN_ORDER.index)[0]
    return [("I6", f"The question asks for figures per {want}, but the query groups by {got}. Group by the {want} of the date "
                   + ("(in SQLite: strftime('%Y', d) || '-Q' || ((CAST(strftime('%m', d) AS INTEGER) + 2) / 3))." if want == "quarter"
                      else f"(the {want} part of the relevant date column)."))]


# ------------------------------------------------------------------------------------------------------------ entry points
def findings(sql: str, question: str, schema, engine, dialect: str | None = None) -> list[str]:
    """Certain findings of the SQL itself (I1, I2, I4, I5, I6)."""
    tree = _parse(sql, dialect)
    if tree is None:
        return []
    out = []
    for f in (lambda: _count_findings(tree, question, schema, engine, sql, dialect), lambda: _unit_findings(tree, question, schema),
              lambda: _grain_findings(tree, question)):
        try:
            out += f()
        except Exception as exc:  # noqa: BLE001 - a check that cannot run says nothing
            log.info("grain check skipped: %s", type(exc).__name__)
    if plural_ranking(question) and _outer_limit_one(tree):
        out.append(("I4", "The question asks for several ranked results (a plural 'which ... the most' without a number), but the "
                          "query keeps only one row (LIMIT 1). Return the ranking ordered by the measure."))
    return [m for _code, m in out]


def result_findings(sql: str, rows: list, question: str, schema, engine, dialect: str | None = None) -> list[str]:
    """I3: a list of one table's rows that the joins repeat, confirmed on the rows the database returned (before masking)."""
    if not rows or len(rows) < 2:
        return []
    tree = _parse(sql, dialect)
    if not isinstance(tree, exp.Select) or tree.args.get("group") or tree.args.get("distinct") or list(tree.find_all(exp.AggFunc)):
        return []
    aliases = _sources(tree)
    edges = _edges(tree, aliases, schema)
    if not edges:
        return []
    owners = set()
    for e in tree.expressions:
        if isinstance(e, exp.Star):
            return []
        cols = list(e.find_all(exp.Column))
        if not cols:
            return []
        for c in cols:
            if isinstance(c.this, exp.Star):
                owners.add(c.table.lower() if c.table else None)
            else:
                owners.add(_owner(c, aliases, schema))
    if len(owners) != 1 or None in owners:
        return []
    a = owners.pop()
    mult, other, ocol = multiplied_by(a, aliases, edges, engine, schema)
    if not mult:
        return []
    keys = [tuple(str(v) for v in r.values()) for r in rows]
    if len(set(keys)) == len(keys):
        return []
    return [f"The query lists {aliases[a]} records, but the join to {aliases[other]} repeats each {aliases[a]} once per "
            f"{aliases[other]} row: {len(keys)} rows were returned for {len(set(keys))} different {aliases[a]} records, so the "
            f"condition was tested per {aliases[other]} row, not per {aliases[a]}. For a list, use SELECT DISTINCT; for 'no', 'never' "
            f"or 'without' conditions, test the {aliases[a]} as a whole with NOT EXISTS (SELECT 1 FROM ... WHERE ... = "
            f"{a}.<key>)."]
