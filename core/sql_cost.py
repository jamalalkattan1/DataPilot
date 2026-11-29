"""Work estimate of a SQLite query plan, and the gate that refuses a catastrophic one (P-39, ADR-020, technique T-09).

A ``LIMIT`` bounds what a query returns, not what the database does to produce it: a sort, an aggregate, a ``DISTINCT`` or a
nested loop reads all of its input first. SQLite's ``EXPLAIN QUERY PLAN`` has operators but no cardinality estimates, so the
work is estimated from the plan's shape: the running product of the full scans in each loop nest, sized by the base tables'
row counts and, for a materialised CTE or subquery, by the scans that fill it. The gate fails open (unknown plan, unknown
sizes): the database timeout still bounds whatever it lets through.

Faithful port of ``sqlite_plan_cost`` / ``_SqliteWalk`` / ``cost_refusal`` from vdavamse/schemagraph
(``src/schemagraph/agent/cost.py``, Apache License 2.0; see THIRD_PARTY_NOTICES.md). Differences, all at the interface:
names are resolved from DATAPILOT's schema (row counts collected at indexing) and from the query's own aliases/CTEs via
sqlglot; the threshold is ``Config.SQLITE_MAX_PLAN_ROWS`` (default = schemagraph's calibrated 1e11)."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, NamedTuple

import sqlglot
from sqlglot import exp

# schemagraph's calibration: refused above this many estimated row visits (805 stored Spider2 candidates: 0 correct ones above it).
SQLITE_MAX_LOOP_ROWS = 1e11


def _unknown(_name: str) -> None:
    return None


@dataclass(frozen=True)
class SqliteNames:
    """What the estimate knows about a name as the plan prints it (often an alias)."""

    table_rows: Callable[[str], int | None]
    source: Callable[[str], str | None] = _unknown
    max_rows: Callable[[str], int | None] = _unknown


_SQLITE_OLD_FORMAT = ("SCAN TABLE ", "SEARCH TABLE ")
_SQLITE_NAMED_RESULTS = ("MATERIALIZE ", "CO-ROUTINE ")


def cost_refusal(rows: float | None, reason: str, max_rows: float) -> str | None:
    """Why a planned query is refused, or None when it may run (fails open when there is no estimate)."""
    if rows is None or rows <= max_rows:
        return None
    return (f"the plan would process about {rows:.1e} rows ({reason}); add join conditions or filters, filter or aggregate "
            "before joining, and avoid correlated subqueries over large tables")


def sqlite_plan_cost(plan_lines: Iterable, names: SqliteNames) -> tuple[float | None, str]:
    """Estimated row visits of a SQLite ``EXPLAIN QUERY PLAN`` given its ``(id, parent, unused, detail)`` rows."""
    children: dict[Any, list[tuple[Any, str]]] = {}
    for line in plan_lines:
        detail = str(line[3])
        if detail.startswith(_SQLITE_OLD_FORMAT):
            return None, ""
        children.setdefault(line[1], []).append((line[0], detail))
    walk = _SqliteWalk(children, names)
    nest = walk.nest(0, 1.0)
    return nest.work, nest.reason


class _Nest(NamedTuple):
    work: float
    reason: str
    rows: float


class _SqliteWalk:
    def __init__(self, children: dict[Any, list[tuple[Any, str]]], names: SqliteNames) -> None:
        self.children = children
        self.names = names
        self.filled: dict[str, float] = {}

    def size(self, name: str) -> float:
        source = (self.names.source(name) or name).lower()
        if source in self.filled:
            return self.filled[source]
        return float(self.names.table_rows(name) or 1)

    def fill(self, name: str, rows: float) -> None:
        bound = self.names.max_rows(name)
        self.filled[name.lower()] = rows if bound is None else min(rows, max(1.0, bound))

    def nest(self, parent: Any, outer: float) -> _Nest:
        product = outer
        scanned = 1.0
        scans: list[str] = []
        sub_rows = 0.0
        work = 0.0
        largest = (0.0, "")
        for node_id, detail in self.children.get(parent, []):
            words = detail.split()
            name = words[1] if len(words) > 1 else ""
            term = (0.0, "")
            if detail.startswith("SCAN ") and "CONSTANT ROW" not in detail:
                size = self.size(name)
                product *= max(1.0, size)
                scanned *= max(1.0, size)
                scans.append(f"SCAN {name} ({size:,.0f} rows)")
                term = (product, _loop_reason(scans, outer))
            elif detail.startswith("SEARCH "):
                if "AUTOMATIC" in detail:
                    work += self.size(name)
                term = (product, f"{detail} once per outer row ({product:.1e} lookups)")
            elif detail.startswith("USE TEMP B-TREE"):
                term = (product, f"{detail} over {product:.1e} rows")
            elif "BLOOM FILTER" in detail:
                continue
            elif detail.startswith("CORRELATED "):
                sub = self.nest(node_id, product)
                term = (sub.work, sub.reason)
            else:
                sub = self.nest(node_id, 1.0)
                if detail.startswith(_SQLITE_NAMED_RESULTS):
                    self.fill(name, sub.rows)
                sub_rows += sub.rows
                term = (sub.work, sub.reason)
            work += term[0]
            largest = max(largest, term, key=lambda item: item[0])
        rows = scanned if scans else (sub_rows or 1.0)
        return _Nest(work, largest[1], rows)


def _loop_reason(scans: list[str], outer: float) -> str:
    loops = " × ".join(scans)
    if outer > 1:
        return f"correlated subquery run {outer:.1e} times: {loops}"
    return f"nested loop: {loops}" if len(scans) > 1 else loops


# ------------------------------------------------------------------------------------------- DATAPILOT integration (interface)
def names_for(sql: str, schema) -> SqliteNames:
    """Resolve plan names: aliases -> base tables (row counts from the schema), aliases of CTEs -> the CTE, literal LIMIT /
    scalar aggregates of a CTE -> its row bound."""
    rows = {t.lower(): info.get("row_count") for t, info in (getattr(schema, "tables", None) or {}).items()}
    alias_table: dict[str, str] = {}
    alias_source: dict[str, str] = {}
    cte_bound: dict[str, int] = {}
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
        ctes = {c.alias.lower() for c in tree.find_all(exp.CTE) if c.alias}
        for cte in tree.find_all(exp.CTE):
            body = cte.this
            if isinstance(body, exp.Select):
                lim = body.args.get("limit")
                if lim is not None and isinstance(lim.expression, exp.Literal) and lim.expression.is_int:
                    cte_bound[cte.alias.lower()] = int(lim.expression.this)
                elif body.find(exp.AggFunc) is not None and not body.args.get("group"):
                    cte_bound[cte.alias.lower()] = 1
        for t in tree.find_all(exp.Table):
            name = (t.name or "").lower()
            alias = (t.alias_or_name or "").lower()
            if name in ctes:
                alias_source[alias] = name
            else:
                alias_table[alias] = name
    except Exception:  # noqa: BLE001 - unparseable SQL: sizes unknown, the gate fails open
        pass

    def table_rows(name: str) -> int | None:
        n = name.lower()
        value = rows.get(alias_table.get(n, n))
        return int(value) if isinstance(value, (int, float)) and value is not None else None

    return SqliteNames(table_rows=table_rows, source=lambda n: alias_source.get(n.lower()),
                       max_rows=lambda n: cte_bound.get(n.lower()))
