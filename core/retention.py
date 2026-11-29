from __future__ import annotations

import json
from datetime import datetime, timedelta

from core import audit
from models import AppUser, Conversation, Message, Tenant, get_session


def purge_conversations(tenant_id: int, days: int | None = None, *, actor_id: int | None = None) -> dict:
    db = get_session()
    try:
        tenant = db.get(Tenant, tenant_id)
        if tenant is None:
            return {"deleted_conversations": 0, "deleted_messages": 0}
        if days is None:
            days = json.loads(tenant.settings_json or "{}").get("retention_days")
        if not isinstance(days, int) or days < 1:
            return {"deleted_conversations": 0, "deleted_messages": 0, "skipped": "no retention period configured"}
        cutoff = datetime.utcnow() - timedelta(days=days)
        users = [u.id for u in db.query(AppUser).filter_by(tenant_id=tenant_id).all()]
        old = db.query(Conversation).filter(Conversation.user_id.in_(users), Conversation.created_at < cutoff).all() if users else []
        n_msg = 0
        for c in old:
            n_msg += db.query(Message).filter_by(conversation_id=c.id).count()
            db.delete(c)
        db.commit()
        try:
            db.execute(__import__("sqlalchemy").text("VACUUM"))
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()
    audit.record("retention_purge", user_id=actor_id, tenant_id=tenant_id, action="tenant:manage", decision="allow", outcome="success",
                 risk="medium", days=days, conversations=len(old), messages=n_msg)
    return {"deleted_conversations": len(old), "deleted_messages": n_msg, "retention_days": days}
