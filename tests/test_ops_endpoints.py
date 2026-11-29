from models import Conversation, get_session
from tests.test_tenancy_security import _bank, _client, _login, _mk_user


def test_health_is_public_and_reports_components():
    r = _client().get("/api/health")
    assert r.status_code == 200 and r.get_json()["checks"]["app_db"] == "ok"
    assert "password" not in r.get_data(as_text=True).lower()


def test_metrics_need_security_permission_and_expose_no_identifiers():
    t = _bank()
    a, _ = _mk_user(t, ["data_analyst"])
    s, _ = _mk_user(t, ["security_admin"])
    assert _login(a).get("/api/admin/metrics").status_code == 403
    c = _login(s)
    c.get("/api/connections")
    body = c.get("/api/admin/metrics").get_json()
    assert body["ok"] and any(v["count"] >= 1 for v in body["http"].values())
    assert s not in str(body)


def test_conversation_and_audit_pagination():
    t = _bank()
    name, uid = _mk_user(t, ["data_analyst", "auditor"])
    db = get_session()
    try:
        for i in range(7):
            db.add(Conversation(user_id=uid, title=f"c{i}"))
        db.commit()
    finally:
        db.close()
    c = _login(name)
    p1 = c.get("/api/conversations?limit=3").get_json()
    p2 = c.get(f"/api/conversations?limit=3&offset={p1['next_offset']}").get_json()
    assert len(p1["conversations"]) == 3 and len(p2["conversations"]) == 3
    assert not {x["id"] for x in p1["conversations"]} & {x["id"] for x in p2["conversations"]}
    assert c.get("/api/conversations?limit=x").status_code == 400
    for _ in range(3):
        c.get("/api/audit?limit=2")
    a1 = c.get("/api/audit?limit=2").get_json()
    a2 = c.get(f"/api/audit?limit=2&before={a1['next_before']}").get_json()
    assert a1["next_before"] and all(e["seq"] < a1["next_before"] for e in a2["events"])
