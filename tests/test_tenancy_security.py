"""Tenant isolation, RBAC, privilege escalation, audit integrity and approvals through the real Flask app."""
import uuid

import app as app_module
from core import audit, rbac
from models import AppUser, get_session
from tests.test_app_e2e import mgr  # noqa: F401


def _client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def _mk_user(tenant_id, roles, name=None):
    from core.auth import register_user
    name = name or f"u_{uuid.uuid4().hex[:8]}"
    u = register_user(name, f"{name}@example.com", "password123")
    rbac.add_user_to_tenant(u.id, tenant_id, roles)
    return name, u.id


def _login(name):
    c = _client()
    r = c.post("/api/auth/login", json={"identifier": name, "password": "password123"})
    assert r.get_json()["ok"], r.get_json()
    return c


def _bank(slug=None):
    return rbac.create_tenant(slug or f"bank_{uuid.uuid4().hex[:6]}", "Test Bank")


def test_admin_routes_require_permission_and_deny_by_default():
    t = _bank()
    analyst, _ = _mk_user(t, ["data_analyst"])
    c = _login(analyst)
    for method, url in [("get", "/api/admin/users"), ("get", "/api/admin/roles"), ("get", "/api/admin/policies"),
                        ("get", "/api/admin/settings"), ("get", "/api/admin/tenants"), ("get", "/api/audit"),
                        ("get", "/api/audit/verify"), ("get", "/api/audit/export")]:
        assert getattr(c, method)(url).status_code == 403, url


def test_bank_admin_cannot_see_or_touch_other_bank():
    ta, tb = _bank(), _bank()
    admin_a, _ = _mk_user(ta, ["bank_admin"])
    _, victim_b = _mk_user(tb, ["data_analyst"])
    c = _login(admin_a)
    ids = {u["id"] for u in c.get("/api/admin/users").get_json()["users"]}
    assert victim_b not in ids
    assert c.post(f"/api/admin/users/{victim_b}/active", json={"active": False}).status_code == 404
    assert c.post(f"/api/admin/users/{victim_b}/roles", json={"add": ["bank_admin"]}).status_code in (403, 404)
    db = get_session()
    try:
        assert db.get(AppUser, victim_b).is_active is not False
    finally:
        db.close()
    assert c.post("/api/admin/tenants", json={"slug": "x", "name": "x"}).status_code == 403


def test_privilege_escalation_blocked():
    t = _bank()
    admin, admin_id = _mk_user(t, ["bank_admin"])
    c = _login(admin)
    assert c.post(f"/api/admin/users/{admin_id}/roles", json={"add": ["data_steward"]}).status_code == 403
    assert c.post("/api/admin/roles", json={"name": "x", "permissions": ["platform:manage"], "clearance": "internal"}).status_code in (400, 403)
    assert c.post("/api/admin/roles", json={"name": "y", "permissions": ["query:run"], "clearance": "internal"}).status_code in (400, 403)
    assert c.post("/api/admin/settings", json={"four_eyes": False}).status_code == 400
    assert c.post(f"/api/admin/users/{admin_id}/active", json={"active": False}).status_code == 403


def test_user_creation_cannot_grant_unheld_permissions():
    t = _bank()
    admin, _ = _mk_user(t, ["bank_admin"])
    c = _login(admin)
    r = c.post("/api/admin/users", json={"username": f"n_{uuid.uuid4().hex[:6]}", "email": f"{uuid.uuid4().hex[:6]}@x.com",
                                        "password": "password123", "roles": ["data_steward"]})
    assert r.status_code == 403
    r = c.post("/api/admin/users", json={"username": f"n_{uuid.uuid4().hex[:6]}", "email": f"{uuid.uuid4().hex[:6]}@x.com",
                                        "password": "password123", "roles": ["auditor"]})
    assert r.status_code == 403


def test_revocation_takes_effect_immediately():
    t = _bank()
    admin, _ = _mk_user(t, ["bank_admin", "security_admin"])
    auditor, aid = _mk_user(t, ["auditor"])
    ca, cu = _login(auditor), _login(admin)
    assert ca.get("/api/audit").status_code == 200
    assert cu.post(f"/api/admin/users/{aid}/roles", json={"remove": ["auditor"]}).status_code == 200
    assert ca.get("/api/audit").status_code == 403
    _, bid = _mk_user(t, ["auditor"], name=None)
    assert cu.post(f"/api/admin/users/{bid}/active", json={"active": False}).status_code == 200


def test_audit_is_tenant_scoped_verifiable_and_tamper_evident():
    ta, tb = _bank(), _bank()
    aud_a, _ = _mk_user(ta, ["auditor"])
    aud_b, _ = _mk_user(tb, ["auditor"])
    audit.record("probe_event", tenant_id=ta, action="x", decision="allow", outcome="a-only-marker")
    audit.record("probe_event", tenant_id=tb, action="x", decision="allow", outcome="b-only-marker")
    ca, cb = _login(aud_a), _login(aud_b)
    ea = ca.get("/api/audit?limit=500").get_json()["events"]
    assert any("a-only-marker" in str(e) for e in ea) and not any("b-only-marker" in str(e) for e in ea)
    v = ca.get("/api/audit/verify").get_json()
    assert v["verification"]["ok"] is True
    assert cb.get("/api/audit/verify").get_json()["verification"]["ok"] is True
    import sqlite3
    from config import Config
    con = sqlite3.connect(Config.AUDIT_DB_PATH)
    try:
        failed = False
        try:
            con.execute("UPDATE audit_events SET outcome='tampered' WHERE tenant_id=?", (ta,))
            con.commit()
        except sqlite3.DatabaseError:
            failed = True
        assert failed, "audit table must reject UPDATE"
    finally:
        con.close()


def test_policy_admin_validation_and_tenant_scope():
    ta, tb = _bank(), _bank()
    admin_a, _ = _mk_user(ta, ["bank_admin"])
    admin_b, _ = _mk_user(tb, ["bank_admin"])
    ca, cb = _login(admin_a), _login(admin_b)
    r = ca.post("/api/admin/policies", json={"table": "customers", "column": "email", "classification": "restricted", "action": "mask"})
    assert r.status_code == 201
    pid = r.get_json()["policy_id"]
    assert ca.post("/api/admin/policies", json={"table": "t", "action": "nonsense"}).status_code == 400
    assert ca.post("/api/admin/policies", json={"table": "t", "row_filter": "))) drop"}).status_code == 400
    assert cb.delete(f"/api/admin/policies/{pid}").status_code == 404
    assert cb.get("/api/admin/policies").get_json()["policies"] == []
    assert ca.delete(f"/api/admin/policies/{pid}").status_code == 200


def test_approvals_listing_is_tenant_scoped():
    ta, tb = _bank(), _bank()
    a, _ = _mk_user(ta, ["data_analyst"])
    b, _ = _mk_user(tb, ["data_analyst"])
    ca, cb = _login(a), _login(b)
    assert ca.get("/api/approvals").get_json()["approvals"] == []
    assert cb.post("/api/approvals/999999/approve", json={}).status_code in (403, 404)
    assert cb.post("/api/approvals/999999/revoke", json={}).status_code in (403, 404)


def test_idor_on_connection_grants():
    ta, tb = _bank(), _bank()
    admin_a, _ = _mk_user(ta, ["bank_admin"])
    c = _login(admin_a)
    assert c.post("/api/admin/connections/999999/grants", json={"role_id": 1}).status_code == 404


def test_retention_purge_removes_only_old_conversations_of_own_tenant():
    from datetime import datetime, timedelta
    from core import retention
    from models import Conversation, Message
    ta, tb = _bank(), _bank()
    _, ua = _mk_user(ta, ["data_analyst"])
    _, ub = _mk_user(tb, ["data_analyst"])
    db = get_session()
    try:
        old_a = Conversation(user_id=ua, created_at=datetime.utcnow() - timedelta(days=100))
        new_a = Conversation(user_id=ua)
        old_b = Conversation(user_id=ub, created_at=datetime.utcnow() - timedelta(days=100))
        db.add_all([old_a, new_a, old_b])
        db.flush()
        db.add(Message(conversation_id=old_a.id, role="user", content="secret old"))
        db.commit()
        ids = (old_a.id, new_a.id, old_b.id)
    finally:
        db.close()
    assert retention.purge_conversations(ta)["skipped"]
    out = retention.purge_conversations(ta, 30)
    assert out["deleted_conversations"] == 1 and out["deleted_messages"] == 1
    db = get_session()
    try:
        assert db.get(Conversation, ids[0]) is None and db.get(Conversation, ids[1]) is not None and db.get(Conversation, ids[2]) is not None
    finally:
        db.close()


def _cookie_copy(c):
    return {k: v for k, v in [(ck.name, ck.value) for ck in c._cookies.values()] } if hasattr(c, "_cookies") else None


def test_stolen_cookie_is_dead_after_logout():
    t = _bank()
    name, _ = _mk_user(t, ["data_analyst"])
    c = _login(name)
    jar = c.get_cookie("session")
    assert c.get("/api/connections").status_code == 200
    thief = _client()
    thief.set_cookie("session", jar.value)
    assert thief.get("/api/connections").status_code == 200
    c.post("/api/auth/logout")
    assert thief.get("/api/connections").status_code in (401, 403)


def test_deactivated_user_and_disabled_tenant_lose_access_immediately():
    t = _bank()
    admin, _ = _mk_user(t, ["bank_admin"])
    victim, vid = _mk_user(t, ["data_analyst"])
    ca, cv = _login(admin), _login(victim)
    assert cv.get("/api/connections").status_code == 200
    assert ca.post(f"/api/admin/users/{vid}/active", json={"active": False}).status_code == 200
    assert cv.get("/api/connections").status_code in (401, 403)
    ca.post(f"/api/admin/users/{vid}/active", json={"active": True})
    assert cv.get("/api/connections").status_code in (401, 403)  # old cookie must not revive
    from models import Tenant
    other, _ = _mk_user(t, ["data_analyst"])
    co = _login(other)
    db = get_session()
    try:
        db.get(Tenant, t).status = "suspended"
        db.commit()
    finally:
        db.close()
    assert co.get("/api/connections").status_code in (401, 403)


def test_deleted_user_session_is_rejected():
    t = _bank()
    name, uid = _mk_user(t, ["data_analyst"])
    c = _login(name)
    db = get_session()
    try:
        db.delete(db.get(AppUser, uid))
        db.commit()
    finally:
        db.close()
    assert c.get("/api/connections").status_code in (401, 403)


def test_platform_admin_can_staff_a_new_bank_but_bank_admin_still_cannot_escalate():
    from core.auth import register_user
    from models import Role, UserRole
    pu = register_user(f"p_{uuid.uuid4().hex[:6]}", f"{uuid.uuid4().hex[:6]}@x.com", "password123")
    db = get_session()
    try:
        role = db.query(Role).filter_by(tenant_id=None, name="platform_admin").first()
        if role is None:
            role = Role(tenant_id=None, name="platform_admin", permissions_json='["platform:manage"]', clearance="public", builtin=True)
            db.add(role)
            db.flush()
        db.add(UserRole(user_id=pu.id, role_id=role.id))
        db.commit()
    finally:
        db.close()
    t = _bank()
    plat = _client()
    assert plat.post("/api/auth/login", json={"identifier": pu.username, "password": "password123"}).get_json()["ok"]
    n = f"an_{uuid.uuid4().hex[:6]}"
    r = plat.post(f"/api/admin/tenants/{t}/users", json={"username": n, "email": f"{n}@x.com", "password": "password123", "roles": ["data_analyst"]})
    assert r.status_code == 201, r.get_json()
    assert plat.post(f"/api/admin/tenants/{t}/users", json={"username": "z", "email": "z@x.com", "password": "password123", "roles": ["nope"]}).status_code == 400
    assert plat.post(f"/api/admin/tenants/{t}/users", json={"username": "q", "email": "q@x.com", "password": "password123", "roles": []}).status_code == 400
    admin, _ = _mk_user(t, ["bank_admin"])
    ca = _login(admin)
    assert ca.post(f"/api/admin/tenants/{t}/users", json={"username": "w", "email": "w@x.com", "password": "password123", "roles": ["data_analyst"]}).status_code == 403
    assert _login(n).get("/api/connections").status_code == 200


def test_workspace_access_levels_preserve_shared_query_use(mgr):
    tenant = _bank()
    admin, _ = _mk_user(tenant, ["bank_admin", "data_analyst", "data_steward"])
    expert, _ = _mk_user(tenant, ["data_analyst", "data_engineer", "data_steward"])
    normal, normal_id = _mk_user(tenant, ["business_user"])
    admin_client, expert_client, normal_client = map(_login, (admin, expert, normal))

    for client, expected in ((admin_client, "admin"), (expert_client, "expert"), (normal_client, "user")):
        assert client.get("/api/me").get_json()["workspace_role"] == expected

    html = normal_client.get("/").get_data(as_text=True)
    for page in ("connections", "schema", "dictionary", "approvals", "admin"):
        assert 'data-tab="' + page + '"' not in html
    for page in ("chat", "dashboard", "insights", "results", "account"):
        assert 'data-tab="' + page + '"' in html

    assert 'data-tab="admin"' not in expert_client.get("/").get_data(as_text=True)
    assert expert_client.get("/api/admin/connections").get_json()["connections"] == []
    assert admin_client.get("/api/admin/connections").status_code == 200
    for client in (admin_client, normal_client):
        assert client.post("/api/feedback/1/confirm", json={}).status_code == 403
        assert client.post("/api/approvals/1/approve", json={}).status_code == 403
    assert expert_client.post("/api/approvals/1/approve", json={}).status_code == 404
    assert normal_client.get("/api/dictionary").status_code == 403
    assert normal_client.get("/api/index/status").status_code == 403

    assert admin_client.post("/api/connect", json={"db_type": "sqlite", "save_as": "Shared demo"}).get_json()["ok"]
    connection = admin_client.get("/api/admin/connections").get_json()["connections"][0]
    grant = admin_client.post(f"/api/admin/connections/{connection['id']}/grants", json={"user_id": normal_id})
    assert grant.status_code == 200
    result = normal_client.post("/api/connect", json={"connection_id": connection["id"]}).get_json()
    assert result["ok"] and not result["tables"] and result["index"] is None
    resumed = normal_client.post(f"/api/conversations/{result['conversation_id']}/resume").get_json()
    assert resumed["ok"] and not resumed["tables"] and resumed["index"] is None
