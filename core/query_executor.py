"""Section 10: Query Execution. Runs an already-validated, read-only SQL
statement and returns rows/columns/timing in a JSON-friendly shape."""
from __future__ import annotations

import json
import re
import time

from sqlalchemy.exc import SQLAlchemyError

from core import db_connector
from core.safety import redact_secrets


class ExecutionError(Exception):
    pass


def _unique_names(names: list) -> list:
    seen: dict = {}
    out = []
    for name in names:
        count = seen.get(name, 0) + 1
        seen[name] = count
        out.append(name if count == 1 else f"{name}_{count}")
    return out


def _error_text(exc: Exception) -> str:
    orig = getattr(exc, "orig", None)
    return redact_secrets(str(orig) if orig else str(exc))


def execute_query(engine, sql: str, timeout_seconds: int = 15, max_rows: int | None = None) -> dict:
    started = time.time()
    try:
        with db_connector.read_only_connection(engine, timeout_seconds) as conn:
            result = conn.execute(db_connector.as_text(sql))
            columns = _unique_names(list(result.keys()))
            fetched = result.fetchmany(max_rows + 1) if max_rows else result.fetchall()
            truncated = bool(max_rows) and len(fetched) > max_rows
            rows = [dict(zip(columns, row)) for row in (fetched[:max_rows] if max_rows else fetched)]
    except SQLAlchemyError as exc:
        raise ExecutionError(_error_text(exc)) from exc

    elapsed_ms = round((time.time() - started) * 1000, 1)
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated if max_rows else False,
        "execution_time_ms": elapsed_ms,
    }


def explain_query(engine, sql: str, timeout_seconds: int = 15, schema=None) -> dict:
    """Asks the connected database itself to plan the query without running
    it. Catches errors only the real engine can detect (type mismatches,
    unsupported functions, permissions) and, on PostgreSQL, returns the
    planner's cost estimate. On SQLite, when `schema` (with row counts) is given,
    the plan's estimated row visits are computed (core/sql_cost.py, ADR-020) and
    returned as `estimated_rows` with the dominant term in `cost_reason`."""
    dialect = engine.dialect.name
    try:
        with db_connector.read_only_connection(engine, timeout_seconds) as conn:
            if dialect == "sqlite":
                plan_rows = conn.execute(db_connector.as_text(f"EXPLAIN QUERY PLAN {sql}")).fetchall()
                if schema is None:
                    return {"ok": True, "estimated_cost": None, "estimated_rows": None}
                from core import sql_cost
                rows, reason = sql_cost.sqlite_plan_cost([tuple(r) for r in plan_rows], sql_cost.names_for(sql, schema))
                return {"ok": True, "estimated_cost": None, "estimated_rows": rows, "cost_reason": reason}
            if dialect == "postgresql":
                raw = conn.execute(db_connector.as_text(f"EXPLAIN (FORMAT JSON) {sql}")).scalar()
                plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
                return {"ok": True, "estimated_cost": float(plan.get("Total Cost", 0)),
                        "estimated_rows": int(plan.get("Plan Rows", 0))}
            if dialect == "mssql":
                # estimated plan only (SHOWPLAN_XML: the statement is compiled, not executed); needs the SHOWPLAN permission
                from core.engines import mssql
                conn.exec_driver_sql("SET SHOWPLAN_XML ON")
                try:
                    xml_text = conn.exec_driver_sql(sql).scalar()
                finally:
                    conn.exec_driver_sql("SET SHOWPLAN_XML OFF")
                cost, rows = mssql.showplan_estimate(str(xml_text or ""))
                # SQL Server subtree cost units are not PostgreSQL planner units: reported separately, gated by MSSQL_MAX_PLAN_ROWS
                return {"ok": True, "estimated_cost": None, "estimated_rows": rows, "mssql_subtree_cost": cost}
            conn.execute(db_connector.as_text(f"EXPLAIN {sql}")).fetchall()
            return {"ok": True, "estimated_cost": None, "estimated_rows": None}
    except SQLAlchemyError as exc:
        raise ExecutionError(_error_text(exc)) from exc


def probe_join(engine, left_table: str, left_column: str, right_table: str, right_column: str,
               sample_size: int = 200, timeout_seconds: int = 5) -> dict:
    """Bounded check of whether two columns actually share values: of up to
    `sample_size` non-null values from the left column, how many exist in the
    right column."""
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    sql = (
        f"SELECT COUNT(*) AS sampled, COALESCE(SUM(CASE WHEN EXISTS ("
        f"SELECT 1 FROM {q(right_table)} r WHERE r.{q(right_column)} = s.v) THEN 1 ELSE 0 END), 0) AS matched "
        "FROM (" + db_connector.limit_select(engine, f"SELECT DISTINCT {q(left_column)} AS v FROM {q(left_table)} "
                                             f"WHERE {q(left_column)} IS NOT NULL", sample_size) + ") s"
    )
    try:
        with db_connector.read_only_connection(engine, timeout_seconds) as conn:
            sampled, matched = conn.execute(db_connector.as_text(sql)).fetchone()
        return {"sampled": int(sampled or 0), "matched": int(matched or 0)}
    except SQLAlchemyError as exc:
        raise ExecutionError(_error_text(exc)) from exc
