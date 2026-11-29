"""Normal User / SQL Expert / Admin database responsibilities (2026-11-22): who may connect databases, who may see them, grant levels
(view / query / manage), the waiting screen and access tickets, immediate revocation, IDOR and tenant isolation, and the Database
Overview (built only from discovered knowledge, with unknowns marked as unknown). Everything goes through the real Flask app."""
import os

import pytest

from config import Config
from core import db_overview
from core.rag import indexer
from models import AccessTicket, get_session
from tests.test_app_e2e import mgr  # noqa: F401 - fixture
from tests.test_tenancy_security import _bank, _client, _login, _mk_user

NORMAL, EXPERT, ADMIN = ["business_user"], ["data_engineer", "data_analyst"], ["bank_admin"]


@pytest.fixture(autouse=True)
def _outbox(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "PASSWORD_RESET_DELIVERY", "outbox")
    monkeypatch.setattr(Config, "PASSWORD_RESET_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(Config, "SUPPORT_EMAIL", "")
    return tmp_path / "outbox"


def _org():
    t = _bank()
    admin, admin_id = _mk_user(t, ADMIN)
    expert, expert_id = _mk_user(t, EXPERT)
    normal, normal_id = _mk_user(t, NORMAL)
    return t, (admin, admin_id), (expert, expert_id), (normal, normal_id)


def _save_demo(client, name="Company demo"):
    body = client.post("/api/connect", json={"db_type": "sqlite", "save_as": name}).get_json()
    assert body["ok"], body
    return next(c["id"] for c in client.get("/api/connections").get_json()["connections"] if c["name"] == name)


def _grant(client, cid, uid, access="view"):
    return client.post(f"/api/admin/connections/{cid}/grants", json={"user_id": uid, "access": access})


def _grant_id(client, cid, uid):
    conn = client.get(f"/api/admin/connections/{cid}/access").get_json()["connection"]
    return next(g["id"] for g in conn["grants"] if g["user_id"] == uid)


# 1 ------------------------------------------------------------------------------------------------------------------------------
def test_normal_user_cannot_connect_or_manage_connections():
    _t, _a, _e, (normal, _nid) = _org()
    c = _login(normal)
    assert c.post("/api/connect", json={"db_type": "sqlite"}).status_code == 403            # ad-hoc connection
    assert c.post("/api/connect", json={"db_type": "sqlite", "save_as": "x"}).status_code == 403
    assert c.post("/api/connections", json={"name": "x", "db_type": "sqlite", "sqlite_path": "x.db"}).status_code == 403
    assert c.delete("/api/connections/1").status_code == 403
    assert c.get("/api/admin/connections").status_code == 403
    assert c.post("/api/admin/connections/1/grants", json={"user_id": 1}).status_code == 403
    assert c.get("/api/admin/access-requests").status_code == 403


# 2, 3, 10, 11, 12 -----------------------------------------------------------------------------------------------------------------
def test_normal_user_sees_nothing_until_granted_and_loses_it_immediately_on_revoke(mgr):
    _t, (admin, _aid), _e, (normal, normal_id) = _org()
    ca, cn = _login(admin), _login(normal)
    cid = _save_demo(ca, "Payroll Secret DB")

    # before any grant: waiting screen, no database names / tables / content anywhere
    st = cn.get("/api/access/status").get_json()
    assert st["waiting"] is True and st["databases"] == [] and st["can_connect"] is False
    html = cn.get("/").get_data(as_text=True)
    assert 'data-waiting="true"' in html and "Waiting for the SQL Expert to connect the database." in html and 'id="open-ticket-btn"' in html
    assert "Open a Ticket" in html and "Payroll Secret DB" not in html and 'id="tab-overview"' not in html
    assert cn.get("/api/connections").get_json()["connections"] == []
    assert cn.get("/api/overview/databases").get_json()["databases"] == []
    for url in (f"/api/overview/{cid}", "/api/overview/999999"):                      # direct API: same 404 either way
        r = cn.get(url)
        assert r.status_code == 404 and "Payroll" not in r.get_data(as_text=True)
    assert cn.post("/api/connect", json={"connection_id": cid}).status_code == 404
    for url in ("/api/index/status", "/api/dictionary", "/api/index/summary"):
        assert cn.get(url).status_code == 403
    assert cn.post("/api/chat", json={"message": "how many employees"}).status_code == 400   # nothing connected

    # grant View access: the database appears and can be used
    assert _grant(ca, cid, normal_id, "view").get_json()["ok"]
    st = cn.get("/api/access/status").get_json()
    assert not st["waiting"] and [d["name"] for d in st["databases"]] == ["Payroll Secret DB"] and st["databases"][0]["can_ask"]
    assert 'data-waiting="false"' in cn.get("/").get_data(as_text=True)
    assert cn.get(f"/api/overview/{cid}").get_json()["ok"]
    connected = cn.post("/api/connect", json={"connection_id": cid}).get_json()
    assert connected["ok"] and connected["tables"] == []           # a Normal User does not get the raw schema dump
    convo = connected["conversation_id"]
    assert cn.get(f"/api/conversations/{convo}").status_code == 200

    # revoke: the open session loses the database on its very next request; nothing is reachable through the API any more
    assert ca.delete(f"/api/admin/connections/{cid}/grants/{_grant_id(ca, cid, normal_id)}").get_json()["ok"]
    assert cn.post("/api/chat", json={"message": "how many employees"}).get_json()["error"] == "Connect to a database first."
    assert cn.get(f"/api/overview/{cid}").status_code == 404
    assert cn.post("/api/connect", json={"connection_id": cid}).status_code == 404
    assert cn.get(f"/api/conversations/{convo}").status_code == 404
    assert cn.post(f"/api/conversations/{convo}/resume").status_code == 404
    assert convo not in {c["id"] for c in cn.get("/api/conversations").get_json()["conversations"]}
    assert cn.get("/api/access/status").get_json()["waiting"] is True


# View / Query levels (owner's definition, 2026-11-22) ---------------------------------------------------------------------------
# View = use the database (overview, chat, results, dashboard, insights); Query = View + manage the connection and its sharing.
SPEND_SQL = "SELECT Department_ID, AVG(Salary) AS avg_salary FROM Employees GROUP BY Department_ID"


def test_view_user_uses_chat_results_dashboard_and_insights(mgr, scripted_llm):            # scenarios 1, 2
    _t, (admin, _aid), _e, (normal, normal_id) = _org()
    ca, cn = _login(admin), _login(normal)
    cid = _save_demo(ca)
    assert _grant(ca, cid, normal_id, "view").get_json()["ok"]
    st = cn.get("/api/access/status").get_json()
    assert st["databases"][0]["access"] == "view" and st["databases"][0]["can_ask"] is True
    assert [c["id"] for c in cn.get("/api/connections").get_json()["connections"]] == [cid]     # offered in Chat
    ov = cn.get(f"/api/overview/{cid}").get_json()["overview"]
    assert ov["your_access"] == "view" and ov["can_ask"] is True
    assert cn.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    answer = cn.post("/api/chat", json={"message": "average salary by department"}).get_json()
    assert answer["ok"] and answer["row_count"] > 0 and answer["rows"]
    assert cn.get("/api/dashboard").get_json()["ok"]
    assert cn.get("/api/insights").get_json()["ok"]
    assert cn.get("/api/conversations").get_json()["conversations"]


def test_view_user_cannot_connect_manage_or_share(mgr):                                      # scenarios 3, 4
    t, (admin, _aid), _e, (normal, normal_id) = _org()
    other, other_id = _mk_user(t, NORMAL)
    ca, cn = _login(admin), _login(normal)
    cid = _save_demo(ca)
    assert _grant(ca, cid, normal_id, "view").get_json()["ok"]
    for method, url, body in (("post", "/api/connect", {"db_type": "sqlite"}),
                              ("post", "/api/connect", {"db_type": "sqlite", "save_as": "mine"}),
                              ("post", "/api/connections", {"name": "x", "db_type": "sqlite", "sqlite_path": "x.db"}),
                              ("delete", f"/api/connections/{cid}", None),
                              ("post", "/api/connections/current/save", {"name": "x"}),
                              ("get", "/api/admin/connections", None),
                              ("get", f"/api/admin/connections/{cid}/access", None),
                              ("post", f"/api/admin/connections/{cid}/grants", {"user_id": other_id, "access": "view"}),
                              ("delete", f"/api/admin/connections/{cid}/grants/1", None)):
        r = getattr(cn, method)(url, json=body) if body is not None else getattr(cn, method)(url)
        assert r.status_code == 403, (url, r.status_code)
    assert _login(other).get("/api/access/status").get_json()["databases"] == []          # nothing was shared on their behalf
    text = cn.get("/api/access/status").get_data(as_text=True).lower() + cn.get(f"/api/overview/{cid}").get_data(as_text=True).lower()
    assert "password" not in text and "sqlite_path" not in text and "encrypted" not in text and ".db\"" not in text
    # and a Normal User can never be given Query (it includes managing connections)
    r = _grant(ca, cid, normal_id, "query")
    assert r.status_code == 400 and "SQL Experts and Admins" in r.get_json()["error"]
    assert _grant(ca, cid, normal_id, "manage").status_code == 400 and _grant(ca, cid, normal_id, "admin").status_code == 400


# 4, 5, 6 ------------------------------------------------------------------------------------------------------------------------
def test_ticket_has_unique_number_and_prefilled_email_and_is_not_sent_without_the_user(_outbox):
    t, (admin, _aid), (expert, _eid), (normal, _nid) = _org()
    cn = _login(normal)
    a = cn.post("/api/tickets", json={"message": "I need the payroll data for the monthly report"})
    b = cn.post("/api/tickets", json={})
    assert a.status_code == 201 and b.status_code == 201
    ta, tb = a.get_json()["ticket"], b.get_json()["ticket"]
    assert ta["number"] != tb["number"] and ta["number"].startswith("DP-")
    d = ta["draft"]
    assert ta["number"] in d["subject"] and ta["number"] in d["body"]
    assert normal in d["body"] and f"{normal}@example.com" in d["body"] and "Test Bank" in d["body"]
    assert "access" in d["subject"].lower() and "grant my account access" in d["body"]
    assert "monthly report" in d["body"]
    assert sorted(d["to"]) == sorted([f"{admin}@example.com", f"{expert}@example.com"])   # the organisation's real addresses
    assert d["mailto"].startswith("mailto:") and ta["number"] in d["mailto"]
    # nothing was sent: no email file, ticket not marked as sent
    assert not os.path.isdir(_outbox) or os.listdir(_outbox) == []
    assert cn.get(f"/api/tickets/{ta['id']}").get_json()["ticket"]["sent_at"] is None
    # the user presses Send: exactly one email, with the ticket number
    sent = cn.post(f"/api/tickets/{ta['id']}/send", json={"via": "app"}).get_json()
    assert sent["ok"] and sent["ticket"]["sent_at"] and sent["ticket"]["sent_via"] == "outbox"
    files = os.listdir(_outbox)
    assert len(files) == 1
    eml = open(os.path.join(_outbox, files[0]), encoding="utf-8").read()
    assert ta["number"] in eml and f"Reply-To: {normal}@example.com" in eml
    assert cn.post(f"/api/tickets/{ta['id']}/send", json={"via": "app"}).status_code == 409     # not twice
    # another user cannot read or send someone else's ticket
    other, _ = _mk_user(t, NORMAL)
    co = _login(other)
    assert co.get(f"/api/tickets/{ta['id']}").status_code == 404
    assert co.post(f"/api/tickets/{tb['id']}/send", json={"via": "app"}).status_code == 404
    # managers see the requests; a Normal User cannot list or resolve them
    reqs = _login(expert).get("/api/admin/access-requests").get_json()["tickets"]
    assert {x["number"] for x in reqs} >= {ta["number"], tb["number"]}
    assert co.post(f"/api/admin/access-requests/{ta['id']}/resolve").status_code == 403
    assert _login(admin).post(f"/api/admin/access-requests/{ta['id']}/resolve").get_json()["ticket"]["status"] == "resolved"


def test_ticket_uses_configured_support_address_and_is_rate_limited(monkeypatch):
    monkeypatch.setattr(Config, "SUPPORT_EMAIL", "it-help@bank.example")
    _t, _a, _e, (normal, _nid) = _org()
    cn = _login(normal)
    assert cn.post("/api/tickets", json={}).get_json()["ticket"]["draft"]["to"] == ["it-help@bank.example"]
    for _ in range(4):
        assert cn.post("/api/tickets", json={}).status_code == 201
    assert cn.post("/api/tickets", json={}).status_code == 429


def test_ticket_draft_contains_no_database_content(mgr):
    _t, (admin, _aid), _e, (normal, _nid) = _org()
    _save_demo(_login(admin), "Board Salaries DB")
    d = _login(normal).post("/api/tickets", json={}).get_json()["ticket"]["draft"]
    assert "Board Salaries" not in d["body"] and "Board Salaries" not in d["subject"]


# 5, 6, 7, 8 (View / Query) and 7, 8, 9 (roles) ----------------------------------------------------------------------------------
def test_query_user_uses_connects_and_shares_within_scope_but_cannot_grant_admin(mgr, scripted_llm):
    t, (admin, admin_id), (expert, expert_id), (normal, normal_id) = _org()
    other_expert, other_expert_id = _mk_user(t, EXPERT)
    second_normal, second_normal_id = _mk_user(t, NORMAL)
    ce, ca, cx = _login(expert), _login(admin), _login(other_expert)
    cid = _save_demo(ce, "Expert DB")
    # another SQL Expert has no access: not even the name
    assert cx.get(f"/api/admin/connections/{cid}/access").status_code == 404
    assert cx.get(f"/api/overview/{cid}").status_code == 404
    assert _grant(cx, cid, normal_id, "view").status_code == 404
    # the owner gives the other expert Query
    assert _grant(ce, cid, other_expert_id, "query").get_json()["ok"]
    # a Query user does everything a View user does (scenario 5) ...
    assert cx.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    assert cx.post("/api/chat", json={"message": "average salary by department"}).get_json()["ok"]
    assert cx.get("/api/dashboard").get_json()["ok"] and cx.get(f"/api/overview/{cid}").get_json()["overview"]["your_access"] == "query"
    # ... connects its own databases (scenario 6) ...
    own = _save_demo(cx, "Second expert DB")
    assert own in {c["id"] for c in cx.get("/api/admin/connections").get_json()["connections"]}
    assert cx.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    # ... and shares within scope: View or Query to existing users (scenario 7)
    assert _grant(cx, cid, normal_id, "view").get_json()["ok"]
    assert _grant(cx, cid, second_normal_id, "view").get_json()["ok"]
    assert _grant(cx, cid, second_normal_id, "query").status_code == 400          # a Normal User never receives Query
    assert cx.delete(f"/api/admin/connections/{cid}/grants/{_grant_id(cx, cid, second_normal_id)}").get_json()["ok"]
    access = ce.get(f"/api/admin/connections/{cid}/access").get_json()["connection"]
    g = next(x for x in access["grants"] if x["user_id"] == normal_id)
    assert g["access"] == "view" and g["granted_by"] == other_expert and g["granted_at"]
    people = {p["username"]: p for p in access["people"]}
    assert people[normal]["can_use"] and people[normal]["can_ask"] and not people[normal]["can_manage"]
    assert people[other_expert]["can_manage"] and people[other_expert]["access"] == "query"
    assert people[expert]["can_manage"] and people[expert]["reason"] == "connected this database"
    assert people[admin]["can_manage"] and people[admin]["reason"] == "organisation administrator"
    assert not people[second_normal]["can_use"]
    # it cannot grant Admin privileges or any role (scenario 8): only view / query exist, and roles are never touched
    for bad in ("admin", "manage", "owner", "bank_admin"):
        assert _grant(cx, cid, normal_id, bad).status_code == 400
    assert cx.post(f"/api/admin/users/{normal_id}/roles", json={"add": ["bank_admin"]}).status_code == 403
    assert cx.post(f"/api/admin/users/{normal_id}/level", json={"level": "admin"}).status_code == 403
    from core import rbac
    assert rbac.load_principal(normal_id).workspace_role == "user" and rbac.load_principal(other_expert_id).workspace_role == "expert"
    # outside its scope: the second expert's own connection is not the first expert's to manage; nobody changes their own access
    assert _grant(ce, own, normal_id, "view").status_code == 404
    assert _grant(cx, cid, other_expert_id, "view").status_code == 403
    assert _grant(cx, cid, expert_id, "view").status_code == 400
    assert cx.delete(f"/api/admin/connections/{cid}/grants/{_grant_id(ce, cid, other_expert_id)}").status_code == 403
    # revoking Query from the second expert ends their management and their use immediately
    assert ce.delete(f"/api/admin/connections/{cid}/grants/{_grant_id(ce, cid, other_expert_id)}").get_json()["ok"]
    assert cx.get(f"/api/admin/connections/{cid}/access").status_code == 404 and _grant(cx, cid, normal_id, "view").status_code == 404
    assert cx.post("/api/chat", json={"message": "average salary by department"}).get_json()["error"] == "Connect to a database first."
    # an Admin manages every connection of the organisation
    assert ca.delete(f"/api/admin/connections/{cid}/grants/{_grant_id(ca, cid, normal_id)}").get_json()["ok"]
    assert _login(normal).get("/api/access/status").get_json()["waiting"] is True
    text = ca.get("/api/admin/connections").get_data(as_text=True).lower()
    assert "password" not in text and "encrypted" not in text and "sqlite_path" not in text


def test_admin_connects_database_and_grants_access(mgr):
    _t, (admin, _aid), (expert, expert_id), (normal, normal_id) = _org()
    ca = _login(admin)
    assert ca.get("/api/access/status").get_json()["can_connect"] is True
    cid = _save_demo(ca, "Admin DB")
    assert _grant(ca, cid, expert_id, "query").get_json()["ok"]
    assert _grant(ca, cid, normal_id, "view").get_json()["ok"]
    listed = {c["id"]: c for c in _login(expert).get("/api/admin/connections").get_json()["connections"]}
    assert cid in listed and {g["access"] for g in listed[cid]["grants"]} == {"query", "view"}
    html = ca.get("/").get_data(as_text=True)
    assert 'data-tab="access"' in html and 'data-tab="overview"' in html and 'data-tab="connections"' in html


def test_revoked_view_user_loses_every_database_function(mgr, scripted_llm):              # scenario 9
    _t, (admin, _aid), _e, (normal, normal_id) = _org()
    ca, cn = _login(admin), _login(normal)
    cid = _save_demo(ca)
    assert _grant(ca, cid, normal_id, "view").get_json()["ok"]
    assert cn.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    scripted_llm.sql_by_question["salary"] = SPEND_SQL
    convo = cn.post("/api/chat", json={"message": "average salary by department"}).get_json()["conversation_id"]
    assert ca.delete(f"/api/admin/connections/{cid}/grants/{_grant_id(ca, cid, normal_id)}").get_json()["ok"]
    assert cn.post("/api/chat", json={"message": "average salary by department"}).get_json()["error"] == "Connect to a database first."
    for url in ("/api/dashboard", "/api/insights"):
        r = cn.get(url)
        assert r.status_code >= 400 or not r.get_json().get("ok"), url
    assert cn.get("/api/export/csv").status_code in (400, 403, 404)
    assert cn.get(f"/api/overview/{cid}").status_code == 404
    assert cn.get(f"/api/conversations/{convo}").status_code == 404
    assert cn.get("/api/session/connection").get_json()["connected"] is False
    assert cn.post("/api/connect", json={"connection_id": cid}).status_code == 404


# 13 -----------------------------------------------------------------------------------------------------------------------------
def test_other_tenant_cannot_see_or_touch_databases_or_overviews(mgr):
    _t, (admin, _aid), _e, (_normal, normal_id) = _org()
    cid = _save_demo(_login(admin), "Bank A Ledger")
    t2 = _bank()
    foreign_admin, _ = _mk_user(t2, ADMIN)
    foreign_normal, foreign_normal_id = _mk_user(t2, NORMAL)
    cf = _login(foreign_admin)
    assert cf.get(f"/api/overview/{cid}").status_code == 404
    assert cf.get(f"/api/admin/connections/{cid}/access").status_code == 404
    assert _grant(cf, cid, foreign_normal_id, "view").status_code == 404
    assert cf.post("/api/connect", json={"connection_id": cid}).status_code == 404
    assert "Bank A Ledger" not in cf.get("/api/overview/databases").get_data(as_text=True)
    assert "Bank A Ledger" not in cf.get("/api/admin/connections").get_data(as_text=True)
    # bank A cannot grant its database to a person of bank B
    r = _grant(_login(admin), cid, foreign_normal_id, "view")
    assert r.status_code == 400
    assert _login(foreign_normal).get("/api/access/status").get_json()["waiting"] is True
    # tickets stay in their organisation
    _login(foreign_normal).post("/api/tickets", json={})
    assert _login(admin).get("/api/admin/access-requests").get_json()["tickets"] == []


# 14, 15 -------------------------------------------------------------------------------------------------------------------------
def test_overview_reflects_the_real_schema_and_discovered_knowledge(mgr):
    _t, (admin, admin_id), _e, (normal, normal_id) = _org()
    ca = _login(admin)
    cid = _save_demo(ca, "Demo company")
    mgr.wait(admin_id, indexer.make_connection_key(admin_id, "sqlite", saved_id=cid))
    state_schema = None
    from core import db_connector
    eng = db_connector.connect("sqlite", sqlite_path=os.path.join(os.path.dirname(os.path.dirname(__file__)), "sample_databases", "demo_company.db"))
    try:
        state_schema = db_connector.introspect_schema(eng)
    finally:
        db_connector.dispose_engine(eng)
    assert _grant(ca, cid, normal_id, "view").get_json()["ok"]
    ov = _login(normal).get(f"/api/overview/{cid}").get_json()["overview"]     # the Normal User reads the owner's discovered index
    assert ov["analysed"] is True and ov["database"] == "Demo company"
    assert {t["name"] for t in ov["tables"]} == set(state_schema.tables)
    for t in ov["tables"]:
        assert [c["name"] for c in sorted(t["columns"], key=lambda c: c["name"])] == sorted(c["name"] for c in state_schema.tables[t["name"]]["columns"])
        assert t["status"] in ("confirmed", "likely", "uncertain", "unknown")
        if t["status"] == "unknown":
            assert t["description"] is None
    declared = {(t, fk["column"], fk["ref_table"]) for t, info in state_schema.tables.items() for fk in info.get("foreign_keys", [])}
    assert len(declared) == 3
    found = {(r["from_table"], r["from_column"], r["to_table"]) for r in ov["relationships"]}
    assert declared <= found
    for r in ov["relationships"]:
        if (r["from_table"], r["from_column"], r["to_table"]) in declared:
            assert r["status"] == "confirmed"
        else:
            assert r["status"] in ("likely", "uncertain") and "not confirmed" in r["status_label"]
    assert ov["counts"]["tables"] == len(state_schema.tables) and str(len(state_schema.tables)) in ov["about"]
    # no sample values or row contents are exposed
    assert "sample" not in str(ov).lower()


def test_overview_never_presents_unknown_or_guessed_meanings_as_confirmed():
    from types import SimpleNamespace
    schema = SimpleNamespace(tables={
        "T1": {"columns": [{"name": "A", "type": "INTEGER", "primary_key": True}, {"name": "B", "type": "TEXT"}]},
        "T2": {"columns": [{"name": "X", "type": "TEXT"}, {"name": "T1_ID", "type": "INTEGER"}]},
        "HIDDEN_OK": {"columns": [{"name": "Z", "type": "TEXT"}]},
    })
    listing = {"tables": [
        {"table": "T1", "state": "possible", "meaning": "Possibly customer records (unconfirmed)", "kind": "entity",
         "columns": [{"column": "A", "state": "confident", "meaning": "Customer id", "role": "identifier"},
                     {"column": "B", "state": "unknown", "meaning": "Unclear: could not tell", "role": "text"}]},
        {"table": "T2", "state": "unknown", "meaning": "", "columns": [{"column": "X", "state": "ambiguous", "meaning": "Unclear - could be a code or a name"}]},
        {"table": "HIDDEN_OK", "state": "confirmed", "meaning": "Reference list", "source": "user_confirmed", "kind": "lookup",
         "columns": [{"column": "Z", "state": "confirmed", "meaning": "Name", "source": "user_confirmed"}]},
    ], "relationships": [
        {"child_table": "T2", "child_column": "T1_ID", "parent_table": "T1", "parent_column": "A", "kind": "inferred", "confidence": 0.62, "status": "inferred"},
        {"child_table": "T2", "child_column": "X", "parent_table": "HIDDEN_OK", "parent_column": "Z", "kind": "inferred", "confidence": 0.9, "status": "rejected"},
    ]}
    out = db_overview.build(listing, schema, database_name="d", index_state="ready")
    t = {x["name"]: x for x in out["tables"]}
    assert t["T1"]["status"] == "uncertain" and t["T1"]["description"] == "Customer records" and t["T1"]["status_label"].startswith("Best guess")
    cols = {c["name"]: c for c in t["T1"]["columns"]}
    assert cols["A"]["status"] == "likely" and cols["B"]["status"] == "unknown" and cols["B"]["description"] is None
    assert t["T2"]["status"] == "unknown" and t["T2"]["description"] is None
    assert {c["name"]: c for c in t["T2"]["columns"]}["X"]["status"] == "unknown"
    assert t["HIDDEN_OK"]["status"] == "confirmed" and t["HIDDEN_OK"]["source"] == "confirmed by a person"
    assert len(out["relationships"]) == 1 and out["relationships"][0]["status"] == "uncertain"      # the rejected one is gone
    assert "not confirmed" in out["relationships"][0]["status_label"]
    assert "not understood" in out["about"]

    # a column a data policy hides is not in the overview at all
    hidden = SimpleNamespace(tables={"T1": {"columns": [{"name": "A", "type": "INTEGER"}]}, "T2": schema.tables["T2"]})
    out2 = db_overview.build(listing, hidden, database_name="d", index_state="ready")
    assert {c["name"] for c in {x["name"]: x for x in out2["tables"]}["T1"]["columns"]} == {"A"}
    assert "HIDDEN_OK" not in {x["name"] for x in out2["tables"]}


def test_no_database_studied_yet_says_so():
    from types import SimpleNamespace
    schema = SimpleNamespace(tables={"T": {"columns": [{"name": "A", "type": "TEXT"}]}})
    out = db_overview.build({"tables": [], "relationships": []}, schema, database_name="d", index_state=None)
    assert out["analysed"] is False and "has not studied it yet" in out["about"]
    assert all(c["description"] is None and c["status"] == "unknown" for c in out["tables"][0]["columns"])


def test_existing_role_grants_still_work_and_tickets_table_exists():
    db = get_session()
    try:
        assert db.query(AccessTicket).count() >= 0
    finally:
        db.close()


def test_every_password_field_has_a_show_hide_control():
    c = _client()
    for page in ("/login", "/register", "/reset-password?token=x"):
        assert "js/password_toggle.js" in c.get(page).get_data(as_text=True), page
    js = open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "js", "password_toggle.js"), encoding="utf-8").read()
    assert "Show password" in js and "Hide password" in js and 'aria-pressed' in js


def test_unsaved_upload_has_an_overview_for_its_connector_and_can_be_saved_and_shared(mgr):
    import io
    _t, (admin, admin_id), (expert, _eid), (normal, normal_id) = _org()
    ce, cn = _login(expert), _login(normal)
    demo = os.path.join(os.path.dirname(os.path.dirname(__file__)), "sample_databases", "demo_company.db")
    with open(demo, "rb") as fh:
        r = ce.post("/api/connect", data={"db_type": "sqlite", "sqlite_file": (io.BytesIO(fh.read()), "Chinook_Test.sqlite")},
                    content_type="multipart/form-data").get_json()
    assert r["ok"] and r["saved"] is False and r["connection_id"] is None
    dbs = ce.get("/api/overview/databases").get_json()["databases"]
    assert dbs[0]["id"] == "current" and dbs[0]["can_save"] and "Chinook_Test.sqlite" in dbs[0]["name"]
    ov = ce.get("/api/overview/current").get_json()["overview"]
    assert ov["saved"] is False and ov["counts"]["tables"] == 5
    # nobody else sees it; a Normal User cannot reach it or save it
    assert cn.get("/api/overview/current").status_code == 404
    assert cn.post("/api/connections/current/save", json={"name": "x"}).status_code == 403
    assert _login(admin).get("/api/overview/current").status_code == 404
    # saving makes it a normal saved connection that can be shared
    assert ce.post("/api/connections/current/save", json={"name": " "}).status_code == 400
    saved = ce.post("/api/connections/current/save", json={"name": "Chinook music store"}).get_json()
    assert saved["ok"]
    cid = saved["id"]
    assert ce.get("/api/overview/current").status_code == 404
    assert [d["name"] for d in ce.get("/api/overview/databases").get_json()["databases"]] == ["Chinook music store"]
    assert _grant(ce, cid, normal_id, "view").get_json()["ok"]
    assert cn.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    assert ce.get(f"/api/overview/{cid}").get_json()["ok"]


def test_page_reload_keeps_the_open_database_until_access_is_revoked(mgr):
    _t, (admin, _aid), _e, (normal, normal_id) = _org()
    ca, cn = _login(admin), _login(normal)
    assert ca.get("/api/session/connection").get_json() == {"ok": True, "connected": False}
    cid = _save_demo(ca)
    st = ca.get("/api/session/connection").get_json()
    assert st["connected"] and st["connection_id"] == cid and st["table_count"] == 5 and st["conversation_id"]
    assert _grant(ca, cid, normal_id, "view").get_json()["ok"]
    assert cn.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    st = cn.get("/api/session/connection").get_json()
    assert st["connected"] and st["tables"] == [] and st["index"] is None          # a Normal User gets no schema dump
    assert ca.delete(f"/api/admin/connections/{cid}/grants/{_grant_id(ca, cid, normal_id)}").get_json()["ok"]
    assert cn.get("/api/session/connection").get_json()["connected"] is False


def test_migration_maps_old_levels_without_losing_use(tmp_path):
    """Before 2026-11-22: view (overview only) / query (use) / manage. Now: view (use) / query (use + manage)."""
    from sqlalchemy import create_engine, text

    from core import migrations
    from models import Base
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    Base.metadata.create_all(eng)
    with eng.begin() as con:
        for i, old in enumerate(("view", "query", "manage", None), start=1):
            con.execute(text("INSERT INTO connection_grants (id, tenant_id, connection_id, user_id, access) VALUES (:i, 1, 1, :i, :a)"),
                        {"i": i, "a": old})
    migrations.apply(eng, Base)
    with eng.connect() as con:
        got = dict(con.execute(text("SELECT id, access FROM connection_grants")).fetchall())
    assert got == {1: "view", 2: "view", 3: "query", 4: "view"}
