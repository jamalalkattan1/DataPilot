"""Who may use and manage a saved database connection. Built on core/rbac.py (one authorization system, deny by default).

Access to one connection has two levels (2026-11-22, the owner's definition):
  * "view"  - full use of the database through DataPilot: the Database Overview, asking questions in Chat, results, dashboards
              and insights. A View user cannot create, edit or delete connections and cannot share the database.
  * "query" - everything View allows, plus managing this connection and its sharing: grant View or Query to existing users of
              the organisation and revoke access. Only for accounts whose roles hold `connection:manage` (SQL Experts and Admins),
              because Query includes managing database connections, which a Normal User may never do.
A level never adds role permissions and never touches roles: granting Query cannot make anyone an Admin.

The person who connected (saved) a database has Query on it. An Admin (`tenant:manage`) manages access to every connection of the
organisation; reading a connection's data still needs it to be shared with them (managing access is not reading data).
Everything is checked against the principal's tenant first, and the principal is rebuilt from the database on every request, so
a revoked grant takes effect on the very next request (core/rbac.py, and the session check in app.py)."""
from __future__ import annotations

from datetime import datetime

from core import audit, rbac
from core.rbac import AuthorizationError, Principal
from models import AppUser, ConnectionGrant, Role, SavedConnection, get_session

LEVELS = ("view", "query")
LEVEL_LABEL = {"view": "View: uses the database (overview, chat, results, dashboards, insights)",
               "query": "Query: uses the database and manages the connection and who can access it"}
SHORT_LABEL = {"view": "View", "query": "Query"}


def _level(grant: ConnectionGrant) -> str:
    return "query" if grant.access == "query" else "view"


def _matching_grants(db, principal: Principal, conn: SavedConnection) -> list[ConnectionGrant]:
    rows = db.query(ConnectionGrant).filter_by(connection_id=conn.id, tenant_id=principal.tenant_id).all()
    return [g for g in rows if g.user_id == principal.user_id or (g.role_id and g.role_id in principal.role_ids)]


def can_manage(principal: Principal | None, conn: SavedConnection | None) -> bool:
    """Query level: may manage this connection and its sharing."""
    if principal is None or conn is None or principal.tenant_id is None or conn.tenant_id != principal.tenant_id:
        return False
    if not rbac.authorize(principal, "connection:manage", tenant_id=conn.tenant_id).allowed:
        return False
    if conn.user_id == principal.user_id or principal.has("tenant:manage"):
        return True
    db = get_session()
    try:
        return any(_level(g) == "query" and g.user_id == principal.user_id for g in _matching_grants(db, principal, conn))
    finally:
        db.close()


def can_use(principal: Principal | None, conn: SavedConnection | None) -> bool:
    """View level: may open the connection and use it (rbac.can_use_connection: owner, a grant to the person or one of their roles)."""
    return bool(principal is not None and conn is not None and principal.tenant_id is not None and conn.tenant_id == principal.tenant_id
                and rbac.can_use_connection(principal, conn).allowed)


def can_ask(principal: Principal | None, conn: SavedConnection | None) -> bool:
    """May ask questions about it: can_use plus the role permission query:run."""
    return bool(can_use(principal, conn) and principal.has("query:run"))


def effective_access(principal: Principal | None, conn: SavedConnection | None) -> str | None:
    """"query" (manages it), "view" (uses it) or None (no access: the connection must not even be named to this person)."""
    if can_manage(principal, conn):
        return "query"
    if can_use(principal, conn):
        return "view"
    return None


def can_view(principal: Principal | None, conn: SavedConnection | None) -> bool:
    return effective_access(principal, conn) is not None


def visible_connections(principal: Principal | None) -> list[tuple[SavedConnection, str]]:
    """(connection, level) for every connection of the principal's organisation the principal has any access to."""
    if principal is None or principal.tenant_id is None:
        return []
    db = get_session()
    try:
        conns = db.query(SavedConnection).filter_by(tenant_id=principal.tenant_id).order_by(SavedConnection.id).all()
        db.expunge_all()
    finally:
        db.close()
    out = []
    for c in conns:
        lvl = effective_access(principal, c)
        if lvl:
            out.append((c, lvl))
    return out


def load_connection(principal: Principal | None, conn_id) -> SavedConnection | None:
    """The connection, only if it belongs to the principal's organisation (otherwise None: callers answer 404, never 403, so an id
    of another organisation cannot be told apart from one that does not exist)."""
    if principal is None or principal.tenant_id is None:
        return None
    try:
        cid = int(conn_id)
    except (TypeError, ValueError):
        return None
    db = get_session()
    try:
        conn = db.query(SavedConnection).filter_by(id=cid, tenant_id=principal.tenant_id).first()
        if conn is not None:
            db.expunge(conn)
        return conn
    finally:
        db.close()


# ----------------------------------------------------------------------------------------------------------- grant service
def grant(actor: Principal, conn_id, *, user_id=None, role_id=None, access: str = "view") -> dict:
    """Gives (or changes) a person's or a role's level on a connection the actor manages. Only View or Query can be given; roles
    and account types are never changed here."""
    access = (access or "view").strip().lower()
    if access not in LEVELS:
        raise AuthorizationError("Choose an access level: View or Query.", 400)
    conn = load_connection(actor, conn_id)
    if conn is None or not can_manage(actor, conn):
        raise AuthorizationError("Not found.", 404)
    if bool(user_id) == bool(role_id):
        raise AuthorizationError("Specify one user or one role of your organisation.", 400)
    db = get_session()
    try:
        user = db.query(AppUser).filter_by(id=int(user_id), tenant_id=actor.tenant_id).first() if user_id else None
        role = db.query(Role).filter_by(id=int(role_id), tenant_id=actor.tenant_id).first() if role_id else None
        if user_id and user is None or role_id and role is None:
            raise AuthorizationError("Specify one user or one role of your organisation.", 400)
        if user is not None and user.id == actor.user_id:
            raise AuthorizationError("You cannot change your own access.", 403)
        if user is not None and user.id == conn.user_id:
            raise AuthorizationError("That person connected this database and already manages it.", 400)
        if access == "query":
            if role is not None:
                raise AuthorizationError("Query access is given to a person (a SQL Expert or Admin), not to a role.", 400)
            target = rbac.load_principal(user.id)
            if target is None or not target.has("connection:manage"):
                raise AuthorizationError("Query access includes managing database connections, which only SQL Experts and Admins "
                                         "may do. Give this person View access: they can still ask questions and use dashboards.", 400)
        q = db.query(ConnectionGrant).filter_by(connection_id=conn.id, tenant_id=actor.tenant_id)
        row = (q.filter_by(user_id=user.id) if user is not None else q.filter_by(role_id=role.id)).first()
        before = _level(row) if row else None
        if row is None:
            row = ConnectionGrant(tenant_id=actor.tenant_id, connection_id=conn.id, user_id=user.id if user else None,
                                  role_id=role.id if role else None)
            db.add(row)
        row.access, row.granted_by, row.granted_at = access, actor.user_id, datetime.utcnow()
        db.commit()
        gid = row.id
    finally:
        db.close()
    audit.record("connection_shared" if before is None else "connection_access_changed", user_id=actor.user_id, tenant_id=actor.tenant_id,
                 roles=list(actor.roles), action="connection:manage", resource=f"connection:{conn.id}", decision="allow", outcome="granted",
                 risk="high", grantee=user_id, role_id=role_id, access=access, previous=before)
    return {"id": gid, "access": access, "previous": before}


def revoke(actor: Principal, conn_id, grant_id) -> None:
    conn = load_connection(actor, conn_id)
    if conn is None or not can_manage(actor, conn):
        raise AuthorizationError("Not found.", 404)
    db = get_session()
    try:
        row = db.query(ConnectionGrant).filter_by(id=int(grant_id), connection_id=conn.id, tenant_id=actor.tenant_id).first()
        if row is None:
            raise AuthorizationError("Not found.", 404)
        if row.user_id == actor.user_id:
            raise AuthorizationError("You cannot change your own access.", 403)
        info = {"grantee": row.user_id, "role_id": row.role_id, "access": _level(row)}
        db.delete(row)
        db.commit()
    finally:
        db.close()
    audit.record("connection_unshared", user_id=actor.user_id, tenant_id=actor.tenant_id, roles=list(actor.roles), action="connection:manage",
                 resource=f"connection:{conn.id}", decision="allow", outcome="revoked", risk="high", grant=int(grant_id), **info)


def _username(db, uid) -> str | None:
    u = db.get(AppUser, uid) if uid else None
    return u.username if u else None


def describe(actor: Principal, conn: SavedConnection) -> dict:
    """The access picture of one connection for its managers: the grants (who granted what, when) and, for every person of the
    organisation, what they can do with it and why. Never contains credentials or connection details."""
    db = get_session()
    try:
        grants = []
        for g in db.query(ConnectionGrant).filter_by(connection_id=conn.id, tenant_id=actor.tenant_id).order_by(ConnectionGrant.id).all():
            role = db.get(Role, g.role_id) if g.role_id else None
            grants.append({"id": g.id, "user_id": g.user_id, "username": _username(db, g.user_id), "role_id": g.role_id,
                           "role": role.name if role else None, "access": _level(g), "access_label": LEVEL_LABEL[_level(g)],
                           "granted_by": _username(db, g.granted_by), "granted_at": g.granted_at.isoformat() if g.granted_at else None})
        users = db.query(AppUser).filter_by(tenant_id=actor.tenant_id).order_by(AppUser.username).all()
        people_rows = [(u.id, u.username, u.is_active is not False) for u in users]
        owner = _username(db, conn.user_id)
    finally:
        db.close()
    people = []
    for uid, name, active in people_rows:
        p = rbac.load_principal(uid) if active else None
        lvl = effective_access(p, conn) if p else None
        if uid == conn.user_id:
            why = "connected this database"
        elif any(g["user_id"] == uid for g in grants):
            why = "granted to this person"
        elif p is not None and lvl == "query" and p.has("tenant:manage"):
            why = "organisation administrator"
        elif lvl and any(g["role_id"] in (p.role_ids if p else ()) for g in grants):
            why = "granted to one of their roles"
        elif lvl:
            why = "shared with the organisation's connection managers"
        else:
            why = "no access" if active else "account deactivated"
        people.append({"user_id": uid, "username": name, "active": active, "workspace_role": p.workspace_role if p else None,
                       "access": lvl, "access_label": SHORT_LABEL.get(lvl, "No access"), "can_use": bool(p and can_use(p, conn)),
                       "can_ask": bool(p and can_ask(p, conn)), "can_manage": lvl == "query",
                       "may_receive_query": bool(p and p.has("connection:manage")), "reason": why})
    return {"id": conn.id, "name": conn.name, "db_type": conn.db_type, "owner": owner, "created_at": conn.created_at.isoformat() if conn.created_at else None,
            "grants": grants, "people": people, "your_access": effective_access(actor, conn)}
