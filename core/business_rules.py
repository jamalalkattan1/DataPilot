"""Versioned business-rules registry.

A business rule is an organisation's explicit definition ("an active customer has status 'A' and an account opened in the last
year", "revenue excludes refunds") for one connection, optionally tied to the tables it concerns. Business meaning can change
without any schema change, so rules are versioned:
  - changing a rule creates a new version and retires the previous one (history is kept: `previous_id`);
  - `version_of(tables)` fingerprints the active rules that apply to those tables; the query cache records it, so a cached query
    is never reused after a rule it depends on changed;
  - `prompt_section(tables)` gives the active rules for the retrieved tables to SQL generation as approved definitions.
Rules are organisation data: every read and write is scoped by tenant and connection. Creating or changing a rule needs the
`learning:manage` permission (checked by the API).

Business terminology: an entry is either a rule (kind 'rule') or a term mapping (kind 'term', e.g. "settled" -> the value-date
column, "region" -> the parent branch). Every entry records its source (user, data_owner, documentation, data_evidence, engine),
evidence, confidence (0-1), validation status (validated, proposed, rejected), owner, dependencies and an optional effective date.
Only VALIDATED entries are given to SQL generation as definitions. A user or data owner who defines an entry validates it; an entry
the engine proposes from data stays 'proposed' and is shown only as an unconfirmed hypothesis: undocumented meaning is never
treated as fact."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time

from config import Config


class RuleStore:
    def __init__(self, path: str):
        self.path = path
        conn = self._conn()
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS business_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, tenant TEXT NOT NULL, connection_key TEXT NOT NULL, name TEXT NOT NULL,
                definition TEXT NOT NULL, tables TEXT DEFAULT '[]', version INTEGER NOT NULL, status TEXT NOT NULL,
                created_by INTEGER, created_at TEXT, previous_id INTEGER)""")
            cols = {r[1] for r in conn.execute("PRAGMA table_info(business_rules)")}
            for col, ddl in (("kind", "TEXT DEFAULT 'rule'"), ("source", "TEXT DEFAULT 'user'"), ("evidence", "TEXT DEFAULT ''"),
                             ("confidence", "REAL DEFAULT 1.0"), ("validation", "TEXT DEFAULT 'validated'"), ("owner", "TEXT DEFAULT ''"),
                             ("dependencies", "TEXT DEFAULT '[]'"), ("effective_from", "TEXT DEFAULT ''"),
                             ("declaration", "TEXT DEFAULT ''")):
                if col not in cols:  # in-place migration of an existing registry
                    try:
                        conn.execute(f"ALTER TABLE business_rules ADD COLUMN {col} {ddl}")
                    except sqlite3.OperationalError as exc:  # another thread/process migrated it at the same moment
                        if "duplicate column" not in str(exc).lower():
                            raise
        finally:
            conn.close()

    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def active(self, tenant, key: str, tables: list | None = None, validation: str | None = None) -> list[dict]:
        conn = self._conn()
        try:
            rows = [dict(r) for r in conn.execute("SELECT * FROM business_rules WHERE tenant=? AND connection_key=? AND status='active' "
                                                  "ORDER BY name", (str(tenant), key))]
        finally:
            conn.close()
        for r in rows:
            r["tables"] = json.loads(r["tables"] or "[]")
            r["dependencies"] = json.loads(r.get("dependencies") or "[]")
            try:  # typed, machine-checkable form of the rule (core/rule_enforcement.py); {} when the rule is text only
                d = json.loads(r.get("declaration") or "{}")
            except ValueError:
                d = {}
            r["declaration"] = d if isinstance(d, dict) else {}
        if validation is not None:
            rows = [r for r in rows if (r.get("validation") or "validated") == validation]
        if tables is None:
            return rows
        want = {t.lower() for t in tables}
        return [r for r in rows if not r["tables"] or want & {t.lower() for t in r["tables"]}]

    def history(self, tenant, key: str, name: str) -> list[dict]:
        conn = self._conn()
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM business_rules WHERE tenant=? AND connection_key=? AND name=? "
                                                  "ORDER BY version", (str(tenant), key, name))]
        finally:
            conn.close()

    SOURCES = ("user", "data_owner", "documentation", "data_evidence", "engine")
    VALIDATIONS = ("validated", "proposed", "rejected")

    def upsert(self, tenant, key: str, name: str, definition: str, tables: list | None, user_id: int | None, *, kind: str = "rule",
               source: str = "user", evidence: str = "", confidence: float = 1.0, validation: str | None = None, owner: str = "",
               dependencies: list | None = None, effective_from: str = "", declaration: dict | None = None) -> dict:
        name, definition = name.strip(), definition.strip()
        if not name or not definition:
            raise ValueError("A rule needs a name and a definition.")
        if kind not in ("rule", "term") or source not in self.SOURCES:
            raise ValueError("Unknown kind or source.")
        if validation is None:  # a person who defines a rule validates it; anything the engine proposes is only a proposal
            validation = "validated" if source in ("user", "data_owner", "documentation") else "proposed"
        if validation not in self.VALIDATIONS:
            raise ValueError("Unknown validation status.")
        if source in ("data_evidence", "engine") and validation == "validated" and user_id is None:
            raise ValueError("An engine proposal can only be validated by a person.")
        confidence = max(0.0, min(1.0, float(confidence)))
        if declaration is not None and not isinstance(declaration, dict):
            raise ValueError("A rule declaration must be an object.")
        conn = self._conn()
        try:
            prev = conn.execute("SELECT id, version FROM business_rules WHERE tenant=? AND connection_key=? AND name=? AND status='active'",
                                (str(tenant), key, name)).fetchone()
            if prev:
                conn.execute("UPDATE business_rules SET status='superseded' WHERE id=?", (prev["id"],))
            cur = conn.execute("INSERT INTO business_rules (tenant, connection_key, name, definition, tables, version, status, created_by, "
                               "created_at, previous_id, kind, source, evidence, confidence, validation, owner, dependencies, "
                               "effective_from, declaration) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (str(tenant), key, name, definition, json.dumps(sorted(tables or [])), (prev["version"] + 1) if prev else 1,
                                "active", user_id, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), prev["id"] if prev else None,
                                kind, source, evidence or "", confidence, validation, owner or "", json.dumps(sorted(dependencies or [])),
                                effective_from or "", json.dumps(declaration, sort_keys=True) if declaration else ""))
            return {"id": cur.lastrowid, "name": name, "version": (prev["version"] + 1) if prev else 1, "kind": kind,
                    "source": source, "validation": validation}
        finally:
            conn.close()

    def retire(self, tenant, key: str, name: str) -> bool:
        conn = self._conn()
        try:
            return conn.execute("UPDATE business_rules SET status='retired' WHERE tenant=? AND connection_key=? AND name=? AND status='active'",
                                (str(tenant), key, name)).rowcount > 0
        finally:
            conn.close()

    def version_of(self, tenant, key: str, tables: list) -> str:
        rules = self.active(tenant, key, tables)
        return (hashlib.sha256(json.dumps(sorted((r["id"], r["version"], r.get("validation") or "validated") for r in rules)).encode())
                .hexdigest()[:12] if rules else "none")

    def validate(self, tenant, key: str, name: str, user_id: int, accept: bool = True) -> dict | None:
        """A person confirms (or rejects) a proposed entry: a new version with validation 'validated' / 'rejected'."""
        cur = next((r for r in self.active(tenant, key) if r["name"] == name), None)
        if cur is None:
            return None
        return self.upsert(tenant, key, name, cur["definition"], cur["tables"], user_id, kind=cur.get("kind") or "rule",
                           source=cur.get("source") or "user", evidence=cur.get("evidence") or "",
                           confidence=cur.get("confidence") if cur.get("confidence") is not None else 1.0,
                           validation="validated" if accept else "rejected", owner=cur.get("owner") or "",
                           dependencies=cur.get("dependencies") or [], effective_from=cur.get("effective_from") or "",
                           declaration=cur.get("declaration") or None)

    def prompt_section(self, tenant, key: str, tables: list) -> str:
        rules = self.active(tenant, key, tables)
        valid = [r for r in rules if (r.get("validation") or "validated") == "validated"]
        proposed = [r for r in rules if r.get("validation") == "proposed"]
        if not valid and not proposed:
            return ""
        lines = []
        if valid:
            lines.append("Business rules and terms approved by the organisation (apply them; they are definitions, not data):")
            lines += [f"- {r['name']} (v{r['version']}{', term' if r.get('kind') == 'term' else ''}): {r['definition']}" for r in valid[:12]]
        if proposed:
            lines.append("Unconfirmed interpretations (NOT approved; do not rely on them; if one decides the answer, say so):")
            lines += [f"- {r['name']}: {r['definition']} (confidence {round(float(r.get('confidence') or 0), 2)})" for r in proposed[:6]]
        return "\n".join(lines)


_store: RuleStore | None = None
_store_lock = threading.Lock()


def get_store() -> RuleStore:
    """One store per configured path; created under a lock so that concurrent first requests do not race the schema migration."""
    global _store
    from core.storage import shards
    want = Config.BUSINESS_RULES_DB_PATH if not shards.sharded() else ("sharded", Config.SHARD_ROOT)
    s = _store
    if s is not None and getattr(s, "_layout_key", s.path) == want:
        return s
    with _store_lock:
        if _store is None or getattr(_store, "_layout_key", _store.path) != want:
            _store = RuleStore(Config.BUSINESS_RULES_DB_PATH) if not shards.sharded() else shards.rules_store()
            if shards.sharded():
                _store._layout_key = want
        return _store
