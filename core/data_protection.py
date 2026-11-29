"""Sensitive-data protection enforced in the trusted backend, never in the browser.

* Classification: public < internal < confidential < sensitive < restricted. Defaults come from column names / value
  evidence; a bank overrides them per column with a DataPolicy row.
* Decision per (role clearance, column): allow, mask, aggregate_only or deny. Explicit policies can only make the result
  stricter than the default for the same role when they say deny; an explicit allow can relax a default (a bank decision).
* Enforcement rewrites / checks the validated SQL AST: denied columns cannot appear anywhere (so they cannot be inferred
  from WHERE or ORDER BY), masked columns only as plain output columns, aggregate-only columns only inside COUNT/SUM/AVG,
  row filters are injected as sub-selects, and `SELECT *` is expanded to the permitted columns.
* Question text and external-AI payloads are redacted for card numbers, IBANs, e-mails, phone and identifier patterns."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from core.rag import lexicon
from core.rbac import CLEARANCE, Principal

RESTRICTED_WORDS = {"passport", "ssn", "cvv", "pin", "password", "secret", "token", "otp", "pan"}
NATIONAL_ID_WORDS = {"national", "nid"}
SENSITIVE_WORDS = {"phone", "mobile", "email", "mail", "address", "birth", "dob", "iban", "kyc", "aml", "swift", "tax"}
CONFIDENTIAL_WORDS = {"balance", "amount", "salary", "income", "principal", "outstanding", "limit", "interest", "payment", "fee",
                      "transaction", "loan", "debit", "credit", "installment", "deposit", "withdrawal"}
PUBLIC_WORDS = {"currency", "country", "branch", "region", "category", "type", "status", "code"}
NAME_WORDS = {"name", "surname", "firstname", "lastname", "holder"}
AGG_ALLOWED = (exp.Count, exp.Sum, exp.Avg)


class PolicyDenied(Exception):
    pass


def _words(name: str) -> set:
    return set(lexicon.expand_identifier(name)) | set(lexicon.identifier_tokens(name))


def classify_column(table: str, column: str, profile: dict | None = None) -> tuple[str, str]:
    """Returns (classification, category). Category drives the masking style."""
    w, tw = _words(column), _words(table)
    if (profile or {}).get("sensitive"):
        kind = str(profile["sensitive"]).lower()
        return ("restricted" if any(k in kind for k in ("card", "national", "passport", "id")) else "sensitive"), kind
    if w & {"card", "pan"} and w & {"number", "no", "identifier"} or w & {"card"} and not w & {"type", "status", "limit", "count"}:
        if w & {"type", "status", "limit", "brand", "network", "expiry"}:
            pass
        else:
            return "restricted", "card"
    if w & RESTRICTED_WORDS:
        return "restricted", "secret"
    if w & NATIONAL_ID_WORDS and w & {"identifier", "number", "id"}:
        return "restricted", "national_id"
    if "iban" in w:
        return "sensitive", "account_number"
    if w & {"account", "acct"} and w & {"number", "no"}:
        return "sensitive", "account_number"
    if w & {"email", "mail"}:
        return "sensitive", "email"
    if w & {"phone", "mobile", "fax"}:
        return "sensitive", "phone"
    if w & {"address", "street"} or w & {"birth", "dob"}:
        return "sensitive", "text"
    if w & NAME_WORDS and tw & {"customer", "party", "client", "holder", "employee", "staff", "beneficiary", "person"}:
        return "sensitive", "name"
    if w & {"kyc", "aml", "swift", "tax"}:
        return "sensitive", "text"
    if w & CONFIDENTIAL_WORDS and not w & {"code", "type", "status", "id", "identifier", "date", "rate"}:
        return "confidential", "numeric"
    if w & PUBLIC_WORDS:
        return "public" if w & {"currency", "country", "region"} else "internal", "text"
    return "internal", "text"


@dataclass
class ColumnDecision:
    action: str
    classification: str
    category: str
    reason: str = ""


@dataclass
class EnforcedQuery:
    sql: str
    masks: dict = field(default_factory=dict)
    decisions: list = field(default_factory=list)
    row_filtered_tables: list = field(default_factory=list)
    classifications: set = field(default_factory=set)
    detail_blocked: bool = False
    # D1: the query uses whether a masked value is recorded (COUNT(col), col IS NULL). It may run only after the population checks
    # (ProtectionContext.enforce with an engine) show that every result group covers at least MIN_GROUP_SIZE records and that no
    # filter can single out a record. {"population_sql": str, "filter_columns": [(table, column)], "tables": [...]}
    population_check: dict | None = None


class PolicyResolver:
    def __init__(self, principal: Principal, policies: list, profiles: dict | None = None):
        self.p, self.policies, self.profiles = principal, policies, profiles or {}

    def _matching(self, table: str, column: str | None):
        for pol in self.policies:
            if pol.table_name.lower() != table.lower():
                continue
            if (pol.column_name or "").lower() != (column or "").lower():
                continue
            if pol.role_id is not None and pol.role_id not in self.p.role_ids:
                continue
            yield pol

    def classify(self, table: str, column: str) -> tuple[str, str]:
        base, cat = classify_column(table, column, (self.profiles.get(table) or {}).get(column))
        for pol in self._matching(table, column):
            if pol.classification in CLEARANCE:
                base = pol.classification
        return base, cat

    def decide(self, table: str, column: str) -> ColumnDecision:
        cls, cat = self.classify(table, column)
        explicit = [pol.action for pol in self._matching(table, column) if pol.action]
        table_level = [pol.action for pol in self._matching(table, None) if pol.action]
        if "deny" in explicit or "deny" in table_level:
            return ColumnDecision("deny", cls, cat, "denied by bank policy")
        gap = CLEARANCE.index(cls) - CLEARANCE.index(self.p.clearance)
        if explicit:
            return ColumnDecision(explicit[0], cls, cat, "bank policy")
        if gap <= 0:
            return ColumnDecision("allow", cls, cat)
        if gap == 1:
            return ColumnDecision("aggregate_only" if cat == "numeric" else "mask", cls, cat, f"{cls} data above your clearance")
        return ColumnDecision("deny", cls, cat, f"{cls} data above your clearance")

    def row_filters(self, table: str) -> list[str]:
        return [pol.row_filter for pol in self._matching(table, None) if pol.row_filter]


_SAFE_FILTER_NODES = (exp.And, exp.Or, exp.Not, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Is, exp.Null, exp.Literal,
                      exp.Column, exp.Identifier, exp.Paren, exp.Boolean, exp.Tuple, exp.Between, exp.Like)


def validate_row_filter(table_columns: list[str], filter_sql: str) -> exp.Expression:
    try:
        node = sqlglot.parse_one(filter_sql, into=exp.Condition)
    except Exception as exc:  # noqa: BLE001
        raise PolicyDenied("row filter is not a valid condition") from exc
    for n in node.walk():
        n = n[0] if isinstance(n, tuple) else n
        if not isinstance(n, _SAFE_FILTER_NODES):
            raise PolicyDenied("row filters may only compare columns with literals")
        if isinstance(n, exp.Column) and n.name.lower() not in {c.lower() for c in table_columns}:
            raise PolicyDenied(f"row filter uses an unknown column {n.name}")
    return node


def _mask_value(value, category: str):
    if value is None:
        return None
    s = str(value)
    if category == "email" and "@" in s:
        local, _, dom = s.partition("@")
        return (local[:1] or "*") + "***@" + dom
    if category == "name":
        return (s[:1] + "****") if s else s
    if category in ("account_number", "card", "phone", "national_id", "text"):
        digits = re.sub(r"\s", "", s)
        return "****" + digits[-4:] if len(digits) > 4 else "****"
    return "****"


def apply_masks(result: dict, masks: dict) -> dict:
    if not masks:
        return result
    cols = result["columns"]
    for row in result["rows"]:
        if isinstance(row, dict):
            for idx, cat in masks.items():
                key = cols[idx]
                row[key] = _mask_value(row.get(key), cat)
        else:
            for idx, cat in masks.items():
                row[idx] = _mask_value(row[idx], cat)
    result["masked_columns"] = [cols[i] for i in masks]
    return result


def _bare_count_argument(col: exp.Column, agg) -> bool:
    """COUNT(col) or COUNT(DISTINCT col) with the masked column itself as the argument. Any expression around the column inside COUNT
    (CASE WHEN SUBSTR(col, 1, 1) = 'L', LIKE, TRIM ...) turns the count into a per-value test and lets repeated queries reconstruct the
    masked value character by character, so it is refused."""
    if not isinstance(agg, exp.Count):
        return False
    parent = col.parent
    if parent is agg:
        return True
    return isinstance(parent, exp.Distinct) and parent.parent is agg and len(parent.expressions) == 1


def _refuse_order_on_masked_outputs(tree, select, masks: dict) -> None:
    """ORDER BY / GROUP BY (also in window clauses and on a compound statement) that names a masked output column by its alias or by
    its position sorts or groups by the real value: `SELECT FirstName AS f ... UNION ALL SELECT 'M' ORDER BY f` tells whether the name
    comes before 'M', and repeated queries recover it (binary search)."""
    if select is None or not masks:
        return
    names, positions = set(), set()
    for idx in masks:
        if idx < len(select.expressions):
            item = select.expressions[idx]
            positions.add(idx + 1)
            if item.alias_or_name:
                names.add(item.alias_or_name.lower())
    for node in tree.find_all(exp.Order, exp.Group):
        exprs = [e.this if isinstance(e, exp.Ordered) else e for e in node.expressions]
        for e in exprs:
            if isinstance(e, exp.Literal) and not e.is_string and str(e.this).isdigit() and int(str(e.this)) in positions:
                raise PolicyDenied("A masked output column cannot be used to sort or group the result for your role.")
            for c in ([e] if isinstance(e, exp.Column) else list(e.find_all(exp.Column))):
                if not c.table and c.name.lower() in names:
                    raise PolicyDenied("A masked output column cannot be used to sort or group the result for your role.")


def _depth(node) -> int:
    d, cur = 0, node.parent
    while cur is not None:
        d, cur = d + 1, cur.parent
    return d


def _is_star(item) -> bool:
    return isinstance(item, exp.Star) or (isinstance(item, exp.Column) and isinstance(item.this, exp.Star))


def _first_select(node):
    while isinstance(node, (exp.Union, exp.Intersect, exp.Except, exp.Subquery)):
        node = node.this
    return node if isinstance(node, exp.Select) else None


def _outputs(node) -> list | None:
    """Output column names of a derived table / CTE body (its first SELECT for a compound), or None when they cannot be named."""
    sel = _first_select(node)
    if sel is None:
        return None
    names = []
    for e in sel.expressions:
        if _is_star(e) or not e.alias_or_name:
            return None
        names.append(e.alias_or_name)
    return names


def _expand_stars(sel, known: dict, ctes: set, cte_selects: dict, cols_of: dict, resolver) -> list:
    frm = sel.args.get("from_") or sel.args.get("from")
    nodes = ([frm.this] if frm is not None else []) + [j.this for j in (sel.args.get("joins") or [])]
    sources = []                     # (alias, base table or None, derived body or None)
    for n in nodes:
        if isinstance(n, exp.Table):
            name = n.name.lower()
            alias = n.alias or n.name
            if name in ctes:
                sources.append((alias, None, cte_selects.get(name)))
            elif name in known:
                sources.append((alias, known[name], None))
            else:
                sources.append((alias, None, None))
        elif isinstance(n, exp.Subquery):
            sources.append((n.alias_or_name, None, n.this))
        else:
            sources.append((None, None, None))
    new = []
    for item in sel.expressions:
        if not _is_star(item):
            new.append(item)
            continue
        if isinstance(item, exp.Column) and item.table:
            targets = [s for s in sources if s[0] and s[0].lower() == item.table.lower()]
        else:
            targets = sources
        if not targets:
            raise PolicyDenied("SELECT * could not be checked against your data policy; name the columns instead.")
        for alias, base, body in targets:
            if base:
                for c in cols_of[base.lower()]:
                    if resolver.decide(base, c).action == "deny":
                        continue
                    new.append(exp.Column(this=exp.to_identifier(c), table=exp.to_identifier(alias)))
                continue
            names = _outputs(body) if body is not None else None
            if not alias or names is None:
                raise PolicyDenied("SELECT * could not be checked against your data policy; name the columns instead.")
            new.extend(exp.Column(this=exp.to_identifier(c), table=exp.to_identifier(alias)) for c in names)
    return new


def _top_arms(tree, select) -> list:
    """The SELECTs whose output columns are the result's columns: the statement itself, or every arm of a compound statement."""
    if isinstance(tree, (exp.Union, exp.Intersect, exp.Except)):
        out = []

        def walk(n):
            if isinstance(n, (exp.Union, exp.Intersect, exp.Except)):
                walk(n.this)
                walk(n.expression)
            elif isinstance(n, exp.Select):
                out.append(n)
        walk(tree)
        return out
    return [select] if select is not None else []


def _passed_through(tree, col, top_cols: dict) -> list | None:
    """Result positions that show the masked column `col` unchanged through a derived table: `col` is a bare projection of a
    subquery / CTE body, and EVERY reference to that output outside the body is a qualified, bare result column (never filtered,
    joined, sorted, grouped or transformed). None otherwise - the caller then refuses, as for any other use of a masked column."""
    item = col.parent if isinstance(col.parent, exp.Alias) else col
    sel = item.parent
    if not isinstance(sel, exp.Select) or not any(e is item for e in sel.expressions):
        return None
    holder = sel
    while isinstance(holder.parent, (exp.Union, exp.Intersect, exp.Except)):
        holder = holder.parent
    if isinstance(holder.parent, exp.Subquery):
        alias = holder.parent.alias_or_name
    elif isinstance(holder.parent, exp.CTE):
        alias = holder.parent.alias
    else:
        return None
    if not alias:
        return None
    pos = next(i for i, e in enumerate(sel.expressions) if e is item)
    first = _first_select(holder)                # a compound body's outputs are named by its first arm
    if first is None or pos >= len(first.expressions) or not first.expressions[pos].alias_or_name:
        return None
    name = first.expressions[pos].alias_or_name.lower()
    out = []
    for c in tree.find_all(exp.Column):
        if isinstance(c.this, exp.Star) or c.name.lower() != name or _inside(c, holder):
            continue
        if not c.table:
            # an unqualified column refers to this derived table only when its own SELECT reads it: then it cannot be tied to the
            # output safely; a column of another scope (another subquery's own table) is not a reference
            own = c.find_ancestor(exp.Select)
            if own is not None and alias.lower() in _source_aliases(own):
                return None
            continue
        if c.table.lower() != alias.lower():
            continue
        idx = top_cols.get(id(c))
        if idx is None:
            return None                          # used in a filter, join, sort, group or expression
        out.append(idx)
    return out or None


def _source_aliases(sel) -> set:
    frm = sel.args.get("from_") or sel.args.get("from")
    nodes = ([frm.this] if frm is not None else []) + [j.this for j in (sel.args.get("joins") or [])]
    return {(n.alias_or_name or "").lower() for n in nodes if isinstance(n, (exp.Table, exp.Subquery))}


def _column_alias(col: exp.Column, sel, alias_map: dict, cols_of: dict) -> str | None:
    """The FROM / JOIN source (alias) of `sel` a column belongs to, or None when it cannot be told without doubt."""
    sources = _source_aliases(sel)
    if col.table:
        a = col.table.lower()
        return a if a in sources else None
    owners = [a for a in sources if a in alias_map and col.name.lower() in {c.lower() for c in cols_of.get(alias_map[a].lower(), [])}]
    return owners[0] if len(owners) == 1 else None


def _aliases_grouped_by_primary_key(sel, group_exprs: list, schema, alias_map: dict) -> set:
    """Source aliases of `sel` (base tables only) whose complete declared primary key is in GROUP BY as plain columns. A table
    without a declared primary key never qualifies; neither does a table reached through two aliases unless each alias is keyed."""
    cols_of = {t.lower(): [c["name"] for c in info["columns"]] for t, info in schema.tables.items()}
    grouped: dict = {}
    for g in group_exprs:
        if isinstance(g, exp.Column):
            a = _column_alias(g, sel, alias_map, cols_of)
            if a is not None:
                grouped.setdefault(a, set()).add(g.name.lower())
    out = set()
    for a, cols in grouped.items():
        table = alias_map.get(a)
        pk = [c.lower() for c in ((schema.tables.get(table) or {}).get("primary_key") or [])] if table else []
        if pk and set(pk) <= cols:
            out.add(a)
    return out


def _inside(node, container) -> bool:
    cur = node.parent
    while cur is not None:
        if cur is container:
            return True
        cur = cur.parent
    return False


def enforce(sql: str, schema, resolver: PolicyResolver, principal: Principal, dialect: str | None = None) -> EnforcedQuery:
    tree = sqlglot.parse_one(sql, read=dialect)
    known = {t.lower(): t for t in schema.tables}
    cols_of = {t.lower(): [c["name"] for c in info["columns"]] for t, info in schema.tables.items()}
    ctes = {c.alias.lower() for c in tree.find_all(exp.CTE)}
    alias_map: dict = {}
    for t in tree.find_all(exp.Table):
        if t.name.lower() in known and t.name.lower() not in ctes:
            alias_map[(t.alias or t.name).lower()] = known[t.name.lower()]
    out = EnforcedQuery(sql=sql)

    def candidates(col: exp.Column) -> list[tuple[str, str]]:
        if col.table:
            t = alias_map.get(col.table.lower())
            ts = [t] if t else []
        else:
            ts = sorted(set(alias_map.values()))
        found = []
        for t in ts:
            for c in cols_of[t.lower()]:
                if c.lower() == col.name.lower():
                    found.append((t, c))
        return found

    def agg_ancestor(node):
        cur = node.parent
        while cur is not None and not isinstance(cur, exp.Select):
            if isinstance(cur, exp.AggFunc):
                return cur
            cur = cur.parent
        return None

    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if isinstance(tree, (exp.Union, exp.Intersect, exp.Except)):
        select = tree.this if isinstance(tree.this, exp.Select) else tree.find(exp.Select)

    # `*` and `alias.*` are expanded in EVERY SELECT (subqueries, CTEs, every arm of a compound statement), each against its own
    # FROM / JOIN sources and innermost first: a base table gives its permitted columns (denied ones are left out), a derived table
    # or CTE gives its own output columns (already expanded and checked). A star that cannot be resolved this way is refused - an
    # unexpanded star would let denied columns through (e.g. the second arm of a UNION, or SELECT * inside a CTE).
    cte_selects = {c.alias.lower(): c.this for c in tree.find_all(exp.CTE)}
    for sel in sorted(tree.find_all(exp.Select), key=_depth, reverse=True):
        if any(_is_star(i) for i in sel.expressions):
            sel.set("expressions", _expand_stars(sel, known, ctes, cte_selects, cols_of, resolver))

    presence: list = []   # (column node, table, kind) of masked columns used only for whether a value is recorded
    top_cols = {}
    for arm in _top_arms(tree, select):
        for i, item in enumerate(arm.expressions):
            inner = item.this if isinstance(item, exp.Alias) else item
            top_cols[id(inner)] = i

    for col in list(tree.find_all(exp.Column)):
        if isinstance(col.this, exp.Star):
            continue
        for t, c in candidates(col):
            d = resolver.decide(t, c)
            out.classifications.add(d.classification)
            out.decisions.append({"table": t, "column": c, "action": d.action, "classification": d.classification})
            if d.action == "allow":
                continue
            if d.action == "deny":
                raise PolicyDenied(f"You are not permitted to use {t}.{c} ({d.reason}).")
            agg = agg_ancestor(col)
            if d.action == "aggregate_only":
                if agg is None or not isinstance(agg, AGG_ALLOWED):
                    raise PolicyDenied(f"{t}.{c} ({d.classification}) can only be used inside COUNT, SUM or AVG for your role.")
                if col.find_ancestor(exp.Where) or col.find_ancestor(exp.Order) or col.find_ancestor(exp.Group):
                    raise PolicyDenied(f"{t}.{c} cannot be used to filter, group or sort for your role.")
            elif d.action == "mask":
                idx = top_cols.get(id(col))
                passed = _passed_through(tree, col, top_cols) if idx is None and agg is None else None
                if idx is not None and agg is None:
                    out.masks[idx] = d.category
                elif passed:
                    # a bare projection of a subquery that reaches the output unchanged: masked there, like a top-level column
                    for i in passed:
                        out.masks[i] = d.category
                elif _bare_count_argument(col, agg):
                    presence.append((col, t, "count"))     # whether values are recorded, counted (D1: groups of >= k records)
                    continue
                elif isinstance(col.parent, exp.Is) and isinstance(col.parent.expression, exp.Null) and agg is None:
                    presence.append((col, t, "is_null"))   # "email IS NULL" (D1: only in totals over >= k records)
                    continue
                else:
                    raise PolicyDenied(f"{t}.{c} ({d.classification}) is masked for your role and cannot be filtered, joined, sorted or transformed.")

    _refuse_order_on_masked_outputs(tree, select, out.masks)

    def grouped_target(g):
        """The SELECT expression a GROUP BY term stands for when it is written as an ordinal (GROUP BY 1) or as an output alias
        (SELECT strftime('%Y', d) AS yr ... GROUP BY yr), else None (2026-11-29: both were refused as "individual records"). An
        alias is resolved only when exactly one output column carries it and no column of the query's tables has that name, so
        a GROUP BY the database could read as a real column is never taken for the expression. The positions are those of the
        statement that runs (stars are already expanded in `tree`, and `out.sql` is rendered from it)."""
        items = select.expressions
        if isinstance(g, exp.Literal) and not g.is_string and g.name.isdigit():
            n = int(g.name)
            if 1 <= n <= len(items):
                return items[n - 1].this if isinstance(items[n - 1], exp.Alias) else items[n - 1]
            return None
        if isinstance(g, exp.Column) and not g.table and not candidates(g):
            hits = [it.this for it in items if isinstance(it, exp.Alias) and it.alias.lower() == g.name.lower()]
            if len(hits) == 1:
                return hits[0]
        return None

    if select is not None and not principal.has("query:detail"):
        group_exprs = select.args["group"].expressions if select.args.get("group") else []
        group = {g.sql().lower() for g in group_exprs}
        group |= {t.sql().lower() for t in map(grouped_target, group_exprs) if t is not None}
        keyed = _aliases_grouped_by_primary_key(select, group_exprs, schema, alias_map)
        for item in select.expressions:
            inner = item.this if isinstance(item, exp.Alias) else item
            if list(inner.find_all(exp.AggFunc)) or inner.sql().lower() in group:
                continue
            # a plain column of a table instance that is grouped by its whole declared primary key has one value per group (for
            # example the department name when grouping by the department id): it shows nothing a grouped column would not. Each
            # column's own policy (deny / mask / aggregate-only) was already enforced above.
            if isinstance(inner, exp.Column) and _column_alias(inner, select, alias_map, cols_of) in keyed:
                continue
            out.detail_blocked = True
            raise PolicyDenied("Your role may see aggregated results only, not individual records.")

    for t in list(tree.find_all(exp.Table)):
        real = known.get(t.name.lower())
        if not real or t.name.lower() in ctes:
            continue
        filters = resolver.row_filters(real)
        if not filters:
            continue
        cond = None
        for f in filters:
            node = validate_row_filter(cols_of[real.lower()], f)
            cond = node if cond is None else exp.and_(cond, node)
        alias = t.alias or t.name
        sub = exp.Subquery(this=exp.select("*").from_(exp.to_identifier(real)).where(cond), alias=exp.TableAlias(this=exp.to_identifier(alias)))
        t.replace(sub)
        out.row_filtered_tables.append(real)

    if presence:
        out.population_check = _presence_population_check(tree, select, presence, schema, alias_map, candidates, dialect)
    out.sql = tree.sql(dialect=dialect)
    return out


MIN_GROUP_SIZE_DEFAULT = 5
IDENTIFYING_DISTINCT_RATIO = 0.5


def _presence_population_check(tree, select, presence: list, schema, alias_map: dict, candidates, dialect) -> dict:
    """D1: whether a masked value is recorded (COUNT(col), col IS [NOT] NULL) may only be learned as a total over a population of at
    least k records of the masked column's own table, never for one record. Statically this requires:
      * the outermost query is a single, fully aggregated SELECT (every output column is an aggregate or a grouping column), so it
        cannot list the records that have / lack a value;
      * the masked column's table has a single-column primary key (records are counted as distinct keys, so a join that repeats one
        person's row cannot make one person look like many).
    At run time (ProtectionContext.enforce with an engine) the returned population query - the same FROM / joins / row filters /
    grouping, with every presence test replaced by TRUE and the output replaced by COUNT(DISTINCT key) - must give >= k in every
    group, and no filter may use an identifying column (a key, a unique column, or one with mostly distinct values), which would
    allow singling out a record or differencing two populations that differ by one record."""
    refuse = PolicyDenied
    if select is None or isinstance(tree, (exp.Union, exp.Intersect, exp.Except)) or select is not tree:
        raise refuse("Whether a protected value is recorded can only be counted in a single summary query for your role.")
    group = select.args.get("group")
    grouped = {g.sql().lower() for g in (group.expressions if group else [])}
    for item in select.expressions:
        inner = item.this if isinstance(item, exp.Alias) else item
        if not list(inner.find_all(exp.AggFunc)) and inner.sql().lower() not in grouped:
            raise refuse("Whether a protected value is recorded can only be used in totals for your role, not to list records.")
    aliases = {v: k for k, v in alias_map.items()}
    keys = []
    for col, table, _kind in presence:
        col.meta["dp_presence"] = True
        pk = (schema.tables.get(table) or {}).get("primary_key") or []
        if len(pk) != 1:
            raise refuse(f"Whether {table} values are recorded cannot be counted for your role: {table} has no single-column key.")
        alias = col.table or aliases.get(table, table)
        keys.append((alias, pk[0], table))
    # identifying filters: every column used in WHERE / HAVING / JOIN ON other than the presence tests and column = column joins
    filters = []
    for clause in list(tree.find_all(exp.Where, exp.Having)) + [j.args.get("on") for j in tree.find_all(exp.Join) if j.args.get("on")]:
        for c in clause.find_all(exp.Column):
            if c.meta.get("dp_presence"):
                continue
            if isinstance(c.parent, exp.EQ) and isinstance(c.parent.left, exp.Column) and isinstance(c.parent.right, exp.Column):
                continue     # a join condition, not a filter
            for t, name in candidates(c):
                filters.append((t, name))
    pop = tree.copy()
    for c in list(pop.find_all(exp.Column)):
        if c.meta.get("dp_presence") and isinstance(c.parent, exp.Is):
            target = c.parent.parent if isinstance(c.parent.parent, exp.Not) else c.parent
            target.replace(exp.true())
    pop.set("expressions", [exp.alias_(exp.Count(this=exp.Distinct(expressions=[exp.column(k, table=a)])), f"dp_n{i}")
                            for i, (a, k, _t) in enumerate(dict.fromkeys(keys))])
    for arg in ("having", "order", "limit", "offset", "distinct"):
        pop.set(arg, None)
    return {"population_sql": pop.sql(dialect=dialect), "filter_columns": sorted(set(filters)),
            "tables": sorted({t for _a, _k, t in keys})}


def check_population(check: dict, engine, schema, min_group: int = MIN_GROUP_SIZE_DEFAULT) -> None:
    """Runs a population check (see _presence_population_check); raises PolicyDenied when a group is smaller than min_group or a
    filter column identifies records. Fails closed: any error refuses the query."""
    from core import db_connector, query_executor
    msg = (f"Whether a protected value is recorded can only be counted over groups of at least {min_group} records for your role; "
           "this question would describe fewer records, or single them out.")
    try:
        for table, column in check["filter_columns"]:
            info = schema.tables.get(table) or {}
            pk = [p.lower() for p in info.get("primary_key") or []]
            uniq = [[c.lower() for c in (u.get("columns") or [])] for u in info.get("unique_constraints") or []]
            if pk == [column.lower()] or [column.lower()] in uniq:
                raise PolicyDenied(msg)
            q = (f"SELECT COUNT({db_connector.quote_ident(engine, column)}) AS n, COUNT(DISTINCT {db_connector.quote_ident(engine, column)})"
                 f" AS d FROM {db_connector.quote_ident(engine, table)}")
            r = query_executor.execute_query(engine, q, 10, 1)["rows"][0]
            n, d = int(r["n"] or 0), int(r["d"] or 0)
            if n and d / n > IDENTIFYING_DISTINCT_RATIO and d > min_group:
                raise PolicyDenied(msg)
        rows = query_executor.execute_query(engine, check["population_sql"], 15, 100_000)["rows"]
    except PolicyDenied:
        raise
    except Exception as exc:  # noqa: BLE001 - fail closed
        raise PolicyDenied(msg + " (the check could not be completed)") from exc
    if not rows:
        raise PolicyDenied(msg)
    for r in rows:
        if any(v is None or int(v) < min_group for v in r.values()):
            raise PolicyDenied(msg)


_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE_RE = re.compile(r"(?<!\d)\+?\d[\d ()-]{8,15}\d(?!\d)")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def redact_text(text: str) -> tuple[str, list]:
    """Replaces card numbers (Luhn-valid), IBANs, e-mails and phone numbers by placeholders; returns (text, kinds_found)."""
    kinds = []

    def card(m):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            kinds.append("card")
            return "[CARD]"
        return m.group(0)

    s = _CARD_RE.sub(card, text or "")
    for rx, label in ((_IBAN_RE, "iban"), (_EMAIL_RE, "email"), (_PHONE_RE, "phone")):
        def sub(m, label=label):
            kinds.append(label)
            return f"[{label.upper()}]"
        s = rx.sub(sub, s)
    return s, kinds


def ai_may_receive(classifications: set, max_class: str = "internal") -> bool:
    limit = CLEARANCE.index(max_class if max_class in CLEARANCE else "internal")
    return all(CLEARANCE.index(c) <= limit for c in classifications)


class FilteredStore:
    """Read-only view of the vector store that hides documents about tables/columns the principal may not see, and
    whose cache identity differs per visibility set (so cached retrieval work cannot leak between principals)."""

    def __init__(self, store, hidden_tables: set, hidden_columns: set, hidden_values: set):
        self._s, self._ht, self._hc, self._hv = store, {t.lower() for t in hidden_tables}, {c for c in hidden_columns}, {c for c in hidden_values}
        self.token = f"{getattr(store, 'token', id(store))}:{hash((frozenset(self._ht), frozenset(self._hc), frozenset(self._hv)))}"

    def __getattr__(self, name):
        return getattr(self._s, name)

    def _hidden_key(self, key: str) -> bool:
        kind, _, rest = key.partition(":")
        if kind == "table":
            return rest.lower() in self._ht
        if kind in ("column", "values"):
            t, _, c = rest.rpartition(".")
            pair = (t.lower(), c.lower())
            return t.lower() in self._ht or pair in self._hc or (kind == "values" and pair in self._hv)
        if kind == "rel":
            left, _, right = rest.partition("->")
            for side in (left, right):
                t, _, c = side.rpartition(".")
                if t.lower() in self._ht or (t.lower(), c.lower()) in self._hc:
                    return True
        return False

    def _hidden_doc(self, d: dict) -> bool:
        t, c = (d.get("table_name") or "").lower(), (d.get("column_name") or "").lower()
        if d.get("doc_type") in ("database",):
            return False
        if t and t in self._ht:
            return True
        if c and (t, c) in self._hc:
            return True
        if c and d.get("doc_type") == "value_profile" and (t, c) in self._hv:
            return True
        return False

    def get_docs(self, *a, **k):
        return [d for d in self._s.get_docs(*a, **k) if not self._hidden_doc(d)]

    def get_docs_for_tables(self, *a, **k):
        return [d for d in self._s.get_docs_for_tables(*a, **k) if not self._hidden_doc(d)]

    def search_vectors(self, *a, **k):
        return [(key, s) for key, s in self._s.search_vectors(*a, **k) if not self._hidden_key(key)]

    def search_keywords(self, *a, **k):
        return [(key, s) for key, s in self._s.search_keywords(*a, **k) if not self._hidden_key(key)]


class ProtectionContext:
    def __init__(self, principal: Principal, policies: list, schema, tenant_settings: dict | None = None, profiles: dict | None = None):
        self.principal, self.schema = principal, schema
        self.settings = tenant_settings or {}
        self.resolver = PolicyResolver(principal, policies, profiles)
        self.hidden_tables, self.hidden_columns, self.hidden_values = set(), set(), set()
        for t, info in schema.tables.items():
            denied = 0
            for c in info["columns"]:
                d = self.resolver.decide(t, c["name"])
                if d.action == "deny":
                    self.hidden_columns.add((t.lower(), c["name"].lower()))
                    denied += 1
                if d.action != "allow" or CLEARANCE.index(d.classification) >= CLEARANCE.index("sensitive"):
                    self.hidden_values.add((t.lower(), c["name"].lower()))
            if denied == len(info["columns"]) and denied:
                self.hidden_tables.add(t)
            elif any(pol.table_name.lower() == t.lower() and not pol.column_name and pol.action == "deny"
                     and (pol.role_id is None or pol.role_id in principal.role_ids) for pol in policies):
                self.hidden_tables.add(t)

    @property
    def ai_max_class(self) -> str:
        return self.settings.get("ai_max_classification", "internal")

    def wrap_store(self, store):
        return FilteredStore(store, self.hidden_tables, self.hidden_columns, self.hidden_values)

    def visible_schema(self):
        import copy
        vs = copy.copy(self.schema)
        vs.tables, lines = {}, []
        for t, info in self.schema.tables.items():
            if t in self.hidden_tables:
                continue
            cols = [c for c in info["columns"] if (t.lower(), c["name"].lower()) not in self.hidden_columns]
            vs.tables[t] = {**info, "columns": cols, "foreign_keys": [fk for fk in info.get("foreign_keys", [])
                                                                     if (t.lower(), fk["column"].lower()) not in self.hidden_columns]}
            lines.append(f"{'VIEW' if info.get('kind') == 'view' else 'TABLE'} {t} (" + ", ".join(f'{c["name"]} {c["type"]}' for c in cols) + ")")
        vs.schema_text = "\n".join(lines) or "(no tables available to your role)"
        return vs

    @property
    def min_group_size(self) -> int:
        try:
            return max(2, int(self.settings.get("privacy_min_group_size", MIN_GROUP_SIZE_DEFAULT)))
        except (TypeError, ValueError):
            return MIN_GROUP_SIZE_DEFAULT

    def enforce(self, sql: str, dialect: str | None = None, engine=None) -> EnforcedQuery:
        out = enforce(sql, self.schema, self.resolver, self.principal, dialect)
        if out.population_check is not None:
            if engine is None:   # fail closed: the check needs the database
                raise PolicyDenied("Whether a protected value is recorded cannot be checked here for your role.")
            check_population(out.population_check, engine, self.schema, self.min_group_size)
        return out

    def ai_may_see_result(self, classes: set) -> bool:
        return bool(self.settings.get("ai_send_results", False)) and ai_may_receive(classes, self.ai_max_class)
