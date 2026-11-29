"""Admin endpoints added for the management screens: the caller's identity and permissions, connection sharing (list / grant / revoke).
Authorization and tenant isolation must hold: deny by default, no cross-tenant visibility, no credentials in responses."""
import app as app_module
from models import Role, get_session
from tests.test_tenancy_security import _bank, _client, _login, _mk_user


def _role_id(tenant, name):
    db = get_session()
    try:
        return db.query(Role).filter_by(tenant_id=tenant, name=name).first().id
    finally:
        db.close()


def _save_connection(c, name="Shared PG"):
    r = c.post("/api/connect", json={"db_type": "sqlite", "save_as": name})
    body = r.get_json()
    assert body["ok"], body
    return next(x["id"] for x in c.get("/api/connections").get_json()["connections"] if x["name"] == name)


def test_me_reports_identity_and_permissions():
    assert _client().get("/api/me").status_code == 401
    t = _bank()
    name, uid = _mk_user(t, ["data_analyst"])
    me = _login(name).get("/api/me").get_json()
    assert me["user"]["id"] == uid and me["tenant"]["id"] == t and "data_analyst" in me["roles"]
    assert "query:run" in me["permissions"] and "user:manage" not in me["permissions"]


def test_connection_sharing_list_grant_revoke_and_isolation():
    t, other = _bank(), _bank()
    eng, _ = _mk_user(t, ["data_engineer"])
    admin, _ = _mk_user(t, ["bank_admin"])
    analyst, analyst_id = _mk_user(t, ["data_analyst"])
    foreign_admin, _ = _mk_user(other, ["bank_admin"])
    ce = _login(eng)
    cid = _save_connection(ce, "Secret Name <b>")
    assert ce.post(f"/api/admin/connections/{cid}/grants", json={"role_id": _role_id(t, "data_analyst")}).get_json()["ok"]
    assert ce.post(f"/api/admin/connections/{cid}/grants", json={"user_id": analyst_id}).get_json()["ok"]
    listed = _login(admin).get("/api/admin/connections").get_json()
    conn = next(x for x in listed["connections"] if x["id"] == cid)
    assert {g["role"] for g in conn["grants"]} >= {"data_analyst"} and analyst in {g["username"] for g in conn["grants"]}
    text = str(listed)
    assert "password" not in text.lower() and "encrypted" not in text.lower()
    # the analyst can now use the shared connection, but cannot administer it
    ca = _login(analyst)
    assert ca.get("/api/admin/connections").status_code == 403
    assert ca.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    # another bank sees nothing and cannot revoke
    cf = _login(foreign_admin)
    assert cid not in {x["id"] for x in cf.get("/api/admin/connections").get_json()["connections"]}
    gid = conn["grants"][0]["id"]
    assert cf.delete(f"/api/admin/connections/{cid}/grants/{gid}").status_code == 404
    # revoke both grants; the analyst loses access
    for g in conn["grants"]:
        assert ce.delete(f"/api/admin/connections/{cid}/grants/{g['id']}").get_json()["ok"]
    assert ce.delete(f"/api/admin/connections/{cid}/grants/{gid}").status_code == 404
    assert _login(analyst).post("/api/connect", json={"connection_id": cid}).status_code == 404


def test_admin_screens_endpoints_deny_by_default():
    t = _bank()
    user, _ = _mk_user(t, ["business_user"])
    c = _login(user)
    for url in ("/api/admin/connections", "/api/admin/users", "/api/admin/roles", "/api/admin/policies", "/api/admin/settings", "/api/audit"):
        assert c.get(url).status_code == 403, url
    assert c.delete("/api/admin/connections/1/grants/1").status_code == 403
    assert app_module.app is not None
