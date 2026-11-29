"""Role-based access control with strict tenant isolation. Deny by default.

* A `Principal` is rebuilt from the database on every request, so a revoked role, a deactivated user or a suspended tenant
  takes effect immediately. Nothing about identity, tenant or role is ever read from the request body.
* Every check compares the resource's tenant with the principal's tenant before any permission is considered.
* Role administration cannot escalate: nobody can grant a permission they do not hold, assign a role to themselves, or
  touch the platform role."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import wraps

from flask import g, jsonify, request, session

from core import audit
from models import AppUser, ConnectionGrant, Role, SavedConnection, Tenant, UserRole, get_session

CLEARANCE = ["public", "internal", "confidential", "sensitive", "restricted"]

PERMISSIONS = {
    "platform:manage": "platform configuration and tenant lifecycle",
    "tenant:manage": "bank-level settings and policies",
    "user:manage": "create, deactivate and edit users of the bank",
    "role:assign": "assign roles to users of the bank",
    "role:manage": "create and edit custom roles",
    "connection:manage": "create and modify database connections",
    "connection:use": "use a database connection that has been shared with the role",
    "schema:view": "view schema metadata and semantic interpretations",
    "index:manage": "run discovery and indexing",
    "query:run": "ask questions and run read-only queries",
    "query:detail": "see individual records (not only aggregates)",
    "query:export": "export results",
    "audit:read": "read the bank's audit records",
    "audit:verify": "verify audit integrity and export it",
    "security:manage": "security policies and access review",
    "feedback:submit": "rate answers and propose corrections",
    "feedback:approve": "approve corrections in the user's own scope",
    "feedback:approve_high_impact": "approve high-impact financial interpretations (independent approver)",
    "learning:manage": "revoke and roll back approved knowledge",
    "policy:manage": "classify data and manage masking / row policies",
}

BUILTIN_ROLES = {
    "platform_admin": {"clearance": "public", "permissions": ["platform:manage"], "tenant_scoped": False},
    "bank_admin": {"clearance": "internal", "permissions": [
        "tenant:manage", "user:manage", "role:assign", "role:manage", "connection:manage", "connection:use", "audit:read", "policy:manage",
        "schema:view"]},
    "security_admin": {"clearance": "internal", "permissions": ["security:manage", "audit:read", "audit:verify", "schema:view"]},
    "data_engineer": {"clearance": "internal", "permissions": ["connection:manage", "connection:use", "schema:view", "index:manage"]},
    "data_analyst": {"clearance": "confidential", "permissions": [
        "connection:use", "schema:view", "query:run", "query:detail", "query:export", "feedback:submit", "feedback:approve"]},
    "business_user": {"clearance": "confidential", "permissions": ["connection:use", "schema:view", "query:run", "feedback:submit"]},
    "auditor": {"clearance": "internal", "permissions": ["audit:read", "audit:verify", "schema:view"]},
    "read_only": {"clearance": "internal", "permissions": ["connection:use", "query:run"]},
    "data_steward": {"clearance": "confidential", "permissions": [
        "connection:use", "schema:view", "query:run", "feedback:submit", "feedback:approve", "feedback:approve_high_impact", "learning:manage"]},
}

ADMIN_WORKSPACE_PERMISSIONS = frozenset({
    "platform:manage", "tenant:manage", "user:manage", "role:assign", "role:manage",
    "security:manage", "policy:manage",
})
EXPERT_WORKSPACE_PERMISSIONS = frozenset({
    "connection:manage", "index:manage", "feedback:approve", "feedback:approve_high_impact", "learning:manage",
})


@dataclass(frozen=True)
class Principal:
    user_id: int
    tenant_id: int | None
    roles: tuple = ()
    role_ids: tuple = ()
    permissions: frozenset = field(default_factory=frozenset)
    clearance: str = "public"
    username: str = ""

    def has(self, perm: str) -> bool:
        return perm in self.permissions

    @property
    def workspace_role(self) -> str:
        if self.permissions & ADMIN_WORKSPACE_PERMISSIONS:
            return "admin"
        if self.permissions & EXPERT_WORKSPACE_PERMISSIONS:
            return "expert"
        return "user"

    def can_access_workspace(self, area: str) -> bool:
        role = self.workspace_role
        return role in {"expert", "admin"} if area == "advanced" else role == area


@dataclass
class Decision:
    allowed: bool
    reason: str = ""


class AuthorizationError(Exception):
    def __init__(self, message: str, status: int = 403):
        super().__init__(message)
        self.status = status


def _perms(role: Role) -> list:
    try:
        return [p for p in json.loads(role.permissions_json or "[]") if p in PERMISSIONS]
    except ValueError:
        return []


def load_principal(user_id: int | None, epoch: int | None = None) -> Principal | None:
    if not user_id:
        return None
    db = get_session()
    try:
        user = db.get(AppUser, user_id)
        if not user or user.is_active is False:
            return None
        if epoch is not None and (user.session_epoch or 0) != epoch:
            return None
        if user.tenant_id is not None:
            tenant = db.get(Tenant, user.tenant_id)
            if not tenant or tenant.status != "active":
                return None
        roles = (db.query(Role).join(UserRole, UserRole.role_id == Role.id).filter(UserRole.user_id == user_id).all())
        roles = [r for r in roles if r.tenant_id == user.tenant_id]
        perms = frozenset(p for r in roles for p in _perms(r))
        clear = max((CLEARANCE.index(r.clearance) for r in roles if r.clearance in CLEARANCE), default=0)
        return Principal(user_id=user.id, tenant_id=user.tenant_id, roles=tuple(r.name for r in roles), role_ids=tuple(r.id for r in roles),
                         permissions=perms, clearance=CLEARANCE[clear], username=user.username)
    finally:
        db.close()


def authorize(principal: Principal | None, permission: str, *, tenant_id: int | None = None) -> Decision:
    if principal is None:
        return Decision(False, "not authenticated")
    if permission not in PERMISSIONS:
        return Decision(False, "unknown permission")
    if permission.startswith("platform:"):
        return Decision(principal.tenant_id is None and principal.has(permission), "platform permission")
    if principal.tenant_id is None:
        return Decision(False, "platform accounts hold no tenant permissions")
    if tenant_id is not None and tenant_id != principal.tenant_id:
        return Decision(False, "resource belongs to another tenant")
    if not principal.has(permission):
        return Decision(False, f"missing permission {permission}")
    return Decision(True, "granted")


def can_use_connection(principal: Principal, conn: SavedConnection) -> Decision:
    d = authorize(principal, "connection:use", tenant_id=conn.tenant_id)
    if not d.allowed:
        d = authorize(principal, "connection:manage", tenant_id=conn.tenant_id)
        if not d.allowed:
            return d
    if conn.user_id == principal.user_id:
        return Decision(True, "owner")
    db = get_session()
    try:
        grants = db.query(ConnectionGrant).filter_by(connection_id=conn.id, tenant_id=principal.tenant_id).all()
        for gr in grants:
            if gr.user_id == principal.user_id or (gr.role_id and gr.role_id in principal.role_ids):
                return Decision(True, "granted to role or user")
        if conn.visibility == "tenant" and principal.has("connection:manage"):
            return Decision(True, "tenant connection, manager")
    finally:
        db.close()
    return Decision(False, "connection not shared with this user or role")


def current_principal() -> Principal | None:
    if "principal" in g.__dict__:
        return g.principal
    g.principal = load_principal(session.get("user_id"), session.get("epoch", -1))
    return g.principal


def requires(permission: str, *, workspace: str | None = None):
    """Route decorator: authenticated, active, tenant-valid, and holding `permission`; every denial is audited."""
    def deco(fn):
        @wraps(fn)
        def wrapped(*a, **kw):
            p = current_principal()
            if p is None:
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Please log in."}), 401
                from flask import redirect, url_for
                return redirect(url_for("login_page"))
            d = authorize(p, permission)
            if d.allowed and workspace and not p.can_access_workspace(workspace):
                d = Decision(False, f"workspace access requires {workspace}")
            if not d.allowed:
                audit.record("authz_denied", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action=permission,
                             resource=request.path, decision="deny", outcome="denied", reason=d.reason, risk="medium")
                return jsonify({"ok": False, "error": "You do not have permission to do that."}), 403
            return fn(*a, **kw)
        return wrapped
    return deco


# ----------------------------------------------------------------- administration (service layer, no Flask)
def seed_builtin_roles(db, tenant_id: int | None) -> dict:
    out = {}
    for name, spec in BUILTIN_ROLES.items():
        if (tenant_id is None) != (not spec.get("tenant_scoped", True)):
            continue
        row = db.query(Role).filter_by(tenant_id=tenant_id, name=name).first()
        if not row:
            row = Role(tenant_id=tenant_id, name=name, permissions_json=json.dumps(spec["permissions"]), clearance=spec["clearance"], builtin=True)
            db.add(row)
            db.flush()
        out[name] = row
    return out


def create_tenant(slug: str, name: str, *, actor: Principal | None = None) -> int:
    if actor is not None and not authorize(actor, "platform:manage").allowed:
        raise AuthorizationError("Only a platform administrator can create a bank.")
    db = get_session()
    try:
        t = Tenant(slug=slug, name=name)
        db.add(t)
        db.flush()
        seed_builtin_roles(db, t.id)
        db.commit()
        audit.record("tenant_created", user_id=actor.user_id if actor else None, tenant_id=t.id, action="tenant:create", resource=slug,
                     decision="allow", outcome="success", risk="high")
        return t.id
    finally:
        db.close()


def add_user_to_tenant(user_id: int, tenant_id: int, role_names: list[str], *, actor: Principal | None = None) -> None:
    """Bootstrap / invitation path. With an actor, the actor must be allowed to assign every requested role."""
    db = get_session()
    try:
        user = db.get(AppUser, user_id)
        if user is None:
            raise AuthorizationError("Unknown user.", 404)
        if actor is not None:
            _check_assignment(db, actor, user, tenant_id, role_names)
        user.tenant_id = tenant_id
        for name in role_names:
            role = db.query(Role).filter_by(tenant_id=tenant_id, name=name).first()
            if not role:
                raise AuthorizationError(f"Unknown role {name}.", 400)
            if not db.query(UserRole).filter_by(user_id=user_id, role_id=role.id).first():
                db.add(UserRole(user_id=user_id, role_id=role.id, granted_by=actor.user_id if actor else None))
        db.commit()
        audit.record("role_assigned", user_id=actor.user_id if actor else None, tenant_id=tenant_id, action="role:assign",
                     resource=f"user:{user_id}", decision="allow", outcome="success", roles=role_names, risk="high")
    finally:
        db.close()


def _check_assignment(db, actor: Principal, target: AppUser, tenant_id: int, role_names: list[str]) -> None:
    if not authorize(actor, "role:assign", tenant_id=tenant_id).allowed:
        raise AuthorizationError("You cannot assign roles.")
    if actor.user_id == target.id:
        raise AuthorizationError("You cannot change your own roles.")
    if target.tenant_id not in (None, tenant_id):
        raise AuthorizationError("That user belongs to another bank.")
    for name in role_names:
        role = db.query(Role).filter_by(tenant_id=tenant_id, name=name).first()
        if not role:
            raise AuthorizationError(f"Unknown role {name}.", 400)
        missing = set(_perms(role)) - set(actor.permissions)
        if missing:
            raise AuthorizationError("You cannot grant permissions you do not hold: " + ", ".join(sorted(missing)))
        if CLEARANCE.index(role.clearance) > CLEARANCE.index(actor.clearance) and not actor.has("tenant:manage"):
            raise AuthorizationError("You cannot grant a higher data clearance than your own.")


def revoke_role(target_user_id: int, role_name: str, *, actor: Principal) -> None:
    db = get_session()
    try:
        target = db.get(AppUser, target_user_id)
        if target is None or target.tenant_id != actor.tenant_id or not authorize(actor, "role:assign", tenant_id=target.tenant_id).allowed:
            raise AuthorizationError("Not allowed.")
        role = db.query(Role).filter_by(tenant_id=actor.tenant_id, name=role_name).first()
        if role:
            db.query(UserRole).filter_by(user_id=target_user_id, role_id=role.id).delete()
            db.commit()
        audit.record("role_revoked", user_id=actor.user_id, tenant_id=actor.tenant_id, action="role:revoke", resource=f"user:{target_user_id}",
                     decision="allow", outcome="success", roles=[role_name], risk="high")
    finally:
        db.close()


def create_custom_role(name: str, permissions: list[str], clearance: str, *, actor: Principal) -> int:
    if not authorize(actor, "role:manage", tenant_id=actor.tenant_id).allowed:
        raise AuthorizationError("You cannot manage roles.")
    unknown = [p for p in permissions if p not in PERMISSIONS or p.startswith("platform:")]
    if unknown:
        raise AuthorizationError("Unknown or forbidden permissions: " + ", ".join(unknown), 400)
    missing = set(permissions) - set(actor.permissions)
    if missing:
        raise AuthorizationError("You cannot grant permissions you do not hold: " + ", ".join(sorted(missing)))
    if clearance not in CLEARANCE or CLEARANCE.index(clearance) > CLEARANCE.index(actor.clearance) and not actor.has("tenant:manage"):
        raise AuthorizationError("Invalid or too-high clearance.", 400)
    db = get_session()
    try:
        if db.query(Role).filter_by(tenant_id=actor.tenant_id, name=name).first():
            raise AuthorizationError("A role with that name exists.", 400)
        r = Role(tenant_id=actor.tenant_id, name=name, permissions_json=json.dumps(sorted(permissions)), clearance=clearance, builtin=False)
        db.add(r)
        db.commit()
        audit.record("role_created", user_id=actor.user_id, tenant_id=actor.tenant_id, action="role:create", resource=name,
                     decision="allow", outcome="success", risk="high")
        return r.id
    finally:
        db.close()


def provision_legacy_accounts() -> int:
    """Upgrade path: accounts and connections created before tenancy existed get a personal tenant (the account is its
    administrator and analyst) and their connections move into it. Idempotent."""
    db = get_session()
    done = 0
    try:
        seed_builtin_roles(db, None)
        db.commit()
        for user in db.query(AppUser).filter(AppUser.tenant_id.is_(None)).all():
            if db.query(UserRole).join(Role, Role.id == UserRole.role_id).filter(UserRole.user_id == user.id, Role.tenant_id.is_(None)).first():
                continue
            t = Tenant(slug=f"u{user.id}-{user.username.lower()}"[:60], name=f"{user.username} workspace")
            db.add(t)
            db.flush()
            roles = seed_builtin_roles(db, t.id)
            user.tenant_id = t.id
            for name in ("bank_admin", "data_engineer", "data_analyst"):
                db.add(UserRole(user_id=user.id, role_id=roles[name].id))
            done += 1
        db.query(SavedConnection).filter(SavedConnection.tenant_id.is_(None)).update(
            {SavedConnection.tenant_id: db.query(AppUser.tenant_id).filter(AppUser.id == SavedConnection.user_id).scalar_subquery()},
            synchronize_session=False)
        db.commit()
        return done
    finally:
        db.close()


def revoke_sessions(user_id: int | None) -> None:
    """Invalidates every signed session cookie issued to the user (logout, deactivation, password change)."""
    if not user_id:
        return
    db = get_session()
    try:
        user = db.get(AppUser, user_id)
        if user:
            user.session_epoch = (user.session_epoch or 0) + 1
            db.commit()
    finally:
        db.close()
