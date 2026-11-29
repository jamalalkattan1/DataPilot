"""Financial-accuracy guardrails applied to generated SQL after it has passed the safety validator.

 * Mixed currencies: summing / averaging a monetary column of a table that stores amounts in more than one currency,
   without grouping by or filtering on the currency, would silently add different currencies. When this happens in the
   final SELECT it is rejected so the pipeline can repair it (or ask the user), never executed; inside a CTE or subquery
   (intermediate figures, e.g. payments per invoice) it is only reported as a warning.
 * Status filter: aggregating a transaction-like table without any condition on its status column includes
   reversed / cancelled / pending rows; this is reported as a warning because the question may genuinely want all rows.

The checks are name-and-data based (no bank-specific table names): a currency column is one whose name expands to
'currency', a money column one whose name expands to amount / balance / principal / outstanding / exposure / etc."""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from config import Config
from core import db_connector, query_executor
from core.rag import financial_columns, lexicon

MONEY_WORDS = {"amount", "balance", "principal", "outstanding", "exposure", "limit", "fee", "charge", "premium", "debit", "credit",
               "deposit", "withdrawal", "interest", "payment", "price", "total", "value"}
NOT_MONEY = {"rate", "count", "number", "percent", "percentage", "id", "code", "date", "days", "ratio", "score", "age"}
STATUS_WORDS = {"status", "state"}
AGG = (exp.Sum, exp.Avg)
STATUS_BAD_VALUES = re.compile(r"revers|cancel|pend|fail|void|reject|declin", re.I)


def _words(name: str) -> set:
    return set(lexicon.expand_identifier(name))


def is_currency_column(name: str) -> bool:
    w = _words(name)
    return "currency" in w and not (w & {"rate", "exchange"})


def _prefix(name: str) -> str:
    return re.split(r"[_\W]|(?<=[a-z])(?=[A-Z])", name.strip())[0].lower()


def _currency_of(amount: str, ccy_cols: list, cols: list) -> str | None:
    """E11 (2026-11-28): the currency column that belongs to an amount column. A table with several amounts often stores one
    currency per amount (TXN_AMT with TXN_CCY, BLL_AMT with BLL_CCY, STL_AMT with STL_CCY): the one sharing the amount's name
    prefix is its currency. When the amount has none, but every currency column is the partner of another amount, the amount is
    not in any of those currencies (None: not checked). Otherwise the first currency column is used, as before."""
    p = _prefix(amount)
    own = [c for c in ccy_cols if _prefix(c) == p and p]
    if own:
        return own[0]
    other_amounts = {_prefix(c) for c in cols if is_money_column(c) and c.lower() != amount.lower()}
    if p and all(_prefix(c) in other_amounts for c in ccy_cols):
        return None
    return ccy_cols[0]


def is_money_column(name: str) -> bool:
    w = _words(name)
    return bool(w & MONEY_WORDS) and not (w & NOT_MONEY - {"total", "value"} & w) and not is_currency_column(name)


def _alias_map(tree) -> dict:
    out = {}
    for t in tree.find_all(exp.Table):
        out[(t.alias or t.name).lower()] = t.name.lower()
    return out


def _is_key(schema, table: str, column: str, engine, cache: dict) -> bool:
    """True when `column` identifies one row of `table`: a single-column primary key or unique constraint, or (when an engine is
    available) a column whose values are all distinct."""
    info = schema.tables.get(table) or {}
    pk = [p.lower() for p in (info.get("primary_key") or [])]
    if pk == [column.lower()]:
        return True
    if any([c.lower() for c in (u.get("columns") or [])] == [column.lower()] for u in (info.get("unique_constraints") or [])):
        return True
    if engine is None:
        return False
    key = ("__key__", table, column)
    if key not in cache:
        try:
            r = query_executor.execute_query(engine, f"SELECT COUNT(*) AS n, COUNT(DISTINCT {column}) AS d FROM {table}", 5, 5)
            row = r["rows"][0]
            cache[key] = int(row["n"]) > 0 and int(row["n"]) == int(row["d"])
        except Exception:  # noqa: BLE001
            cache[key] = False
    return cache[key]


def _grouped_through_currency_key(tree, aliases: dict, known: dict, schema, table: str, ccy: str, engine, cache: dict) -> bool:
    """True when `table.ccy` is equi-joined to the key of another table (a currency master) and the query groups by a column of
    that table: each group then still holds exactly one currency (e.g. GROUP BY currency.currency_name after
    JOIN currency ON loan.currency_code = currency.currency_code)."""
    grouped = set()
    for g in tree.find_all(exp.Group):
        for c in g.find_all(exp.Column):
            if c.table and aliases.get(c.table.lower()):
                grouped.add(known.get(aliases[c.table.lower()]))
    grouped.discard(None)
    grouped.discard(table)
    if not grouped:
        return False
    for eq in tree.find_all(exp.EQ):
        left, right = eq.left, eq.right
        if not (isinstance(left, exp.Column) and isinstance(right, exp.Column) and left.table and right.table):
            continue
        sides = [(known.get(aliases.get(s.table.lower(), "")), s.name) for s in (left, right)]
        for (t1, c1), (t2, c2) in (sides, sides[::-1]):
            if t1 == table and c1.lower() == ccy.lower() and t2 in grouped and _is_key(schema, t2, c2, engine, cache):
                return True
    return False


ADDRESS_WORDS = {"address", "street", "city", "country", "postal", "postcode", "zip", "province", "region", "county", "town"}
LIFECYCLE_VALUES = re.compile(r"(?i)^\s*(revers|cancel|pend|fail|void|reject|declin|paid|unpaid|open|closed|complet|settled|posted|"
                              r"active|inactive|approved|draft|refund|overdue|due|processing|shipped|delivered|new|done|expired|"
                              r"success|error|hold|blocked|disputed|written|charged)")


def _is_status_column(table: str, column: str, cols: list, engine, cache: dict) -> bool:
    """A record-lifecycle column (paid / pending / reversed ...). 'state' is ambiguous in English: next to address columns
    (BillingCity, BillingCountry, ...) it is a region, so it counts only when its values read as lifecycle states. With an engine
    the column's own values decide for both words; without one, 'status' counts and 'state' counts only away from address columns."""
    w = _words(column)
    if not (w & STATUS_WORDS) or w & {"kyc"}:
        return False
    if "status" in w:
        # unambiguous: the original name rule, no data probe (a probe here would run before EXPLAIN validation, also against
        # objects a concurrent schema change removed - tests/test_schema_evolution.py)
        return True
    prefix = re.split(r"(?i)_?(status|state)$", column)[0].lower()
    address_like = any(_words(c) & ADDRESS_WORDS and (not prefix or c.lower().startswith(prefix)) for c in cols if c != column)
    if engine is None:
        return "status" in w or not address_like
    key = ("__status__", table, column)
    if key not in cache:
        try:
            r = query_executor.execute_query(engine, db_connector.limit_select(
                engine, f"SELECT DISTINCT {column} AS v FROM {table} WHERE {column} IS NOT NULL", 40), 5, 40)
            vals = [str(x["v"]) for x in r["rows"]]
            lifecycle = sum(bool(LIFECYCLE_VALUES.match(v)) for v in vals)
            cache[key] = bool(vals) and lifecycle >= max(1, len(vals) // 3) and not (address_like and lifecycle < len(vals) / 2)
        except Exception:  # noqa: BLE001 - unknown values: fall back to the name rule
            cache[key] = "status" in w or not address_like
    return cache[key]


class ClarificationNeeded(Exception):
    """The meaning of a financial field is not established; the user must say which one is meant."""


def _stated_balance_kind(question: str | None, column: str, alternatives: list) -> str | None:
    """The question itself names the balance kind ("... available balance ...") and the column's abbreviation is a prefix of that
    kind (av_bl -> available). Returns the kind only when exactly one stated kind fits the column; otherwise None (ask the user)."""
    if not question:
        return None
    q = " ".join(re.findall(r"[a-z]+", question.lower()))
    toks = [t for t in re.split(r"[^a-z0-9]+", column.lower()) if t and t not in ("bl", "bal", "balance", "amt")]
    stated = [a.replace("_balance", "") for a in alternatives if f"{a.replace('_balance', '')} balance" in q]
    fits = [w for w in stated if any(len(t) >= 2 and w.startswith(t) for t in toks)]
    if not fits:
        # RC-11 (banking full run, 2026-11-22): 'closing balance' on a statement's CLS_BAL was refused as an unknown balance kind.
        # A period balance (closing / opening / ending / beginning / previous) is its own well-defined kind; it is accepted only
        # when the question names it and the column's abbreviation spells it (cls -> closing, opn -> opening, prv -> previous).
        stated = [w for w in PERIOD_BALANCE_KINDS if f"{w} balance" in q]
        fits = [w for w in stated if any(len(t) >= 2 and _spells(t, w) for t in toks)]
    return fits[0] if len(fits) == 1 else None


PERIOD_BALANCE_KINDS = ("closing", "opening", "ending", "beginning", "previous", "starting")


def _spells(abbr: str, word: str) -> bool:
    """abbr is a prefix of word, or its letters appear in order in word with the same first letter (cls -> closing)."""
    if word.startswith(abbr):
        return True
    if not abbr or abbr[0] != word[0]:
        return False
    it = iter(word)
    return all(ch in it for ch in abbr)


def check(sql: str, schema, engine=None, dialect: str | None = None, distinct_cache: dict | None = None,
          approved: set | None = None, question: str | None = None) -> dict:
    """Returns {'errors': [...], 'warnings': [...], 'clarifications': [...]}. `approved` holds 'table.column' pairs whose
    meaning a user with authority has already confirmed. `question` lets the user's own words resolve an ambiguous balance kind."""
    res = {"errors": [], "warnings": [], "clarifications": []}
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001
        return res
    aliases = _alias_map(tree)
    tables_in_query = set(aliases.values())
    known = {t.lower(): t for t in schema.tables}
    group_cols = {c.name.lower() for g in tree.find_all(exp.Group) for c in g.find_all(exp.Column)}
    where = tree.find(exp.Where)
    where_cols = {c.name.lower() for c in where.find_all(exp.Column)} if where else set()
    cond_text = where.sql().lower() if where else ""
    cache = distinct_cache if distinct_cache is not None else {}

    def currency_count(table: str, column: str) -> int | None:
        key = (table, column)
        if key not in cache:
            try:
                r = query_executor.execute_query(engine, "SELECT COUNT(*) AS n FROM (" + db_connector.limit_select(engine, f"SELECT DISTINCT {column} FROM {table}", 3) + ") x", 5, 5)
                cache[key] = int(r["rows"][0]["n"])
            except Exception:  # noqa: BLE001
                cache[key] = None
        return cache[key]

    approved = {a.lower() for a in (approved or set())}
    for col in tree.find_all(exp.Column):
        tname = aliases.get((col.table or "").lower()) if col.table else None
        for t in ([tname] if tname else sorted(tables_in_query)):
            real = known.get(t or "")
            if not real:
                continue
            names = {c["name"].lower(): c["name"] for c in schema.tables[real]["columns"]}
            if col.name.lower() not in names or f"{real}.{names[col.name.lower()]}".lower() in approved:
                continue
            fin = financial_columns.infer(names[col.name.lower()])
            if not fin or fin["fin_type"] != "balance (type unresolved)":
                continue
            siblings = [n for n in names.values() if (financial_columns.infer(n) or {}).get("fin_type", "").startswith(("balance", "ledger_b", "available_b"))]
            if len(siblings) >= 2:
                kind = _stated_balance_kind(question, names[col.name.lower()], fin["fin_alternatives"])
                if kind:
                    w = (f"'{real}.{names[col.name.lower()]}' was read as the {kind} balance because the question says "
                         f"'{kind} balance' and the column name abbreviates it; the database itself does not say which kind it is.")
                    if w not in res["warnings"]:
                        res["warnings"].append(w)
                    continue
                msg = (f"'{real}.{names[col.name.lower()]}' is a balance but nothing in the database says which kind "
                       f"({' / '.join(a.replace('_balance', '') for a in fin['fin_alternatives'])}); '{real}' has {len(siblings)} balance-like columns. "
                       "Which balance do you mean?")
                if msg not in res["clarifications"]:
                    res["clarifications"].append(msg)
    res["touches_money"] = any(is_money_column(c.name) for a in tree.find_all(*AGG) for c in a.find_all(exp.Column))
    seen = set()
    root = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    for agg in tree.find_all(*AGG):
        at_top = agg.find_ancestor(exp.Select) is root and not agg.find_ancestor(exp.CTE)
        for col in agg.find_all(exp.Column):
            tname = aliases.get((col.table or "").lower()) if col.table else None
            candidates = [tname] if tname else sorted(tables_in_query)
            for t in candidates:
                real = known.get(t or "")
                if not real or (real, col.name) in seen:
                    continue
                cols = [c["name"] for c in schema.tables[real]["columns"]]
                if col.name not in cols and col.name.lower() not in {c.lower() for c in cols}:
                    continue
                if not is_money_column(col.name):
                    continue
                ccy_cols = [c for c in cols if is_currency_column(c)]
                if not ccy_cols:
                    continue
                seen.add((real, col.name))
                ccy = _currency_of(col.name, ccy_cols, cols) if Config.FIN_PAIR_CURRENCY else ccy_cols[0]
                if ccy is None:
                    continue
                if {c.lower() for c in ccy_cols} & (group_cols | where_cols):
                    continue
                if _grouped_through_currency_key(tree, aliases, known, schema, real, ccy, engine, cache):
                    continue
                n = currency_count(real, ccy) if engine is not None else None
                if n is None or n > 1:
                    (res["errors"] if at_top else res["warnings"]).append(
                        f"The query adds up '{col.name}' from '{real}', which holds amounts in more than one currency, "
                        f"without grouping by or filtering on '{ccy}'. Group by {ccy} (or filter to one currency) so different "
                        "currencies are never combined.")
    for agg_t in sorted(tables_in_query):
        real = known.get(agg_t)
        if not real or not tree.find(*AGG, exp.Count):
            continue
        cols = [c["name"] for c in schema.tables[real]["columns"]]
        status = [c for c in cols if _is_status_column(real, c, cols, engine, cache)]
        if not status or not any(is_money_column(c) for c in cols):
            continue
        if {c.lower() for c in status} & (where_cols | group_cols):
            continue
        res["warnings"].append(
            f"'{real}' has a status column ({status[0]}) but the query does not filter or group by it, so pending, reversed or "
            "cancelled records may be included.")
        break
    return res
