"""Deletion of derived data. Deleting a saved connection or a tenant removes everything derived from it: vector indexes of every user,
learned corrections (user-, database- and tenant-scope), approval items, conversations, grants, policies and uploaded database files.
Audit records are deliberately retained (they are the evidence of the deletion); they hold identifiers and digests, not row data."""
from __future__ import annotations

import logging
import os
import sqlite3
import time

from config import Config
from core import audit

log = logging.getLogger("datapilot.lifecycle")


def _vec_path():
    from config import Config
    return Config.VECTOR_STORE_PATH


def _purge_vector_indexes(connection_keys: set[str] | None = None, user_ids: set[int] | None = None, store=None) -> int:
    from core.rag import indexer
    try:
        store = store or indexer.get_manager().store
    except Exception:  # noqa: BLE001
        return 0
    rows = _index_rows(store)
    n = 0
    for uid, key in rows:
        if (connection_keys and key in connection_keys) or (user_ids and uid in user_ids):
            n += bool(store.delete_index(uid, key))
    return n


def _index_rows(store) -> list:
    """(user_id, connection_key) of every index, across shards when the sharded layout is used (Phase 5.4)."""
    from core.storage import shards
    rows = []
    for s in shards.shards_of(store):
        con = sqlite3.connect(s.path, timeout=30)
        try:
            rows += con.execute("SELECT user_id, connection_key FROM vs_indexes").fetchall()
        finally:
            con.close()
    return rows


def _purge_history(**scope) -> int:
    """Historical questions / SQL / answers (core/rag/history_knowledge.py) of the given connections, tenants or users."""
    try:
        from core.rag import history_knowledge
        store = history_knowledge.HistoryStore(Config.HISTORY_DB_PATH) if os.path.exists(Config.HISTORY_DB_PATH) else None
        return store.purge(**scope) if store else 0
    except Exception as exc:  # noqa: BLE001
        log.warning("history purge failed: %s", type(exc).__name__)
        return 0


def _purge_documents(**scope) -> int:
    """Uploaded company documents (core/rag/company_docs.py) of the given tenants or connections."""
    try:
        from core.rag import company_docs
        store = company_docs.DocStore(Config.COMPANY_DOCS_DB_PATH) if os.path.exists(Config.COMPANY_DOCS_DB_PATH) else None
        return store.purge(**scope) if store else 0
    except Exception as exc:  # noqa: BLE001
        log.warning("document purge failed: %s", type(exc).__name__)
        return 0


def _purge_feedback(predicate_sql: str, args: tuple) -> int:
    from core import feedback
    from core.storage import shards
    n = 0
    for fs in shards.shards_of(feedback.get_store()):
        con = fs._connect()
        try:
            ids = [r[0] for r in con.execute(f"SELECT id FROM fb_memory WHERE {predicate_sql}", args)]
            if ids:
                con.execute(f"DELETE FROM fb_history WHERE memory_id IN ({','.join('?' * len(ids))})", ids)
            n += con.execute(f"DELETE FROM fb_memory WHERE {predicate_sql}", args).rowcount
            n += con.execute(f"DELETE FROM fb_feedback WHERE {predicate_sql}", args).rowcount
        finally:
            con.close()
    return n


def _drop_tenant_shards(tenant_id: int) -> int:
    """Sharded layout: the tenant's knowledge files are removed as a whole (after the row-level purges above)."""
    from core import business_rules, feedback, query_cache
    from core.rag import indexer
    from core.storage import shards
    if not shards.sharded():
        return 0
    stores = [indexer.get_manager().store, feedback.get_store(), business_rules.get_store()]
    qc = query_cache.get_cache()
    if qc is not None:
        stores.append(qc)
    return shards.drop_tenant_shards(stores, f"t{int(tenant_id)}")


def _purge_approvals(where: str, args: tuple) -> int:
    from core import approvals
    con = approvals.get_service()._connect()
    try:
        return con.execute(f"DELETE FROM fb_approval WHERE {where}", args).rowcount
    finally:
        con.close()


def _remove_upload(path: str | None) -> bool:
    upload_dir = os.environ.get("DATAPILOT_UPLOAD_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "uploaded_sqlite")
    if not path:
        return False
    real, base = os.path.realpath(path), os.path.realpath(upload_dir)
    if real.startswith(base + os.sep) and os.path.isfile(real):
        os.remove(real)
        return True
    return False


def _shared_file(conn) -> bool:
    from models import SavedConnection, get_session
    db = get_session()
    try:
        return db.query(SavedConnection).filter(SavedConnection.sqlite_path == conn.sqlite_path, SavedConnection.id != conn.id).count() > 0
    finally:
        db.close()


def delete_connection_data(conn, *, actor_id=None) -> dict:
    """`conn` is a SavedConnection row (already authorised by the caller). Caller deletes the row itself."""
    key = f"saved:{conn.id}"
    t = conn.tenant_id
    out = {"vector_indexes": _purge_vector_indexes({key}),
           "learning_items": _purge_feedback("connection_key = ? OR connection_key = ?", (key, f"db:{t}:{conn.id}")),
           "approval_items": _purge_approvals("connection_id = ? OR connection_key = ?", (conn.id, key)),
           "history_items": _purge_history(connection_keys=[key, f"db:{t}:{conn.id}"]),
           "documents": _purge_documents(connection_keys=[key]),
           "uploaded_file_removed": _remove_upload(conn.sqlite_path if conn.db_type == "sqlite" and not _shared_file(conn) else None)}
    from models import Conversation, Message, get_session
    db = get_session()
    try:
        convs = db.query(Conversation).filter_by(connection_id=conn.id).all()
        for c in convs:
            db.query(Message).filter_by(conversation_id=c.id).delete()
            db.delete(c)
        db.commit()
        out["conversations"] = len(convs)
    finally:
        db.close()
    audit.record("connection_data_deleted", user_id=actor_id, tenant_id=t, action="connection:delete", resource=f"connection:{conn.id}",
                 decision="allow", outcome="success", risk="high", **out)
    return out


def delete_tenant(tenant_id: int, *, actor_id=None) -> dict:
    """Removes a suspended tenant and all its data. Refuses an active tenant (suspend first, export the audit trail, then delete)."""
    from models import (AppUser, ConnectionGrant, Conversation, DataPolicy, Message, Role, SavedConnection, Tenant, UserRole, get_session)
    db = get_session()
    try:
        t = db.get(Tenant, tenant_id)
        if t is None:
            raise LookupError("tenant not found")
        if t.status != "suspended":
            raise PermissionError("suspend the tenant before deleting it")
        users = [u.id for u in db.query(AppUser).filter_by(tenant_id=tenant_id).all()]
        conns = db.query(SavedConnection).filter_by(tenant_id=tenant_id).all()
        out = {"users": len(users), "connections": len(conns), "vector_indexes": 0, "uploaded_files_removed": 0}
        for c in conns:
            out["uploaded_files_removed"] += _remove_upload(c.sqlite_path if c.db_type == "sqlite" else None)
        out["vector_indexes"] = _purge_vector_indexes({f"saved:{c.id}" for c in conns}, set(users))
        owners = tuple(users) + (-tenant_id,)
        out["learning_items"] = _purge_feedback(f"user_id IN ({','.join('?' * len(owners))})", owners)
        out["approval_items"] = _purge_approvals("tenant_id = ?", (tenant_id,))
        out["history_items"] = _purge_history(connection_keys=[f"saved:{c.id}" for c in conns], tenants=[tenant_id] + [f"user:{u}" for u in users],
                                              user_ids=users)
        out["documents"] = _purge_documents(tenants=[tenant_id])
        out["shard_files_removed"] = _drop_tenant_shards(tenant_id)
        conv_ids = [c.id for c in db.query(Conversation).filter(Conversation.user_id.in_(users)).all()] if users else []
        if conv_ids:
            db.query(Message).filter(Message.conversation_id.in_(conv_ids)).delete(synchronize_session=False)
            db.query(Conversation).filter(Conversation.id.in_(conv_ids)).delete(synchronize_session=False)
        out["conversations"] = len(conv_ids)
        db.query(ConnectionGrant).filter_by(tenant_id=tenant_id).delete()
        for c in conns:
            db.delete(c)
        db.query(DataPolicy).filter_by(tenant_id=tenant_id).delete()
        role_ids = [r.id for r in db.query(Role).filter_by(tenant_id=tenant_id).all()]
        if users:
            db.query(UserRole).filter(UserRole.user_id.in_(users)).delete(synchronize_session=False)
        if role_ids:
            db.query(UserRole).filter(UserRole.role_id.in_(role_ids)).delete(synchronize_session=False)
            db.query(Role).filter(Role.id.in_(role_ids)).delete(synchronize_session=False)
        if users:
            db.query(AppUser).filter(AppUser.id.in_(users)).delete(synchronize_session=False)
        t.status, t.settings_json, t.name = "deleted", "{}", f"deleted-{tenant_id}"
        db.commit()
    finally:
        db.close()
    audit.record("tenant_deleted", user_id=actor_id, tenant_id=None, action="platform:manage", resource=f"tenant:{tenant_id}", decision="allow",
                 outcome="success", risk="high", **out)
    return out


def purge_temp_uploads(max_age_hours: float = 24) -> int:
    """Deletes uploaded database files older than the limit that no saved connection references."""
    from models import SavedConnection, get_session
    upload_dir = os.environ.get("DATAPILOT_UPLOAD_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "uploaded_sqlite")
    if not os.path.isdir(upload_dir):
        return 0
    db = get_session()
    try:
        kept = {os.path.realpath(c.sqlite_path) for c in db.query(SavedConnection).filter(SavedConnection.sqlite_path.isnot(None)).all() if c.sqlite_path}
    finally:
        db.close()
    n, cutoff = 0, time.time() - max_age_hours * 3600
    for f in os.listdir(upload_dir):
        p = os.path.realpath(os.path.join(upload_dir, f))
        if os.path.isfile(p) and p not in kept and os.path.getmtime(p) < cutoff and not f.startswith("."):
            os.remove(p)
            n += 1
    return n


def sweep_orphan_indexes(store=None) -> int:
    """Removes vector indexes whose saved connection or owning user no longer exists."""
    from models import AppUser, SavedConnection, get_session
    from core.rag import indexer
    store = store or indexer.get_manager().store
    db = get_session()
    try:
        conns = {f"saved:{c.id}" for c in db.query(SavedConnection).all()}
        users = {u.id for u in db.query(AppUser).all()}
    finally:
        db.close()
    rows = _index_rows(store)
    n = 0
    for uid, key in rows:
        if uid not in users or (key.startswith("saved:") and key not in conns):
            n += bool(store.delete_index(uid, key))
    return n
