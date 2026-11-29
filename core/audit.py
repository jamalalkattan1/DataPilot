"""Tamper-evident audit trail.

Events are written to a dedicated SQLite database as a per-tenant hash chain: each record stores the HMAC-SHA256 of its
canonical content and the previous record's hash. Database triggers reject UPDATE and DELETE, so ordinary application
code cannot edit or remove history, and `verify()` detects any change, deletion or reordering made around the triggers.

Guarantees and limits (see docs/SECURITY_AND_PRIVACY.md): the chain is keyed with AUDIT_HMAC_KEY; whoever holds that key and
write access to the file can recompute a consistent chain, so heads must be exported/anchored outside the application
host. This is tamper-evidence, not WORM storage. Records never contain credentials, result rows or raw SQL unless
AUDIT_STORE_SQL_TEXT is enabled (redacted, truncated)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from config import Config
from core.safety import redact_secrets

_LOCK = threading.RLock()
MAX_SQL = 2000
POLICY_VERSION = "2026.11-1"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, ts TEXT NOT NULL, tenant_key TEXT NOT NULL, tseq INTEGER NOT NULL,
  user_id INTEGER, action TEXT NOT NULL, payload TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_audit_tenant ON audit_events (tenant_key, tseq);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit records are append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events BEGIN SELECT RAISE(ABORT, 'audit records are append-only'); END;
"""
GENESIS = "0" * 64


def _path() -> str:
    return getattr(Config, "AUDIT_DB_PATH", "") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "audit_chain.db")


def _key() -> bytes:
    return (os.getenv("AUDIT_HMAC_KEY") or Config.SECRET_KEY).encode("utf-8")


def _connect() -> sqlite3.Connection:
    path = os.path.abspath(_path())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    con.executescript(_SCHEMA)
    return con


def sql_digest(sql: str) -> str:
    return hashlib.sha256((sql or "").encode("utf-8")).hexdigest()[:16]


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def _mac(prev_hash: str, tenant_key: str, tseq: int, event_id: str, ts: str, payload: str) -> str:
    return hmac.new(_key(), "|".join((prev_hash, tenant_key, str(tseq), event_id, ts, payload)).encode("utf-8"), hashlib.sha256).hexdigest()


def record(event: str, *, user_id=None, tenant_id=None, roles=None, action=None, resource=None, database=None, decision=None, outcome=None,
           reason=None, risk="low", correlation_id=None, session_ref=None, **fields) -> str | None:
    payload = {"event": event, "action": action, "roles": roles, "resource": resource, "database": database, "decision": decision, "outcome": outcome,
               "reason": reason, "risk": risk, "policy_version": POLICY_VERSION, "correlation_id": correlation_id or _correlation(),
               "session_ref": hashlib.sha256(session_ref.encode()).hexdigest()[:12] if session_ref else None}
    for k, v in fields.items():
        if v is None:
            continue
        if k == "sql":
            payload["sql_sha256_16"] = sql_digest(v)
            if Config.AUDIT_STORE_SQL_TEXT:
                payload["sql"] = redact_secrets(v, max_len=MAX_SQL)
        else:
            payload[k] = redact_secrets(v, max_len=300) if isinstance(v, str) else v
    payload = {k: v for k, v in payload.items() if v is not None}
    tenant_key = "platform" if tenant_id is None else f"t{tenant_id}"
    event_id, ts = str(uuid.uuid4()), datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    body = _canonical({**payload, "user_id": user_id, "tenant_id": tenant_id})
    try:
        with _LOCK:
            con = _connect()
            try:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("SELECT hash, tseq FROM audit_events WHERE tenant_key=? ORDER BY tseq DESC LIMIT 1", (tenant_key,)).fetchone()
                prev, tseq = (row[0], row[1] + 1) if row else (GENESIS, 1)
                con.execute("INSERT INTO audit_events (event_id, ts, tenant_key, tseq, user_id, action, payload, prev_hash, hash) VALUES (?,?,?,?,?,?,?,?,?)",
                            (event_id, ts, tenant_key, tseq, user_id, event, body, prev, _mac(prev, tenant_key, tseq, event_id, ts, body)))
                con.execute("COMMIT")
            finally:
                con.close()
        return event_id
    except (sqlite3.Error, OSError) as exc:
        # The request continues, but a lost audit event must be visible to operators.
        logging.getLogger("datapilot.audit").error("Audit event '%s' could not be written: %s", event, type(exc).__name__)
        return None


def _correlation() -> str | None:
    try:
        from flask import g, has_request_context
        if has_request_context():
            if "correlation_id" not in g.__dict__:
                g.correlation_id = uuid.uuid4().hex[:16]
            return g.correlation_id
    except Exception:  # noqa: BLE001
        pass
    return None


def log(event: str, user_id=None, **fields) -> None:
    """Compatibility wrapper used by older call sites; tenant is resolved from the user when possible."""
    tenant_id = fields.pop("tenant_id", None)
    if tenant_id is None and user_id:
        try:
            from models import AppUser, get_session
            db = get_session()
            try:
                u = db.get(AppUser, user_id)
                tenant_id = u.tenant_id if u else None
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            tenant_id = None
    record(event, user_id=user_id, tenant_id=tenant_id, decision=fields.pop("decision", None), outcome=fields.pop("outcome", None), **fields)


def _rows(where: str, args: tuple, limit: int) -> list[dict]:
    try:
        with _LOCK:
            con = _connect()
            try:
                cur = con.execute(f"SELECT seq, event_id, ts, tenant_key, tseq, user_id, action, payload, hash FROM audit_events {where} ORDER BY seq DESC LIMIT ?", (*args, limit))
                rows = cur.fetchall()
            finally:
                con.close()
    except (sqlite3.Error, OSError):
        return []
    out = []
    for seq, eid, ts, tk, tseq, uid, action, payload, h in reversed(rows):
        rec = json.loads(payload)
        rec.update({"seq": seq, "event_id": eid, "ts": ts, "event": action, "user_id": uid, "hash": h[:16]})
        out.append(rec)
    return out


def read_for_user(user_id: int, limit: int = 200) -> list[dict]:
    return _rows("WHERE user_id = ?", (user_id,), limit)


def read_for_tenant(tenant_id: int | None, limit: int = 200, before_seq: int | None = None) -> list[dict]:
    tk = "platform" if tenant_id is None else f"t{tenant_id}"
    if before_seq:
        return _rows("WHERE tenant_key = ? AND seq < ?", (tk, int(before_seq)), limit)
    return _rows("WHERE tenant_key = ?", (tk,), limit)


def verify(tenant_id: int | None = None, *, all_tenants: bool = False) -> dict:
    keys = None if all_tenants else ["platform" if tenant_id is None else f"t{tenant_id}"]
    result = {"ok": True, "checked": 0, "problems": []}
    with _LOCK:
        con = _connect()
        try:
            if keys is None:
                keys = [r[0] for r in con.execute("SELECT DISTINCT tenant_key FROM audit_events")]
            for tk in keys:
                prev, expected = GENESIS, 1
                for seq, eid, ts, tseq, payload, ph, h in con.execute(
                        "SELECT seq, event_id, ts, tseq, payload, prev_hash, hash FROM audit_events WHERE tenant_key=? ORDER BY tseq", (tk,)):
                    result["checked"] += 1
                    if tseq != expected:
                        result["problems"].append({"tenant": tk, "seq": seq, "issue": "missing or reordered records"})
                        expected = tseq
                    if ph != prev or not hmac.compare_digest(h, _mac(ph, tk, tseq, eid, ts, payload)):
                        result["problems"].append({"tenant": tk, "seq": seq, "issue": "record altered"})
                    prev, expected = h, expected + 1
        finally:
            con.close()
    result["ok"] = not result["problems"]
    return result


def head(tenant_id: int | None) -> dict:
    tk = "platform" if tenant_id is None else f"t{tenant_id}"
    with _LOCK:
        con = _connect()
        try:
            row = con.execute("SELECT tseq, hash FROM audit_events WHERE tenant_key=? ORDER BY tseq DESC LIMIT 1", (tk,)).fetchone()
        finally:
            con.close()
    return {"tenant": tk, "count": row[0] if row else 0, "head_hash": row[1] if row else GENESIS,
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def export_for_tenant(tenant_id: int | None) -> dict:
    return {"head": head(tenant_id), "verification": verify(tenant_id), "events": read_for_tenant(tenant_id, 100000)}
