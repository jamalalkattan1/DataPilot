"""Per-tenant knowledge shards (Phase 5.4, ADR-002; technique N-07).

With STORAGE_LAYOUT=sharded, each knowledge store keeps one SQLite file per tenant under SHARD_ROOT:

    <SHARD_ROOT>/<shard>/vector_index.db       indexes, documents, FTS5, table states, imported definitions
    <SHARD_ROOT>/<shard>/query_cache.db        validated SQL cache
    <SHARD_ROOT>/<shard>/feedback_memory.db    feedback and learned corrections
    <SHARD_ROOT>/<shard>/business_rules.db     business rules registry

`<shard>` is `t<tenant_id>` for an organisation, `u<user_id>` for a user outside any organisation. Physical separation makes a
cross-tenant read structurally impossible through these stores (a call is routed by its own user/tenant argument before any SQL
runs) and deleting a tenant's knowledge is deleting its directory. The control plane (users, tenants, RBAC, saved connections,
approvals, audit, job records) stays central.

`ShardedStore` exposes the same methods as the store class it wraps: the first argument of every call (user_id or tenant) picks
the shard; methods without such an argument (`mark_interrupted`) run on every shard. The default layout ("single") keeps the
existing single files; nothing changes until the layout is switched, and `migrate_single_files` copies existing data in.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import threading
import time

log = logging.getLogger("datapilot.storage")

_SAFE = re.compile(r"[^A-Za-z0-9_-]")
_TENANT_CACHE: dict[int, tuple[float, int | None]] = {}
_TENANT_TTL = 30.0
_LOCK = threading.Lock()


def shard_for_tenant(tenant) -> str:
    """Tenant value as used by the query cache / rules (int id, 'user:<id>', or a scheduler tenant label) -> shard id."""
    if tenant is None:
        raise ValueError("a shard needs a tenant")
    if isinstance(tenant, bool):
        raise ValueError("invalid tenant")
    if isinstance(tenant, int):
        return f"t{tenant}"
    s = str(tenant)
    # ASCII digits only: str.isdigit() also accepts other scripts' digits (Arabic-Indic, fullwidth), which int() maps to a real id
    if s.isascii() and s.isdigit():
        return f"t{int(s)}"
    if s.isascii() and s.startswith("user:") and s[5:].lstrip("-").isdigit():
        return f"u{int(s[5:])}"
    safe = _SAFE.sub("_", s)[:64]
    if safe != s:  # sanitising or truncating lost information: distinct labels must not share a shard
        safe = safe[:52] + "_" + hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()[:11]
    return "x" + safe


def tenant_of_user(user_id) -> int | None:
    """The organisation of a user (cached briefly). Unknown users (e.g. tests, scripts) have none."""
    uid = int(user_id)
    now = time.monotonic()
    with _LOCK:
        hit = _TENANT_CACHE.get(uid)
    if hit and now - hit[0] < _TENANT_TTL:
        return hit[1]
    tid = None
    try:
        from models import AppUser, get_session
        db = get_session()
        try:
            u = db.get(AppUser, uid)
            tid = u.tenant_id if u is not None else None
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001 - control plane unavailable: user-private shard (never another tenant's)
        log.warning("Tenant lookup failed (%s); using the user's own shard", type(exc).__name__)
    with _LOCK:
        _TENANT_CACHE[uid] = (now, tid)
    return tid


def shard_for_user(user_id) -> str:
    """Owner id -> shard. Learned-knowledge owners follow core/approvals.py: a negative id is a tenant-scope owner (-tenant_id),
    0 is the platform scope (shared by every tenant by design) and lives in the `platform` shard."""
    uid = int(user_id)
    if uid == 0:
        return "platform"
    if uid < 0:
        return f"t{-uid}"
    tid = tenant_of_user(uid)
    return f"t{tid}" if tid is not None else f"u{uid}"


def clear_tenant_cache() -> None:
    with _LOCK:
        _TENANT_CACHE.clear()


class ShardedStore:
    """Routes each call of a store API to the shard of its first argument (`key_kind`: 'user' or 'tenant')."""

    def __init__(self, factory, root: str, filename: str, key_kind: str, broadcast: tuple = (), stateless: tuple = ()):
        assert key_kind in ("user", "tenant")
        self.factory, self.root, self.filename, self.key_kind = factory, os.path.abspath(root), filename, key_kind
        self.broadcast, self.stateless = set(broadcast), set(stateless)
        # `path` keeps callers that derive sibling files working (the indexer's job records): a control file next to the shards
        self.path = os.path.join(self.root, f"_control_{filename}")
        os.makedirs(self.root, exist_ok=True)
        self._stores: dict[str, object] = {}
        self._lock = threading.Lock()

    def shard_id(self, key) -> str:
        return shard_for_user(key) if self.key_kind == "user" else shard_for_tenant(key)

    def shard_path(self, shard: str) -> str:
        return os.path.join(self.root, shard, self.filename)

    def store_for(self, key):
        return self._open(self.shard_id(key))

    def _open(self, shard: str):
        with self._lock:
            s = self._stores.get(shard)
            if s is None:
                os.makedirs(os.path.join(self.root, shard), exist_ok=True)
                s = self._stores[shard] = self.factory(self.shard_path(shard))
            return s

    def shard_ids(self) -> list[str]:
        """Shards that exist on disk for this store."""
        try:
            return sorted(d for d in os.listdir(self.root)
                          if not d.startswith("_") and os.path.isfile(os.path.join(self.root, d, self.filename)))
        except OSError:
            return []

    def shards(self) -> list:
        return [self._open(s) for s in self.shard_ids()]

    def drop_shard(self, shard: str) -> bool:
        """Delete one shard's file of this store (tenant deletion). Returns True when something was removed."""
        with self._lock:
            self._stores.pop(shard, None)
        removed = False
        for suffix in ("", "-wal", "-shm"):
            p = self.shard_path(shard) + suffix
            if os.path.exists(p):
                os.remove(p)
                removed = True
        d = os.path.join(self.root, shard)
        if os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
        return removed

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        if name in self.stateless:  # methods that use no stored data (e.g. formatting); called without an instance
            return lambda *args, **kwargs: getattr(self.factory, name)(None, *args, **kwargs)
        if name in self.broadcast:
            def run_all(*args, **kwargs):
                out = [getattr(s, name)(*args, **kwargs) for s in self.shards()]
                return sum(o for o in out if isinstance(o, int)) if all(isinstance(o, (int, type(None))) for o in out) else out
            return run_all

        def routed(key, *args, **kwargs):
            return getattr(self.store_for(key), name)(key, *args, **kwargs)
        return routed


def drop_tenant_shards(stores: list, shard: str) -> int:
    return sum(bool(s.drop_shard(shard)) for s in stores if isinstance(s, ShardedStore))


def shards_of(store) -> list:
    """The physical stores behind `store`: its shards, or the store itself for the single-file layout."""
    return store.shards() if isinstance(store, ShardedStore) else [store]


# ---------------------------------------------------------------------------------------------------- factories
def sharded() -> bool:
    from config import Config
    return (getattr(Config, "STORAGE_LAYOUT", "single") or "single") == "sharded"


def vector_store():
    from config import Config
    from core.rag.vector_store import VectorStore
    if sharded():
        return ShardedStore(VectorStore, Config.SHARD_ROOT, "vector_index.db", "user", broadcast=("mark_interrupted",))
    return VectorStore(Config.VECTOR_STORE_PATH)


def query_cache_store():
    from config import Config
    from core.query_cache import QueryCache
    return ShardedStore(QueryCache, Config.SHARD_ROOT, "query_cache.db", "tenant")


def feedback_store():
    from config import Config
    from core.feedback import FeedbackStore
    return ShardedStore(FeedbackStore, Config.SHARD_ROOT, "feedback_memory.db", "user", stateless=("render_prompt_section",))


def rules_store():
    from config import Config
    from core.business_rules import RuleStore
    return ShardedStore(RuleStore, Config.SHARD_ROOT, "business_rules.db", "tenant")


# ---------------------------------------------------------------------------------------------------- migration
# Every table of a single-file store with the column that decides the shard (user_id -> tenant of user; tenant -> shard_for_tenant).
_LAYOUT = {
    "vector_index.db": [("vs_indexes", "user"), ("vs_docs", "user"), ("vs_table_state", "user"), ("vs_definitions", "user")],
    "query_cache.db": [("qcache", "tenant")],
    "feedback_memory.db": [("fb_feedback", "user"), ("fb_memory", "user"), ("fb_history", "memory")],
    "business_rules.db": [("business_rules", "tenant")],
}


def migrate_single_files(sources: dict, root: str, factories: dict) -> dict:
    """Copy rows of the single-file stores into per-tenant shards (ids preserved; the source files are not modified).
    `sources`: filename -> existing single-file path; `factories`: filename -> store class (creates the shard schema).
    Idempotent: rows already present in a shard (same primary key) are skipped. Returns rows copied per table."""
    report = {}
    for filename, src in sources.items():
        if not src or not os.path.isfile(src):
            continue
        con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            mem_owner = {}
            if filename == "feedback_memory.db":
                mem_owner = dict(con.execute("SELECT id, user_id FROM fb_memory").fetchall())
            for table, kind in _LAYOUT[filename]:
                try:
                    rows = con.execute(f"SELECT * FROM {table}").fetchall()
                except sqlite3.OperationalError:
                    continue
                by_shard: dict[str, list] = {}
                for r in rows:
                    if kind == "user":
                        shard = shard_for_user(r["user_id"])
                    elif kind == "memory":
                        owner = mem_owner.get(r["memory_id"])
                        if owner is None:
                            continue
                        shard = shard_for_user(owner)
                    else:
                        shard = shard_for_tenant(r["tenant"]) if r["tenant"] is not None else "x_none"
                    by_shard.setdefault(shard, []).append(r)
                n = 0
                for shard, rs in by_shard.items():
                    os.makedirs(os.path.join(root, shard), exist_ok=True)
                    path = os.path.join(root, shard, filename)
                    factories[filename](path)  # creates the schema
                    cols = rs[0].keys()
                    out = sqlite3.connect(path, timeout=30)
                    try:
                        out.execute("PRAGMA foreign_keys = OFF")
                        out.executemany(f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                        [tuple(r) for r in rs])
                        n += out.total_changes
                        out.commit()
                    finally:
                        out.close()
                report[f"{filename}:{table}"] = n
            if filename == "vector_index.db":
                _rebuild_fts(root)
        finally:
            con.close()
    return report


def _rebuild_fts(root: str) -> None:
    for shard in os.listdir(root):
        p = os.path.join(root, shard, "vector_index.db")
        if not os.path.isfile(p):
            continue
        con = sqlite3.connect(p, timeout=30)
        try:
            try:
                con.execute("DELETE FROM vs_fts")
                con.execute("INSERT INTO vs_fts (rowid, text, doc_id, index_id) SELECT id, text, id, index_id FROM vs_docs")
                con.commit()
            except sqlite3.OperationalError:
                pass  # FTS5 unavailable in this build: keyword search falls back as in the single-file layout
        finally:
            con.close()


def remove_tree(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
