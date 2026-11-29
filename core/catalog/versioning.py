"""Catalog versions per connection (Phase 5.2; ADR-013 basics; technique N-06 — new, no archive implements per-object
versioning: WrenAI's `manifest_hash` hashes the whole manifest).

- `object_identities(engine)`: stable engine identity per object where the engine exposes one (PostgreSQL `pg_class.oid`);
  SQLite has no per-object identity, only the database-level `PRAGMA schema_version`, recorded as `engine_marker`.
  SQL Server `object_id` (5.6) and MongoDB collection UUIDs (5.7) plug in here. Any failure -> {} (ADR-013 failure mode:
  fall back to fingerprint similarity).
- `CatalogStore.commit`: write-ahead — the new version is written with status `building`, then switched to `active` in one
  transaction that also supersedes the previous active version. An unchanged catalog does not create a version.
- Versions referenced by running questions are pinned (`pin`/`release`) and never pruned.
- `diff(old, new)`: added / dropped / changed / renamed. A rename is recognised by identity (same identity, new name) or,
  without identity, by an identical object fingerprint (the fingerprint excludes the name) paired one-to-one.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections import Counter

from core.catalog import model

_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_versions (
    connection_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,            -- building | active | superseded
    fingerprint TEXT NOT NULL,
    engine_marker TEXT,
    created_at REAL NOT NULL,
    catalog_json TEXT NOT NULL,
    PRIMARY KEY (connection_key, version)
);
"""


def object_identities(engine, timeout_seconds: float = 8.0) -> tuple[dict, str | None]:
    """(name -> identity, engine_marker). Read-only, time-limited; never raises."""
    from core import db_connector
    dialect = engine.dialect.name
    try:
        with db_connector.read_only_connection(engine, timeout_seconds) as conn:
            if dialect == "postgresql":
                rows = conn.exec_driver_sql(
                    "SELECT c.relname, c.oid::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema() AND c.relkind IN ('r','v','m','p','f')").fetchall()
                return {r[0]: f"pg:{r[1]}" for r in rows}, None
            if dialect == "sqlite":
                marker = conn.exec_driver_sql("PRAGMA schema_version").scalar()
                return {}, f"sqlite_schema_version:{marker}"
    except Exception:  # noqa: BLE001 - identity unavailable (permissions, engine) -> similarity fallback
        pass
    return {}, None


def diff(old: model.Catalog | None, new: model.Catalog) -> dict:
    old_objs = old.objects if old else {}
    added = [n for n in new.objects if n not in old_objs]
    dropped = [n for n in old_objs if n not in new.objects]
    changed = [n for n in new.objects if n in old_objs and old_objs[n].fingerprint != new.objects[n].fingerprint]
    renamed = []
    by_identity = {o.identity: n for n, o in old_objs.items() if o.identity}
    for n in list(added):
        ident = new.objects[n].identity
        src = by_identity.get(ident) if ident else None
        if src in dropped:
            renamed.append({"from": src, "to": n, "basis": "identity",
                            "changed": old_objs[src].fingerprint != new.objects[n].fingerprint})
            added.remove(n)
            dropped.remove(src)
    fp_old = Counter(old_objs[n].fingerprint for n in dropped)
    fp_new = Counter(new.objects[n].fingerprint for n in added)
    for n in list(added):
        fp = new.objects[n].fingerprint
        if fp_old[fp] == 1 and fp_new[fp] == 1:
            src = next(d for d in dropped if old_objs[d].fingerprint == fp)
            renamed.append({"from": src, "to": n, "basis": "fingerprint", "changed": False})
            added.remove(n)
            dropped.remove(src)
    return {"added": added, "dropped": dropped, "changed": changed, "renamed": renamed}


class CatalogStore:
    def __init__(self, path: str | None = None):
        if path is None:
            from config import Config
            path = Config.CATALOG_DB_PATH
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._pins: Counter = Counter()
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(_SCHEMA)

    def _conn(self):
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def active(self, key: str) -> model.Catalog | None:
        with self._conn() as c:
            row = c.execute("SELECT version, catalog_json FROM catalog_versions WHERE connection_key=? AND status='active'",
                            (key,)).fetchone()
        return model.from_json(row[1], row[0]) if row else None

    def get(self, key: str, version: int) -> model.Catalog | None:
        with self._conn() as c:
            row = c.execute("SELECT catalog_json FROM catalog_versions WHERE connection_key=? AND version=? "
                            "AND status != 'building'", (key, version)).fetchone()
        return model.from_json(row[0], version) if row else None

    def versions(self, key: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT version, status, fingerprint, engine_marker, created_at FROM catalog_versions "
                             "WHERE connection_key=? ORDER BY version", (key,)).fetchall()
        return [dict(zip(("version", "status", "fingerprint", "engine_marker", "created_at"), r)) for r in rows]

    def commit(self, key: str, catalog: model.Catalog, engine_marker: str | None = None) -> tuple[int, dict]:
        """Store `catalog` as the next version unless it equals the active one. Returns (active version, diff)."""
        current = self.active(key)
        change = diff(current, catalog)
        identities_same = current is not None and all(
            current.objects[n].identity == o.identity for n, o in catalog.objects.items() if n in current.objects)
        if current is not None and current.fingerprint == catalog.fingerprint and identities_same \
                and not any(change.values()):
            catalog.version = current.version
            return current.version, change
        blob = model.to_json(catalog)
        with self._lock, self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            nxt = (c.execute("SELECT COALESCE(MAX(version), 0) FROM catalog_versions WHERE connection_key=?",
                             (key,)).fetchone()[0]) + 1
            c.execute("INSERT INTO catalog_versions VALUES (?,?,?,?,?,?,?)",
                      (key, nxt, "building", catalog.fingerprint, engine_marker, time.time(), blob))
            c.execute("COMMIT")
            # atomic switch
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE catalog_versions SET status='superseded' WHERE connection_key=? AND status='active'", (key,))
            c.execute("UPDATE catalog_versions SET status='active' WHERE connection_key=? AND version=?", (key, nxt))
            c.execute("COMMIT")
        catalog.version = nxt
        return nxt, change

    def pin(self, key: str, version: int) -> None:
        with self._lock:
            self._pins[(key, version)] += 1

    def release(self, key: str, version: int) -> None:
        with self._lock:
            self._pins[(key, version)] -= 1
            if self._pins[(key, version)] <= 0:
                del self._pins[(key, version)]

    def prune(self, key: str, keep: int = 2, abandoned_after: float = 600.0) -> list[int]:
        """Delete superseded versions beyond the newest `keep` (active included), never a pinned one; also removes
        `building` rows older than `abandoned_after` seconds (a build that crashed before its switch). Returns the
        deleted version numbers."""
        rows = self.versions(key)
        done = [r["version"] for r in rows if r["status"] != "building"]
        keepset = set(done[-keep:]) if keep > 0 else set()
        now = time.time()
        with self._lock:
            pinned = {v for (k, v), n in self._pins.items() if k == key and n > 0}
        victims = [r["version"] for r in rows
                   if (r["status"] == "building" and now - r["created_at"] > abandoned_after)
                   or (r["status"] == "superseded" and r["version"] not in keepset and r["version"] not in pinned)]
        if victims:
            with self._conn() as c:
                c.executemany("DELETE FROM catalog_versions WHERE connection_key=? AND version=?",
                              [(key, v) for v in victims])
        return victims


def snapshot(engine, schema=None) -> tuple[model.Catalog, str | None]:
    """Catalog for a live engine: introspect (or reuse `schema`) + stable identities."""
    from core import db_connector
    schema = schema or db_connector.introspect_schema(engine)
    identities, marker = object_identities(engine)
    return model.from_schema_info(schema, identities), marker
