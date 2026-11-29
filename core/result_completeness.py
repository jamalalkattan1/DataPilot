"""Result completeness: is the returned result the whole answer, an intentionally limited one, or cut off?

Before this module the pipeline knew one thing only: whether the row cap it appends itself (LIMIT MAX_RESULT_ROWS) was reached. A LIMIT
written by the model, rows tied with the last row of a top-N, groups missing from a per-group result, and aggregates computed over a
limited subset all reached the user as if complete.

`assess()` looks at the executed statement (after policy enforcement, so row filters are part of every count) and returns:

  state   complete      the rows are every matching row
          limited       the question asks for N rows (top 5, the highest, first 10) and the result is that N
          truncated     more rows match than were returned (the application row cap, or a LIMIT the question did not ask for)
          unverified    completeness could not be established (a count failed, or an aggregate runs over a limited subset)
  returned / total      rows returned / rows matching without the limit (when counted)
  limit, limit_source   the binding LIMIT and who set it: question | model | application | engine
  ties                  for a limited top-N: True when the next row ties with the last one shown
  missing_groups        for a per-group result over a child table: parent records that have no rows and are not listed
  notes                 plain sentences for the user (shown with every answer that is not plainly complete)

All extra queries are read-only, bounded (timeout) and run on the same enforced statement, so they see exactly the rows the user may
see. Nothing depends on table or column names; intent is read from the question's numbers and ranking words."""
from __future__ import annotations

import logging
import re

import sqlglot
from sqlglot import exp

from core import query_executor

log = logging.getLogger("datapilot.completeness")

_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                 "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20, "twenty-five": 25, "thirty": 30, "fifty": 50, "hundred": 100}
_RANK = re.compile(r"(?i)\b(top|bottom|first|last|highest|lowest|largest|smallest|biggest|most|least|best|worst|cheapest|"
                   r"(most\s+)?expensive|latest|earliest|newest|oldest|maximum|minimum|max|min|leading|single)\b|"
                   r"\b\w+est\b")
_PAGE = re.compile(r"(?i)\b(page|next|skip|offset|after the first)\b")


def _requested_counts(question: str) -> set:
    q = (question or "").lower()
    nums = {int(n) for n in re.findall(r"\b(\d{1,6})\b", q)}
    nums |= {v for w, v in _NUMBER_WORDS.items() if re.search(r"\b" + re.escape(w) + r"\b", q)}
    return nums


def _limit_value(node) -> int | None:
    lim = node.args.get("limit") if node is not None else None
    if lim is None:
        return None
    e = lim.expression if isinstance(lim, exp.Limit) else lim
    try:
        return int(str(e.this if isinstance(e, exp.Literal) else e.sql()))
    except (TypeError, ValueError):
        return None


def _strip_top_limit(tree):
    t = tree.copy()
    for arg in ("limit", "offset", "order"):    # the count needs neither; ORDER BY in a derived table is invalid on some engines
        t.set(arg, None)
    return t


def _count(engine, sql: str, timeout: int) -> int | None:
    try:
        r = query_executor.execute_query(engine, f"SELECT COUNT(*) AS n FROM ({sql}) AS _dp_all", timeout, 1)
        return int(r["rows"][0]["n"])
    except Exception as exc:  # noqa: BLE001
        log.info("Completeness count failed: %s", type(exc).__name__)
        return None


def _order_keys(select) -> list:
    """Output column names of the ORDER BY keys (matched by alias, by expression, or by position); [] if one cannot be mapped."""
    order = select.args.get("order")
    if not order:
        return []
    outs = [(item.alias_or_name, (item.this if isinstance(item, exp.Alias) else item).sql().lower()) for item in select.expressions]
    keys = []
    for o in order.expressions:
        e = o.this
        if isinstance(e, exp.Literal) and not e.is_string and str(e.this).isdigit() and 0 < int(str(e.this)) <= len(outs):
            keys.append(outs[int(str(e.this)) - 1][0])
            continue
        txt = e.sql().lower()
        hit = next((name for name, expr in outs if txt == expr or (isinstance(e, exp.Column) and not e.table and e.name.lower() ==
                                                                   str(name).lower())), None)
        if hit is None:
            return []
        keys.append(hit)
    return keys


def assess(engine, sql: str, result: dict, question: str, dialect: str | None, *, app_limit_added: bool, row_cap: int,
           timeout: int = 15, relationships: list | None = None, schema=None, protection=None) -> dict:
    out = {"state": "complete", "returned": result.get("row_count", len(result.get("rows") or [])), "total": None, "limit": None,
           "limit_source": None, "ties": None, "missing_groups": None, "notes": []}
    n = out["returned"]
    if dialect == "mongodb":
        if result.get("truncated"):
            out.update(state="truncated", limit=row_cap, limit_source="application")
            out["notes"].append(f"Only the first {n:,} documents are shown; more match.")
        return out
    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001
        if result.get("truncated"):
            out.update(state="truncated", limit_source="engine")
        return out
    select = tree if isinstance(tree, exp.Select) else None
    top_limit = _limit_value(tree)
    offset = tree.args.get("offset")

    # an aggregate or a set computed over a LIMITed subquery describes only that subset
    for sub in tree.find_all(exp.Select):
        if sub is not tree and _limit_value(sub) is not None and not (sub.args.get("order") and _requested_counts(question)):
            out.update(state="unverified")
            out["notes"].append("Part of this result is computed over a limited subset of the records (a LIMIT inside the query), "
                                "so it may not cover all matching records.")
            break

    if top_limit is not None and n >= top_limit:
        requested = top_limit in _requested_counts(question) or (top_limit == 1 and _RANK.search(question or ""))
        base = _strip_top_limit(tree).sql(dialect=dialect or None)
        total = _count(engine, base, timeout)
        out.update(limit=top_limit, total=total)
        ranking_by_model = bool(select is not None and select.args.get("order") and _RANK.search(question or ""))
        if app_limit_added and top_limit == row_cap:
            out["limit_source"] = "application"
        elif requested:
            out["limit_source"] = "question"
        elif ranking_by_model:
            out["limit_source"] = "model_ranking"    # a ranking question without a number: the model chose how many to show
        else:
            out["limit_source"] = "model"
        if out["limit_source"] in ("question", "model_ranking"):
            if out["state"] == "complete":
                out["state"] = "limited"
            if out["limit_source"] == "model_ranking" and total is not None and total > n:
                out["notes"].append(f"The question asks for a ranking without saying how many; the top {n:,} of {total:,} are shown.")
            ties = _ties_beyond(engine, tree, select, top_limit, dialect, timeout)
            out["ties"] = ties
            if ties:
                out["notes"].append("Another record has the same ranking value as the one shown, so the answer is not unique."
                                    if top_limit == 1 else
                                    f"Other records tie with the last of the {top_limit:,} shown on the ranking value; which of them "
                                    "are listed is arbitrary.")
        elif total is None:
            out["state"] = "unverified"
            out["notes"].append(f"{n:,} rows are shown; whether more records match could not be checked.")
        elif total > n:
            out["state"] = "truncated"
            out["notes"].append(f"{total:,} records match; only the first {n:,} are shown"
                                + (" (the display limit)." if out["limit_source"] == "application" else
                                   " (the query was limited although the question did not ask for a limit)."))
    elif result.get("truncated"):
        out.update(state="truncated", limit=row_cap, limit_source="engine")
        out["notes"].append(f"Only the first {n:,} rows are shown; more match.")
    if offset is not None:
        out["notes"].append("This is one page of the result (an OFFSET skips earlier rows).")
        if out["state"] == "complete":
            out["state"] = "limited" if _PAGE.search(question or "") else "truncated"

    no_limit_reached = top_limit is None or n < top_limit      # the application's own row cap is always appended
    if out["state"] in ("complete", "unverified") and select is not None and no_limit_reached and relationships is not None:
        missing = _missing_groups(engine, select, relationships, schema, dialect, timeout, protection)
        if missing:
            out["missing_groups"] = missing
            if out["state"] == "complete":
                out["state"] = "incomplete_groups"
            out["notes"].append(f"{missing['missing']:,} of {missing['parents']:,} {missing['parent']} records have no matching "
                                f"{missing['child']} rows and do not appear in this result (their count is 0).")
    return out


def _ties_beyond(engine, tree, select, limit: int, dialect, timeout) -> bool | None:
    if select is None:
        return None
    keys = _order_keys(select)
    if not keys:
        return None
    probe = tree.copy()
    probe.set("limit", exp.Limit(expression=exp.Literal.number(limit + 1)))
    try:
        rows = query_executor.execute_query(engine, probe.sql(dialect=dialect or None), timeout, limit + 1)["rows"]
    except Exception:  # noqa: BLE001
        return None
    if len(rows) <= limit:
        return False
    last, nxt = rows[limit - 1], rows[limit]
    return all(str(last.get(k)) == str(nxt.get(k)) for k in keys)


def _missing_groups(engine, select, relationships: list, schema, dialect, timeout, protection=None) -> dict | None:
    """A per-group result over a parent -> child relationship lists only parents that have child rows unless the child rows are
    LEFT JOINed to the parent. Two shapes: grouped by the child's reference column (FROM child GROUP BY child.parent_id), or grouped
    by a parent column with the child INNER JOINed (FROM parent JOIN child ... GROUP BY parent.key). Returns
    {'parent', 'child', 'parents', 'missing'} when parents without rows exist and are therefore missing from the result."""
    group = select.args.get("group")
    if not group or len(group.expressions) != 1 or not isinstance(group.expressions[0], exp.Column):
        return None
    if select.args.get("where") is not None or select.args.get("having") is not None:
        return None      # a filtered result is not expected to list every parent
    col = group.expressions[0]
    tables = {(t.alias or t.name).lower(): t.name for t in select.find_all(exp.Table)}
    real = {t.lower() for t in tables.values()}
    g_table = tables.get((col.table or "").lower()) if col.table else (next(iter(tables.values())) if len(tables) == 1 else None)
    if not g_table:
        return None

    def left_joined(child_name: str) -> bool:
        for j in select.args.get("joins") or []:
            if isinstance(j.this, exp.Table) and j.this.name.lower() == child_name.lower():
                return (j.side or "").upper() in ("LEFT", "FULL")
        return False
    for r in relationships:
        c_t, c_c, p_t, p_c = (r.get("child_table"), r.get("child_column"), r.get("parent_table"), r.get("parent_column"))
        if not (c_t and p_t and c_c and p_c):
            continue
        shape_a = str(c_t).lower() == g_table.lower() and str(c_c).lower() == col.name.lower()
        # shape B only when the grouping identifies the parent records themselves (their key or their name / title), not when it
        # groups by an attribute of the parent (GROUP BY book.genre counts per genre, and books without rows are irrelevant there)
        pk = [c.lower() for c in ((schema.tables.get(p_t) or {}).get("primary_key") or [])] if schema is not None else []
        identifies = col.name.lower() == str(p_c).lower() or col.name.lower() in pk or bool(
            {w for w in re.split(r"[^a-z]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", col.name).lower()) if w} & {"name", "title", "label"})
        shape_b = (str(p_t).lower() == g_table.lower() and str(c_t).lower() in real and str(c_t).lower() != g_table.lower()
                   and identifies)
        if not (shape_a or shape_b):
            continue
        if shape_a and str(p_t).lower() in real and left_joined(c_t):
            return None
        if shape_b and left_joined(c_t):
            return None        # FROM parent LEFT JOIN child: parents without rows are kept (count 0)
        from core import db_connector
        q = db_connector.quote_ident
        sql = (f"SELECT COUNT(*) AS parents, SUM(CASE WHEN NOT EXISTS (SELECT 1 FROM {q(engine, c_t)} c WHERE c.{q(engine, c_c)} = "
               f"p.{q(engine, p_c)}) THEN 1 ELSE 0 END) AS missing FROM {q(engine, p_t)} p")
        try:
            if protection is not None:     # the user's row filters (and column policies) apply to this count too
                sql = protection.enforce(sql, dialect, engine=engine).sql
            row = query_executor.execute_query(engine, sql, timeout, 1)["rows"][0]
        except Exception:  # noqa: BLE001 - not countable (or not permitted): nothing is claimed
            return None
        if int(row["missing"] or 0) > 0:
            return {"parent": p_t, "child": c_t, "parents": int(row["parents"]), "missing": int(row["missing"])}
        return None
    return None
