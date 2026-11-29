"""Shared index per saved connection (multi-user deployment, phase 3, 2026-11-29).

A saved connection has ONE index, stored under its owner's id and read by everyone allowed to use the connection:
- a grant (and the member's Connect or question) never builds a second index or starts an indexing job;
- several authorised members reuse the same index; a backend restart does not rebuild it; a revoke does not delete it;
- every reader sees the shared index only through their own data-protection filter: tables and columns denied to their role
  never reach them (retrieval, the prompt sent to the model, definitions), while the owner still has them;
- people without a grant cannot use the connection or its index at all, and readers cannot change the shared index.
Everything goes through the real Flask app, the real RBAC and the real data-protection code (scripted model)."""
import pytest

import app as app_module
from config import Config
from core import data_protection, rbac
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore
from models import DataPolicy, Role, SavedConnection, get_session
from tests.test_app_e2e import mgr  # noqa: F401 - fixture
from tests.test_tenancy_security import _bank, _login, _mk_user

COUNT_SQL = ("SELECT d.Department_Name, COUNT(*) AS headcount FROM Employees e JOIN Departments d "
             "ON d.Department_ID = e.Department_ID GROUP BY d.Department_Name")


@pytest.fixture(autouse=True)
def _quiet_mail(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "PASSWORD_RESET_DELIVERY", "outbox")
    monkeypatch.setattr(Config, "PASSWORD_RESET_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(Config, "SUPPORT_EMAIL", "")


def _org():
    t = _bank()
    admin = _mk_user(t, ["bank_admin", "data_analyst"])
    m1 = _mk_user(t, ["business_user"])
    m2 = _mk_user(t, ["business_user"])
    outsider = _mk_user(t, ["business_user"])
    return t, admin, m1, m2, outsider


def _save_and_index(client, mgr, owner_id, name):
    body = client.post("/api/connect", json={"db_type": "sqlite", "save_as": name}).get_json()
    assert body["ok"], body
    cid = next(c["id"] for c in client.get("/api/connections").get_json()["connections"] if c["name"] == name)
    key = f"saved:{cid}"
    assert client.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    mgr.wait(owner_id, key)
    row = mgr.store.get_index(owner_id, key)
    assert row and row["status"] == "ready", row
    return cid, key, row


def _grant(admin_client, cid, uid, access="view"):
    r = admin_client.post(f"/api/admin/connections/{cid}/grants", json={"user_id": uid, "access": access})
    assert r.status_code in (200, 201) and r.get_json()["ok"], r.get_json()


def _index_rows(store, key):
    with store._connect() as conn:  # noqa: SLF001 - test inspection of the real store
        return [tuple(r) for r in conn.execute("SELECT user_id, status, doc_count FROM vs_indexes WHERE connection_key=?", (key,))]


def _running(mgr, key):
    return [k for k, j in mgr._threads.items() if k[1] == key and j.is_alive()]  # noqa: SLF001


def test_members_reuse_the_owners_index_without_indexing(mgr, scripted_llm):
    _t, (admin, aid), (m1, m1id), (m2, m2id), _o = _org()
    ca = _login(admin)
    cid, key, row = _save_and_index(ca, mgr, aid, "Shared HR")
    before = _index_rows(mgr.store, key)
    assert before == [(aid, "ready", row["doc_count"])]

    _grant(ca, cid, m1id)
    _grant(ca, cid, m2id)
    scripted_llm.sql_by_question["department"] = COUNT_SQL
    for name, uid in ((m1, m1id), (m2, m2id)):
        c = _login(name)
        body = c.post("/api/connect", json={"connection_id": cid}).get_json()
        assert body["ok"], body
        assert mgr.status(mgr.index_owner(uid, key), key)["state"] == "ready"   # the shared index, ready at once
        assert mgr.store.get_index(uid, key) is None                    # no second index for the member
        assert not _running(mgr, key)                                   # and no indexing job
        r = c.post("/api/chat", json={"message": "How many employees are in each department?"})
        ans = r.get_json()
        assert r.status_code == 200 and ans["ok"], ans
        assert ans["rag"]["used"] and "Employees" in ans["rag"]["tables"]   # retrieval came from the shared index
    assert _index_rows(mgr.store, key) == before                         # still exactly one index, untouched


def test_restricted_tables_and_columns_never_reach_a_member_through_the_shared_index(mgr, scripted_llm):
    t, (admin, aid), (m1, m1id), _m2, _o = _org()
    ca = _login(admin)
    cid, key, row = _save_and_index(ca, mgr, aid, "Shared HR restricted")
    db = get_session()
    try:
        role_id = db.query(Role).filter_by(tenant_id=t, name="business_user").first().id
    finally:
        db.close()
    assert ca.post("/api/admin/policies", json={"table": "Customers", "action": "deny", "role_id": role_id,
                                                "connection_id": cid}).get_json()["ok"]
    assert ca.post("/api/admin/policies", json={"table": "Employees", "column": "Salary", "action": "deny", "role_id": role_id,
                                                "connection_id": cid}).get_json()["ok"]
    _grant(ca, cid, m1id)

    # the shared index itself holds both (the owner sees them) ...
    owner_docs = mgr.store.get_docs(aid, row["id"])
    assert any(d["table_name"] == "Customers" for d in owner_docs)
    assert any(d["table_name"] == "Employees" and (d.get("column_name") or "").lower() == "salary" for d in owner_docs)

    # ... but the member's view of it (the filter the pipeline applies) has neither
    db = get_session()
    try:
        policies = db.query(DataPolicy).filter_by(tenant_id=t).all()
        db.expunge_all()
    finally:
        db.close()
    member = rbac.load_principal(m1id)
    c1 = _login(m1)
    assert c1.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    from core import session_store
    state = next(s for s in session_store._sessions.values() if s.user_id == m1id and s.connection_key == key)  # noqa: SLF001
    ctx = data_protection.ProtectionContext(member, policies, state.schema, {})
    member_docs = ctx.wrap_store(mgr.store).get_docs(aid, row["id"])
    assert member_docs and not [d for d in member_docs if d["table_name"] == "Customers"]
    assert not [d for d in member_docs if (d.get("column_name") or "").lower() == "salary" or "salary" in d["object_key"].lower()]

    # end to end: the prompt sent to the model for the member's question contains neither
    scripted_llm.sql_by_question["department"] = COUNT_SQL
    r = c1.post("/api/chat", json={"message": "How many employees are in each department?"})
    assert r.status_code == 200 and r.get_json()["ok"], r.get_json()
    prompts = "\n".join(p for p in scripted_llm.prompts if "Retrieved database context" in p)
    assert "TABLE Employees" in prompts
    assert "Customers" not in prompts and "Salary" not in prompts


def test_people_without_a_grant_cannot_use_the_connection_or_its_index(mgr):
    _t, (admin, aid), _m1, _m2, (outsider, oid) = _org()
    ca = _login(admin)
    cid, key, _row = _save_and_index(ca, mgr, aid, "Private HR")
    co = _login(outsider)
    assert co.post("/api/connect", json={"connection_id": cid}).status_code == 404       # the same answer as a non-existent id
    assert co.get("/api/connections").get_json()["connections"] == []
    for url in ("/api/index/status", "/api/index/summary", "/api/index/definitions", "/api/dictionary"):
        assert co.get(url).status_code in (400, 403, 404)
    assert mgr.store.get_index(oid, key) is None
    # another organisation's user resolves to the same owner id, but can never open the connection
    t2 = _bank()
    stranger, sid = _mk_user(t2, ["bank_admin", "data_analyst"])
    cs = _login(stranger)
    assert cs.post("/api/connect", json={"connection_id": cid}).status_code == 404
    assert mgr.store.get_index(sid, key) is None


def test_readers_cannot_change_the_shared_index(mgr):
    _t, (admin, aid), (m1, m1id), _m2, _o = _org()
    ca = _login(admin)
    cid, key, row = _save_and_index(ca, mgr, aid, "Shared HR defs")
    assert ca.post("/api/index/definitions", json={"object": "table:Employees", "definition": "Owner's staff definition"}).get_json()["ok"]
    mgr.wait(aid, key)
    _grant(ca, cid, m1id)
    c1 = _login(m1)
    assert c1.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    for method in ("post", "delete"):
        r = getattr(c1, method)("/api/index/definitions", json={"object": "table:Employees", "definition": "member edit"})
        assert r.status_code == 403
    assert c1.post("/api/index/refresh", json={"force": True}).status_code == 403        # index:manage only
    defs = mgr.store.list_definitions(aid, key)
    assert "Owner's staff definition" in str(defs) and "member edit" not in str(defs)
    assert not _running(mgr, key) and mgr.store.get_index(m1id, key) is None


def test_revoking_access_keeps_the_shared_index(mgr):
    _t, (admin, aid), (m1, m1id), _m2, _o = _org()
    ca = _login(admin)
    cid, key, row = _save_and_index(ca, mgr, aid, "Shared HR revoke")
    _grant(ca, cid, m1id)
    c1 = _login(m1)
    assert c1.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    conn = ca.get(f"/api/admin/connections/{cid}/access").get_json()["connection"]
    gid = next(g["id"] for g in conn["grants"] if g["user_id"] == m1id)
    assert ca.delete(f"/api/admin/connections/{cid}/grants/{gid}").get_json()["ok"]
    assert c1.post("/api/chat", json={"message": "How many employees?"}).status_code in (400, 403, 404)   # closed at once
    after = mgr.store.get_index(aid, key)
    assert after["status"] == "ready" and after["doc_count"] == row["doc_count"] and after["id"] == row["id"]


def test_a_backend_restart_does_not_rebuild_the_shared_index(mgr, tmp_path):
    _t, (admin, aid), (m1, m1id), _m2, _o = _org()
    ca = _login(admin)
    cid, key, row = _save_and_index(ca, mgr, aid, "Shared HR restart")
    _grant(ca, cid, m1id)
    restarted = indexer.IndexManager(VectorStore(mgr.store.path), provider_factory=embeddings.local_provider,
                                     llm_enabled=lambda: False)
    indexer.set_manager(restarted)
    try:
        c1 = _login(m1)
        body = c1.post("/api/connect", json={"connection_id": cid}).get_json()
        assert body["ok"], body
        assert restarted.status(restarted.index_owner(m1id, key), key)["state"] == "ready"
        assert not _running(restarted, key)
        again = restarted.store.get_index(aid, key)
        assert (again["id"], again["updated_at"], again["doc_count"]) == (row["id"], row["updated_at"], row["doc_count"])
    finally:
        indexer.set_manager(mgr)


def test_a_member_never_starts_indexing_of_a_connection_its_owner_has_not_prepared(mgr, scripted_llm):
    t, (admin, aid), (m1, m1id), _m2, _o = _org()
    db = get_session()
    try:
        conn = SavedConnection(user_id=aid, tenant_id=t, visibility="private", name="Never opened", db_type="sqlite",
                               sqlite_path=app_module.os.path.join(app_module.SAMPLE_DIR, "demo_company.db"))
        db.add(conn)
        db.commit()
        cid = conn.id
    finally:
        db.close()
    _grant(_login(admin), cid, m1id)
    c1 = _login(m1)
    body = c1.post("/api/connect", json={"connection_id": cid}).get_json()
    assert body["ok"], body
    key = f"saved:{cid}"
    assert _index_rows(mgr.store, key) == [] and not _running(mgr, key)          # connecting started nothing
    scripted_llm.sql_by_question["department"] = COUNT_SQL
    ans = c1.post("/api/chat", json={"message": "How many employees are in each department?"}).get_json()
    assert ans.get("ok") and not ans["rag"].get("used")    # answered without retrieval (visible schema only, policies apply)
    assert _index_rows(mgr.store, key) == [] and not _running(mgr, key)          # nor did asking


def test_ad_hoc_connections_keep_personal_indexes(mgr):
    from tests.test_app_e2e import _client, _connect_demo, _register, _uid
    c = _client()
    uid = _uid(_register(c))
    _body, key = _connect_demo(c, mgr, uid)
    assert key.startswith("adhoc:") and mgr.index_owner(uid, key) == uid and mgr.store.get_index(uid, key)


def test_a_personal_confirmation_on_a_shared_database_stays_personal(mgr):
    t, (admin, aid), _m1, _m2, _o = _org()
    analyst_a, a_id = _mk_user(t, ["data_analyst", "data_engineer"])      # may review meanings, may not manage indexes
    analyst_b, b_id = _mk_user(t, ["data_analyst", "data_engineer"])
    ca = _login(admin)
    cid, key, row = _save_and_index(ca, mgr, aid, "Shared HR meanings")
    _grant(ca, cid, a_id)
    _grant(ca, cid, b_id)
    cA, cB = _login(analyst_a), _login(analyst_b)
    assert cA.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    assert cB.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    r = cA.post("/api/dictionary/confirm", json={"object": "table:Products", "meaning": "A's private catalogue meaning", "scope": "user"})
    assert r.status_code == 200 and r.get_json()["ok"], r.get_json()
    card = lambda c: next(x for x in c.get("/api/dictionary").get_json()["tables"] if x["table"] == "Products")  # noqa: E731
    assert card(cA)["meaning"] == "A's private catalogue meaning" and card(cA)["state"] == "confirmed"    # A sees it
    assert card(cB)["meaning"] != "A's private catalogue meaning" and not card(cB)["confirmed"]          # B does not
    docs = mgr.store.get_docs(aid, row["id"], doc_type="table")
    assert not [d for d in docs if "A's private" in d["text"]]                                            # not in the shared index
    after = mgr.store.get_index(aid, key)
    assert (after["id"], after["doc_count"]) == (row["id"], row["doc_count"]) and not _running(mgr, key)  # and no rebuild
