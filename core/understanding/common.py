"""Shared helpers of the understanding pipeline: evidence records, tiers, bounded read-only SQL."""
from __future__ import annotations

import time

from sqlalchemy import text

from core import db_connector

TIERS = ("observed", "strong", "supported", "weak", "ambiguous", "unknown")


def tier_of(confidence: float | None, *, observed: bool = False, ambiguous: bool = False, unknown: bool = False) -> str:
    if unknown:
        return "unknown"
    if observed:
        return "observed"
    if ambiguous:
        return "ambiguous"
    c = float(confidence or 0)
    return "strong" if c >= 0.75 else ("supported" if c >= 0.5 else "weak")


def claim(value, confidence: float, evidence: list, *, observed: bool = False, ambiguous: bool = False, alternatives=None,
          stage: int = 0) -> dict:
    """One conclusion with its evidence. `observed` = read directly from the database (a declaration or a counted fact)."""
    return {"value": value, "confidence": round(float(confidence), 3), "tier": tier_of(confidence, observed=observed,
                                                                                         ambiguous=ambiguous, unknown=value is None),
            "evidence": [str(e) for e in evidence], "alternatives": list(alternatives or []), "stage": stage}


class Reader:
    """Bounded, read-only, time-limited queries for the stages (one connection reused, per-statement deadline)."""

    def __init__(self, engine, budget: int = 4000, timeout: int = 8):
        self.engine, self.budget, self.timeout, self.queries, self.failures = engine, budget, timeout, 0, 0
        self.q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731

    def all(self, sql: str, params: dict | None = None) -> list | None:
        if self.budget <= 0:
            return None
        self.budget -= 1
        self.queries += 1
        try:
            with db_connector.read_only_connection(self.engine, self.timeout) as conn:
                return conn.execute(text(sql), params or {}).fetchall()
        except Exception:  # noqa: BLE001 - unknown, never a wrong fact
            self.failures += 1
            return None

    def one(self, sql: str, params: dict | None = None):
        rows = self.all(sql, params)
        return rows[0] if rows else None

    def sample_clause(self, table: str, n: int, rows: int | None) -> str:
        """A spread sample: every k-th row by rowid on SQLite tables with rowids (not the first n rows), else the first n."""
        t = self.q(table)
        if self.engine.dialect.name == "sqlite" and rows and rows > n:
            step = max(1, rows // n)
            return "(" + self.limit(f"SELECT * FROM {t} WHERE rowid % {int(step)} = 0", n) + ")"
        return "(" + self.limit(f"SELECT * FROM {t}", n) + ")"

    def limit(self, sql: str, n: int) -> str:
        """Row-limited probe in the engine's own dialect (db_connector.limit_select), never a hard-coded LIMIT."""
        return db_connector.limit_select(self.engine, sql, n)


def timed(fn):
    def run(*a, **k):
        t0 = time.perf_counter()
        out = fn(*a, **k)
        if isinstance(out, dict):
            out.setdefault("_seconds", round(time.perf_counter() - t0, 3))
        return out
    return run
