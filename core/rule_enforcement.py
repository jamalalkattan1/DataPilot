"""Enforcement of VALIDATED, typed business rules on generated SQL (BUSINESS_RULE_CHECKS, off by default).

A business rule is an organisation's explicit definition (core/business_rules.py). Validated rules are already given to SQL
generation as prompt text; this module checks, on the SQL's syntax tree, whether the statement actually APPLIES a rule whose
term appears in the question. It never invents a definition: only rules that are validated, belong to the tenant and connection,
carry a typed `declaration` and whose bound term occurs in the question are checked.

Declaration types (smallest reliable set):
  status_scope  {"table", "column", "include": [...] | "exclude": [...]}
                The rows the statement can still return must have exactly the declared status set, judged with SET SEMANTICS
                over the column's real value domain (read with one bounded, read-only DISTINCT): "<> 'PAID'", "NOT IN ('PAID')"
                and "IN ('PENDING')" are equivalent when the domain is {PAID, PENDING}. A predicate is evaluated as two sets over
                the domain - the values for which it holds for EVERY row (must) and for SOME row (may) - with SQL's three-valued
                logic for NULL statuses (only IS NULL makes it true). AND intersects, OR unites, NOT swaps and complements; a
                predicate on another column narrows nothing. Anything this module does not evaluate on the status column (LIKE,
                CASE, a subquery, another column, an unknown function) gives NO verdict ("undetermined"), never a guess.
                Design after WrenAI core/wren/src/wren/declared_default_status.py (Apache-2.0); DATAPILOT-own code.
  date_role     {"table", "column"}  a date window on the table must use the declared column (e.g. settled = value date).
  measure       {"table", "column", "aggregate"?}  the answer's aggregate must use the declared column (exposure = outstanding).
Outcomes: satisfied | missing | subset | superset | mismatch | wrong_date_column | other_measure | measure_not_used |
not_applicable | undetermined. Only missing / subset / superset / mismatch / wrong_date_column / other_measure /
measure_not_used are findings; each carries evidence and a plain-language explanation.
"""
from __future__ import annotations

import contextvars
import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

VIOLATIONS = ("missing", "subset", "superset", "mismatch", "wrong_date_column", "other_measure", "measure_not_used")
_MAX_DOMAIN = 200
_CTX: contextvars.ContextVar = contextvars.ContextVar("rule_enforcement", default=None)
_WRAP = (exp.Lower, exp.Upper, exp.Trim)


class Undetermined(Exception):
    pass


# --------------------------------------------------------------------------------------------------- applicable rules
def term_in_question(term: str, question: str) -> bool:
    t = re.escape((term or "").strip().lower())
    return bool(t) and re.search(rf"(?<![a-z0-9]){t}(?![a-z0-9])", (question or "").lower()) is not None


def applicable(rules: list, question: str) -> list:
    """Validated rules with a typed declaration whose bound term occurs in the question."""
    out = []
    for r in rules or []:
        decl = r.get("declaration") or {}
        if (r.get("validation") or "validated") != "validated" or not isinstance(decl, dict) or not decl.get("type"):
            continue
        terms = decl.get("terms") or r.get("terms") or [r.get("name", "")]
        if any(term_in_question(t, question) for t in terms):
            out.append(r)
    return out


def bind(rules: list):
    return _CTX.set(list(rules or []))


def unbind(token) -> None:
    if token is not None:
        try:
            _CTX.reset(token)
        except Exception:  # noqa: BLE001
            pass


def load(rules: list) -> None:
    """Replaces the rules of the request-scoped binding made by bind([]) (no-op when nothing is bound)."""
    cur = _CTX.get()
    if cur is not None:
        cur[:] = list(rules or [])


def grounded_columns() -> set:
    """Lower-case column names whose filter a bound status-scope rule requires."""
    return {str((r.get("declaration") or {}).get("column", "")).lower() for r in current()
            if (r.get("declaration") or {}).get("type") == "status_scope"} - {""}


def current() -> list:
    return _CTX.get() or []


# --------------------------------------------------------------------------------------------------------- helpers
def _real(schema, name):
    n = (name or "").lower()
    return next((t for t in schema.tables if t.lower() == n), None)


def _domain(engine, schema, table, column, cache):
    key = (id(engine), table.lower(), column.lower())
    if key in cache:
        return cache[key]
    from sqlalchemy import text
    from core import db_connector
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    vals = None
    try:
        with db_connector.read_only_connection(engine, 8) as conn:
            rows = conn.execute(text(db_connector.limit_select(engine, f"SELECT DISTINCT {q(column)} FROM {q(table)} "
                                                                       f"WHERE {q(column)} IS NOT NULL", _MAX_DOMAIN + 1))).fetchall()
        vals = None if len(rows) > _MAX_DOMAIN else frozenset(str(r[0]) for r in rows)
    except Exception:  # noqa: BLE001
        vals = None
    cache[key] = vals
    return vals


def _reads(tree, table):
    """(scope, alias) for every scope that reads `table` directly."""
    out = []
    try:
        scopes = list(traverse_scope(tree))
    except Exception:  # noqa: BLE001
        return out
    for sc in scopes:
        for alias, src in sc.sources.items():
            if isinstance(src, exp.Table) and src.name.lower() == table.lower():
                out.append((sc, alias.lower()))
    return out


def _is_col(node, alias, column, single):
    if isinstance(node, exp.Column) and node.name.lower() == column.lower():
        t = (node.table or "").lower()
        return t == alias or (not t and single)
    return False


def _strip(node, alias, column, single):
    """(is_status_column, transform) for col / LOWER(col) / UPPER(col) / TRIM(col)."""
    fns = []
    while isinstance(node, _WRAP):
        fns.append(type(node))
        node = node.this
    if _is_col(node, alias, column, single):
        def tr(v):
            for f in reversed(fns):
                v = v.lower() if f is exp.Lower else v.upper() if f is exp.Upper else v.strip()
            return v
        return True, tr
    return False, None


def _lit(node):
    if isinstance(node, exp.Literal):
        return str(node.this)
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return "-" + str(node.this.this)
    return None


def _touches(node, alias, column, single):
    return any(_is_col(c, alias, column, single) for c in node.find_all(exp.Column))


def _eval(node, alias, column, single, dom):
    """(must, may, null_true_possible) for a predicate."""
    if isinstance(node, exp.Paren):
        return _eval(node.this, alias, column, single, dom)
    if isinstance(node, exp.And):
        m1, y1, n1 = _eval(node.left, alias, column, single, dom)
        m2, y2, n2 = _eval(node.right, alias, column, single, dom)
        return m1 & m2, y1 & y2, n1 and n2
    if isinstance(node, exp.Or):
        m1, y1, n1 = _eval(node.left, alias, column, single, dom)
        m2, y2, n2 = _eval(node.right, alias, column, single, dom)
        return m1 | m2, y1 | y2, n1 or n2
    if isinstance(node, exp.Not):
        inner = node.this
        if isinstance(inner, exp.Is):                      # NOT (x IS NULL) = IS NOT NULL
            m, y, _n = _eval(inner, alias, column, single, dom)
            return dom - y, dom - m, False
        m, y, _n = _eval(inner, alias, column, single, dom)
        return dom - y, dom - m, False                     # NOT of an unknown stays unknown for NULL rows
    if not _touches(node, alias, column, single):
        return frozenset(), dom, True                      # another column: narrows nothing
    if isinstance(node, (exp.EQ, exp.NEQ)):
        a, b = node.this, node.expression
        ok, tr = _strip(a, alias, column, single)
        lit = _lit(b)
        if not ok:
            ok, tr = _strip(b, alias, column, single)
            lit = _lit(a)
        if not ok or lit is None:
            raise Undetermined(node.sql())
        hit = frozenset(v for v in dom if tr(v) == lit)
        s = hit if isinstance(node, exp.EQ) else dom - hit
        return s, s, False
    if isinstance(node, exp.In):
        ok, tr = _strip(node.this, alias, column, single)
        lits = [_lit(x) for x in node.expressions]
        if not ok or node.args.get("query") is not None or any(x is None for x in lits) or not lits:
            raise Undetermined(node.sql())
        s = frozenset(v for v in dom if tr(v) in set(lits))
        return s, s, False
    if isinstance(node, exp.Is):
        ok, _tr = _strip(node.this, alias, column, single)
        if ok and isinstance(node.expression, exp.Null):
            return frozenset(), frozenset(), True          # only NULL rows
        raise Undetermined(node.sql())
    raise Undetermined(node.sql())


_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


def _scalar_operand(scope) -> bool:
    sub = scope.expression.parent
    return isinstance(sub, exp.Subquery) and (isinstance(sub.parent, _COMPARISONS) or isinstance(sub.parent, exp.Select))


def _predicates(scope, alias):
    sel = scope.expression
    preds = []
    if isinstance(sel, exp.Select):
        w = sel.args.get("where")
        if w is not None:
            preds.append(w.this)
        for j in sel.args.get("joins") or []:
            on = j.args.get("on")
            if on is None:
                continue
            side = (j.args.get("side") or "").upper()
            tgt = j.this
            tgt_alias = (tgt.alias or tgt.name).lower() if isinstance(tgt, exp.Table) else None
            if side in ("LEFT", "RIGHT", "FULL") and tgt_alias == alias:
                preds.append(("OUTER", on))                # an outer join ON does not remove rows of its own table
            else:
                preds.append(on)
    return preds


def _status_scope(tree, decl, engine, schema, cache):
    table = _real(schema, decl.get("table"))
    if table is None:
        return {"outcome": "not_applicable", "reason": "the rule's table is not in this database"}
    column = next((c["name"] for c in schema.tables[table]["columns"] if c["name"].lower() == str(decl.get("column")).lower()), None)
    if column is None:
        return {"outcome": "not_applicable", "reason": "the rule's column is not in this database"}
    reads = _reads(tree, table)
    if not reads:
        return {"outcome": "not_applicable", "reason": f"the statement does not read {table}"}
    dom = _domain(engine, schema, table, column, cache)
    if dom is None:
        return {"outcome": "undetermined", "reason": "the column's value domain is too large or could not be read"}
    if decl.get("include") is not None:
        required = frozenset(v for v in dom if v in set(map(str, decl["include"])))
    else:
        required = dom - frozenset(map(str, decl.get("exclude") or []))
    verdicts = []
    for sc, alias in reads:
        if _scalar_operand(sc):
            # a scalar subquery used as a value (status = (SELECT MAX(status) ...)) does not define the rows the question is
            # about, so whether the rule applies inside it is not decidable here
            verdicts.append({"outcome": "undetermined", "reason": "the table is read in a scalar subquery used as a value"})
            continue
        single = len([s for s in sc.sources.values() if isinstance(s, exp.Table)]) == 1
        may, null_ok = dom, True
        try:
            for p in _predicates(sc, alias):
                if isinstance(p, tuple):
                    if _touches(p[1], alias, column, single):
                        raise Undetermined("outer join condition on the status column")
                    continue
                _m, y, n = _eval(p, alias, column, single, dom)
                may, null_ok = may & y, null_ok and n
            having = sc.expression.args.get("having") if isinstance(sc.expression, exp.Select) else None
            if having is not None and _touches(having.this, alias, column, single):
                raise Undetermined("HAVING on the status column")
        except Undetermined as exc:
            verdicts.append({"outcome": "undetermined", "reason": f"not evaluated: {str(exc)[:120]}"})
            continue
        if may == required and not null_ok:
            oc = "satisfied"
        elif may == dom and required != dom:
            oc = "missing"
        elif may < required and not null_ok:
            oc = "subset"
        elif may >= required:
            oc = "superset"
        else:
            oc = "mismatch"
        verdicts.append({"outcome": oc, "retained": sorted(may), "required": sorted(required), "null_rows_kept": null_ok,
                         "table": table, "column": column})
    bad = [v for v in verdicts if v["outcome"] in VIOLATIONS]
    if bad:
        return bad[0]
    if any(v["outcome"] == "undetermined" for v in verdicts):
        return next(v for v in verdicts if v["outcome"] == "undetermined")
    return verdicts[0]


_DATE_LIT = re.compile(r"^\d{4}(-\d{2}){0,2}([ T].*)?$|^\d{4}-\d{2}%?$|^\d{4}%$|^\d{4}-\d{2}-%$")


def _date_filtered_columns(tree, table):
    cols = set()
    for sc, alias in _reads(tree, table):
        single = len([s for s in sc.sources.values() if isinstance(s, exp.Table)]) == 1
        for p in _predicates(sc, alias):
            node = p[1] if isinstance(p, tuple) else p
            for cmp in node.find_all(exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.Like):
                lits = [x for x in cmp.find_all(exp.Literal) if x.is_string and _DATE_LIT.match(str(x.this))]
                if not lits:
                    continue
                for c in cmp.find_all(exp.Column):
                    t = (c.table or "").lower()
                    if t == alias or (not t and single):
                        cols.add(c.name.lower())
    return cols


def _date_role(tree, decl, schema):
    table = _real(schema, decl.get("table"))
    if table is None or not _reads(tree, table):
        return {"outcome": "not_applicable", "reason": "the statement does not read the rule's table"}
    want = str(decl.get("column")).lower()
    cols = _date_filtered_columns(tree, table)
    if not cols:
        return {"outcome": "not_applicable", "reason": "no date filter on the rule's table"}
    if want in cols:
        return {"outcome": "satisfied", "date_columns_filtered": sorted(cols), "table": table, "column": want}
    return {"outcome": "wrong_date_column", "date_columns_filtered": sorted(cols), "required": want, "table": table, "column": want}


def _measure(tree, decl, schema):
    table = _real(schema, decl.get("table"))
    want = str(decl.get("column")).lower()
    if table is None:
        return {"outcome": "not_applicable", "reason": "the rule's table is not in this database"}
    reads = _reads(tree, table)
    if not reads:
        return {"outcome": "measure_not_used", "required": f"{table}.{want}", "table": table, "column": want}
    used, other = False, set()
    for sc, alias in reads:
        single = len([s for s in sc.sources.values() if isinstance(s, exp.Table)]) == 1
        for agg in sc.expression.find_all(exp.AggFunc):
            mine = [c for c in agg.find_all(exp.Column) if (c.table or "").lower() == alias or (not (c.table or "") and single)]
            names = {c.name.lower() for c in mine}
            fn = type(agg).__name__.upper()
            if names == {want} and (not decl.get("aggregate") or decl["aggregate"].upper() == fn):
                used = True                       # the declared measure alone (SUM(principal + outstanding) is not exposure)
            else:
                other |= names - {want} if names - {want} else (names if names else set())
    if used and not other:
        return {"outcome": "satisfied", "table": table, "column": want}
    if other:
        return {"outcome": "other_measure", "aggregated": sorted(other), "required": f"{table}.{want}", "table": table, "column": want}
    return {"outcome": "measure_not_used", "required": f"{table}.{want}", "table": table, "column": want}


# ------------------------------------------------------------------------------------------------------------- entry
def judge(sql: str, rules: list, engine, schema, dialect: str | None = None, cache: dict | None = None) -> list[dict]:
    """[{rule, version, type, outcome, evidence..., explanation}] for every applicable rule (already filtered by term)."""
    cache = {} if cache is None else cache
    try:
        tree = sqlglot.parse_one(sql, read=dialect or "sqlite")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rules or []:
        d = r.get("declaration") or {}
        try:
            if d.get("type") == "status_scope":
                v = _status_scope(tree, d, engine, schema, cache)
            elif d.get("type") == "date_role":
                v = _date_role(tree, d, schema)
            elif d.get("type") == "measure":
                v = _measure(tree, d, schema)
            else:
                v = {"outcome": "not_applicable", "reason": "unknown declaration type"}
        except Exception as exc:  # noqa: BLE001 - no verdict rather than a wrong one
            v = {"outcome": "undetermined", "reason": type(exc).__name__}
        v = {"rule": r.get("name"), "version": r.get("version"), "type": d.get("type"), "definition": r.get("definition"),
             "declared": {k: [str(x) for x in d[k]] for k in ("include", "exclude") if d.get(k) is not None}, **v}
        v["explanation"] = _explain(r, v)
        out.append(v)
    return out


def _explain(r, v) -> str:
    n, oc = r.get("name"), v["outcome"]
    if oc == "satisfied":
        return f"The organisation rule '{n}' is applied."
    if oc == "missing":
        return (f"The question uses '{n}', which the organisation defines as: {r.get('definition')} The query does not restrict "
                f"{v['table']}.{v['column']} accordingly (it keeps {', '.join(v['retained'])}; the rule keeps {', '.join(v['required'])}).")
    if oc in ("subset", "superset", "mismatch"):
        how = {"subset": "keeps fewer values than", "superset": "keeps more values than", "mismatch": "keeps different values from"}[oc]
        extra = " It also keeps rows whose status is empty." if v.get("null_rows_kept") else ""
        return (f"The query's filter on {v['table']}.{v['column']} {how} the organisation rule '{n}' ({r.get('definition')}): "
                f"query keeps {', '.join(v['retained']) or 'none'}; the rule keeps {', '.join(v['required'])}.{extra}")
    if oc == "wrong_date_column":
        return (f"The organisation rule '{n}' dates this event by {v['table']}.{v['required']}; the query filters "
                f"{', '.join(v['date_columns_filtered'])} instead.")
    if oc == "other_measure":
        return (f"The organisation rule '{n}' measures this as {v['required']}; the query aggregates {', '.join(v['aggregated'])}.")
    if oc == "measure_not_used":
        return f"The organisation rule '{n}' measures this as {v['required']}, which the query does not use."
    return v.get("reason") or oc


def findings(sql: str, engine, schema, dialect: str | None = None) -> list[dict]:
    """Violations of the rules bound for this question (current()); [] when none apply."""
    rules = current()
    if not rules:
        return []
    return [v for v in judge(sql, rules, engine, schema, dialect) if v["outcome"] in VIOLATIONS]


def _declared_filter(f: dict) -> str:
    d = f.get("declared") or {}
    if d.get("include") is not None:
        return f"{f['table']}.{f['column']} IN ({', '.join(repr(x) for x in d['include'])})"
    return f"{f['table']}.{f['column']} NOT IN ({', '.join(repr(x) for x in d.get('exclude') or [])}) (and not NULL)"


def user_message(f: dict) -> str:
    """Finding text for the user: the rule, its definition and what the query does differently. It names only the values the
    rule declares, never values read from the data (which may come from rows or columns the user is not permitted to see)."""
    n, oc, d = f.get("rule"), f["outcome"], f.get("definition") or ""
    if oc == "missing":
        return f"the organisation rule '{n}' ({d}) is not applied: the query does not restrict {f['table']}.{f['column']}."
    if oc in ("subset", "superset", "mismatch"):
        how = {"subset": "keeps fewer rows than", "superset": "keeps more rows than", "mismatch": "keeps different rows from"}[oc]
        return f"the query's filter on {f['table']}.{f['column']} {how} the organisation rule '{n}' ({d})."
    if oc == "wrong_date_column":
        return (f"the organisation rule '{n}' dates this by {f['table']}.{f['required']}; the query filters "
                f"{', '.join(f['date_columns_filtered'])} instead.")
    if oc in ("other_measure", "measure_not_used"):
        return f"the organisation rule '{n}' measures this as {f['required']}; the query does not."
    return f"the organisation rule '{n}' may not be applied."


def hint(f: dict) -> str:
    """Repair hint for the model: the rule and the filter it declares (declared values only; see user_message)."""
    oc = f["outcome"]
    if oc in ("missing", "subset", "superset", "mismatch"):
        return (f"The question uses '{f['rule']}', which the organisation defines as: {f.get('definition') or ''} "
                f"Filter rows with {_declared_filter(f)}.")
    if oc == "wrong_date_column":
        return f"The organisation rule '{f['rule']}' dates this by {f['table']}.{f['required']}: apply the date range to it."
    if oc in ("other_measure", "measure_not_used"):
        return f"The organisation rule '{f['rule']}' measures this as {f['required']}: aggregate it."
    return f.get("explanation", "")
