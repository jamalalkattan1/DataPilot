"""The Database Overview follows the database open in the session, and Admin / SQL Expert switch databases (2026-11-26).

Before: with nothing connected, the overview showed the first saved database the person could view (an earlier test database),
because the page fell back to it. Now /api/overview/databases reports the session's active database ("active"); the page shows
only that one, and nothing database-specific while none is open. Switching goes through the same /api/connect (RBAC, tenant)."""
from tests.test_app_e2e import mgr  # noqa: F401 - fixture
from tests.test_db_access_roles_2026_11_22 import ADMIN, EXPERT, NORMAL, _grant, _org, _save_demo
from tests.test_tenancy_security import _bank, _login, _mk_user


def _dbs(client):
    body = client.get("/api/overview/databases").get_json()
    assert body["ok"], body
    return body


def test_nothing_is_active_before_a_database_is_connected(mgr):
    _t, (admin, _aid), _e, _n = _org()
    ca = _login(admin)
    assert _dbs(ca)["active"] is None                                   # scenario 1: a fresh session has no database
    cid = _save_demo(ca, "Sales A")                                     # connecting (and saving) makes it active
    assert str(_dbs(ca)["active"]) == str(cid)
    assert ca.post("/api/disconnect").status_code == 200
    body = _dbs(ca)
    assert body["active"] is None                                       # disconnected: no stand-in database
    assert any(d["name"] == "Sales A" for d in body["databases"])       # ...but the saved connection is kept


def test_switching_databases_changes_the_active_one_and_its_overview(mgr):
    _t, (admin, _aid), _e, _n = _org()
    ca = _login(admin)
    a = _save_demo(ca, "Database A")
    b = _save_demo(ca, "Database B")
    assert str(_dbs(ca)["active"]) == str(b)                            # the last one connected is active

    for target, name, other in ((a, "Database A", "Database B"), (b, "Database B", "Database A"), (a, "Database A", "Database B")):
        r = ca.post("/api/connect", json={"connection_id": target})     # scenarios 2-4: A -> B -> back to A
        assert r.get_json()["ok"], r.get_json()
        assert str(_dbs(ca)["active"]) == str(target)
        ov = ca.get(f"/api/overview/{target}").get_json()["overview"]
        assert ov["database"] == name and other not in ov["about"]

    fresh = ca.get("/api/overview/databases").get_json()               # scenario 5: a reload asks the server again
    assert str(fresh["active"]) == str(a)
    assert ca.get("/api/session/connection").get_json()["connected"] is True
    names = [c["name"] for c in ca.get("/api/connections").get_json()["connections"]]
    assert "Database A" in names and "Database B" in names                # switching deletes nothing


def test_roles_switching_rights(mgr):
    _t, (admin, _aid), (expert, _eid), (normal, normal_id) = _org()
    ca, ce, cn = _login(admin), _login(expert), _login(normal)
    a = _save_demo(ca, "Shared A")
    b = _save_demo(ca, "Private B")
    assert _dbs(ca)["can_switch"] is True and _dbs(ce)["can_switch"] is True
    assert _dbs(cn)["can_switch"] is False

    assert cn.post("/api/connect", json={"connection_id": a}).status_code == 404     # not shared yet
    assert _dbs(cn)["active"] is None
    assert _grant(ca, a, normal_id, "view").get_json()["ok"]
    assert cn.post("/api/connect", json={"connection_id": a}).get_json()["ok"]       # a database shared with them
    assert str(_dbs(cn)["active"]) == str(a)
    assert cn.post("/api/connect", json={"connection_id": b}).status_code == 404     # never one that is not shared
    assert str(_dbs(cn)["active"]) == str(a)
    assert cn.post("/api/connect", json={"db_type": "sqlite"}).status_code == 403    # no new connections for Normal Users
    assert all(d["name"] != "Private B" for d in _dbs(cn)["databases"])


def test_another_tenant_never_sees_or_activates_the_database(mgr):
    _t, (admin, _aid), _e, _n = _org()
    ca = _login(admin)
    a = _save_demo(ca, "Tenant One DB")
    other_admin, _oid = _mk_user(_bank(), ADMIN)
    co = _login(other_admin)
    body = _dbs(co)
    assert body["active"] is None and all(d["name"] != "Tenant One DB" for d in body["databases"])
    assert co.post("/api/connect", json={"connection_id": a}).status_code == 404
    r = co.get(f"/api/overview/{a}")
    assert r.status_code == 404 and "Tenant One" not in r.get_data(as_text=True)
    assert _dbs(co)["active"] is None


def test_the_page_renders_no_database_content_and_has_the_switcher(mgr):
    _t, (admin, _aid), (expert, _eid), (normal, normal_id) = _org()
    ca = _login(admin)
    a = _save_demo(ca, "Page DB")
    assert _grant(ca, a, normal_id, "view").get_json()["ok"]
    for user in (admin, expert, normal):
        html = _login(user).get("/").get_data(as_text=True)
        assert "Page DB" not in html                                    # the overview is filled from the session's active database
        assert 'id="overview-db"' in html and "Active database" in html  # the switcher (its options come from the API, RBAC applied)
    assert "Switch database" in _login(expert).get("/").get_data(as_text=True)
