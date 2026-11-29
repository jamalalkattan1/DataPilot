"""Versioned query cache: reuses VALIDATED SQL for a repeated question, never a stored result.

A hit skips SQL generation (the expensive local-model step) but not validation, the safety and correctness checks, policy
enforcement or execution: the cached SQL is re-run against the current data, so a cached answer can never be stale data.

An entry is keyed by (tenant, user, connection, normalised question) and records the versions it was produced under:
  generator_version  model, SQL settings, prompts and the generation/validation code (GENERATOR_VERSION below)
  rules_version      the business rules that applied to its tables (core/business_rules.py)
  dependencies       for every table the SQL uses: its schema fingerprint and its knowledge fingerprint (all index documents about
                     that table: meaning, columns, relationships, confirmations)
On lookup every recorded version must equal the current one; otherwise the entry is treated as absent (and replaced when the new
SQL succeeds). Invalidation is therefore selective: changing one table invalidates only the entries that depend on it.
Follow-up questions (with conversation history) are never cached."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time

from config import Config

log = logging.getLogger("datapilot.qcache")


def _source_hash(*modules) -> str:
    h = hashlib.sha256()
    for m in modules:
        p = getattr(m, "__file__", None)
        if p and os.path.exists(p):
            with open(p, "rb") as fh:
                h.update(fh.read().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:12]


def generator_version() -> str:
    from core import llm_engine, sql_semantics_check, sql_validator, text_to_sql
    from core.rag import retriever
    settings = json.dumps([Config.LLM_PROVIDER, Config.LLM_MODEL, Config.LLM_NUM_CTX, Config.SQL_CANDIDATES, Config.SQL_SEMANTIC_CHECKS,
                           Config.SQL_MAX_REPAIR_ATTEMPTS, Config.MAX_RESULT_ROWS, Config.RAG_MAX_TABLES, Config.RAG_CONTEXT_MAX_CHARS])
    return hashlib.sha256((settings + _source_hash(llm_engine, sql_semantics_check, sql_validator, text_to_sql, retriever)).encode()).hexdigest()[:16]


def normalise(question: str) -> str:
    q = re.sub(r"\s+", " ", (question or "").strip().lower())
    return re.sub(r"[?.!\s]+$", "", q)


class QueryCache:
    def __init__(self, path: str):
        self.path = path
        conn = self._conn()
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS qcache (
                tenant TEXT, user_id INTEGER, connection_key TEXT, question TEXT, sql TEXT NOT NULL,
                generator_version TEXT, rules_version TEXT, dependencies TEXT, created_at TEXT, last_validated_at TEXT, hits INTEGER DEFAULT 0,
                PRIMARY KEY (tenant, user_id, connection_key, question))""")
        finally:
            conn.close()
        self.stats = {"hits": 0, "misses": 0, "stale": 0, "stored": 0}

    def _conn(self):
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def lookup(self, tenant, user_id: int, key: str, question: str, current_deps, rules_version_of) -> str | None:
        """Cached SQL if every recorded version still matches, else None. `current_deps(tables)` -> {table: [schema_fp, knowledge_fp]};
        `rules_version_of(tables)` -> rules version string."""
        conn = self._conn()
        try:
            row = conn.execute("SELECT sql, generator_version, rules_version, dependencies FROM qcache WHERE tenant=? AND user_id=? "
                               "AND connection_key=? AND question=?", (str(tenant), user_id, key, normalise(question))).fetchone()
        finally:
            conn.close()
        if row is None:
            self.stats["misses"] += 1
            return None
        sql, gen, rules, deps = row[0], row[1], row[2], json.loads(row[3] or "{}")
        tables = sorted(deps)
        if gen != generator_version() or rules != rules_version_of(tables) or current_deps(tables) != deps:
            self.stats["stale"] += 1
            return None
        self.stats["hits"] += 1
        conn = self._conn()
        try:
            conn.execute("UPDATE qcache SET hits = hits + 1, last_validated_at = ? WHERE tenant=? AND user_id=? AND connection_key=? "
                         "AND question=?", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), str(tenant), user_id, key, normalise(question)))
        finally:
            conn.close()
        return sql

    def store(self, tenant, user_id: int, key: str, question: str, sql: str, deps: dict, rules_version: str) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        conn = self._conn()
        try:
            conn.execute("INSERT OR REPLACE INTO qcache (tenant, user_id, connection_key, question, sql, generator_version, rules_version, "
                         "dependencies, created_at, last_validated_at, hits) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                         (str(tenant), user_id, key, normalise(question), sql, generator_version(), rules_version, json.dumps(deps, sort_keys=True), now, now))
        finally:
            conn.close()
        self.stats["stored"] += 1

    def purge_connection(self, tenant, key: str) -> int:
        conn = self._conn()
        try:
            return conn.execute("DELETE FROM qcache WHERE tenant=? AND connection_key=?", (str(tenant), key)).rowcount
        finally:
            conn.close()


_cache: QueryCache | None = None


def get_cache() -> QueryCache | None:
    global _cache
    if not Config.QUERY_CACHE_ENABLED:
        return None
    from core.storage import shards
    path = Config.QUERY_CACHE_PATH if not shards.sharded() else ("sharded", Config.SHARD_ROOT)
    if _cache is None or getattr(_cache, "_layout_key", _cache.path) != path:
        try:
            _cache = shards.query_cache_store() if shards.sharded() else QueryCache(path)
            if shards.sharded():
                _cache._layout_key = path
        except sqlite3.Error as exc:
            log.warning("Query cache unavailable (%s); questions are answered without it", type(exc).__name__)
            return None
    return _cache
