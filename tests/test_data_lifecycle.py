"""Deleting a connection or a tenant removes all derived data; other tenants are untouched; audit remains verifiable."""
import os
import shutil
import time
import uuid

import pytest

from core import approvals, audit, feedback, rbac
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore
from models import AppUser, Conversation, Message, SavedConnection, Tenant, get_session
from tests.test_tenancy_security import _bank, _login, _mk_user

DEMO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sample_databases", "demo_company.db")


@pytest.fixture()
def mgr(tmp_path, monkeypatch):
    m = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    indexer.set_manager(m)
    s = approvals.ApprovalService(str(tmp_path / "appr.db"))
    monkeypatch.setattr(approvals, "get_service", lambda: s)
    yield m
    indexer.set_manager(None)


def _upload_copy():
    d = os.environ["DATAPILOT_UPLOAD_DIR"]
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"{uuid.uuid4().hex}_demo.db")
    shutil.copy(DEMO, p)
    return p


def _seed(t, users, mgr):
    from core import db_connector
    path = _upload_copy()
    db = get_session()
    try:
        c = SavedConnection(user_id=users[0], tenant_id=t, name="c", db_type="sqlite", sqlite_path=path, visibility="tenant", encrypted_password="")
        db.add(c)
        db.commit()
        cid = c.id
        conv = Conversation(user_id=users[0], connection_id=cid)
        db.add(conv)
        db.commit()
        db.add(Message(conversation_id=conv.id, role="user", content="q"))
        db.commit()
    finally:
        db.close()
    key = f"saved:{cid}"
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    for u in users:
        mgr.ensure(u, key, engine, schema, label="sqlite:c", db_type="sqlite", wait=True)
    db_connector.dispose_engine(engine)
    fs = feedback.get_store()
    fs.add_memory(users[0], key, kind="terminology", subject="salary", payload={"text": "gross monthly salary"})
    fs.add_memory(-t, f"db:{t}:{cid}", kind="terminology", subject="dept", payload={"text": "department"})
    fs.add_memory(-t, f"tenant:{t}", kind="terminology", subject="hc", payload={"text": "headcount"})
    approvals.get_service().propose(rbac.load_principal(users[0]), feedback_record=None, kind="terminology", subject="bal",
                                    payload={"text": "bal means ledger balance of the account"}, scope="database", connection_key=key, connection_id=cid)
    return cid, key, path


def _indexes(mgr):
    import sqlite3
    con = sqlite3.connect(mgr.store.path)
    try:
        return {(u, k) for u, k in con.execute("SELECT user_id, connection_key FROM vs_indexes")}
    finally:
        con.close()


def test_deleting_a_connection_removes_every_derived_artefact(mgr):
    t, other = _bank(), _bank()
    owner, oid = _mk_user(t, ["bank_admin", "data_steward"])
    _, u2 = _mk_user(t, ["data_analyst"])
    _, ou = _mk_user(other, ["data_analyst"])
    cid, key, path = _seed(t, [oid, u2], mgr)
    ocid, okey, opath = _seed(other, [ou], mgr)
    assert {(oid, key), (u2, key), (ou, okey)} <= _indexes(mgr)
    r = _login(owner).delete(f"/api/connections/{cid}")
    assert r.status_code == 200, r.get_json()
    removed = r.get_json()["removed"]
    assert removed["vector_indexes"] == 2 and removed["uploaded_file_removed"] and removed["conversations"] == 1
    assert not os.path.exists(path) and os.path.exists(opath)
    assert not {(oid, key), (u2, key)} & _indexes(mgr) and (ou, okey) in _indexes(mgr)
    fs = feedback.get_store()
    assert fs.list_memory(oid, key) == [] and fs.list_memory(-t, f"db:{t}:{cid}") == []
    assert len(fs.list_memory(-t, f"tenant:{t}")) == 1
    assert len(fs.list_memory(-other, f"db:{other}:{ocid}")) == 1
    assert approvals.get_service().list(rbac.load_principal(u2)) == []
    db = get_session()
    try:
        assert db.query(Conversation).filter_by(connection_id=cid).count() == 0
    finally:
        db.close()


def test_tenant_deletion_requires_suspension_platform_admin_and_spares_other_tenants(mgr):
    from tests.test_tenancy_security import _client
    t, other = _bank(), _bank()
    _, a = _mk_user(t, ["data_analyst"])
    _, b = _mk_user(other, ["data_analyst"])
    cid, key, path = _seed(t, [a], mgr)
    ocid, okey, opath = _seed(other, [b], mgr)
    admin, _ = _mk_user(t, ["bank_admin"])
    assert _login(admin).delete(f"/api/admin/tenants/{t}").status_code == 403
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
    plat = _client()
    plat.post("/api/auth/login", json={"identifier": pu.username, "password": "password123"})
    assert plat.delete(f"/api/admin/tenants/{t}").status_code == 409
    assert plat.post(f"/api/admin/tenants/{t}/status", json={"status": "suspended"}).status_code == 200
    r = plat.delete(f"/api/admin/tenants/{t}")
    assert r.status_code == 200, r.get_json()
    out = r.get_json()["removed"]
    assert out["users"] == 2 and out["connections"] == 1 and out["vector_indexes"] >= 1 and out["learning_items"] >= 3
    db = get_session()
    try:
        assert db.query(AppUser).filter_by(tenant_id=t).count() == 0
        assert db.get(Tenant, t).status == "deleted"
        assert db.query(AppUser).filter_by(id=b).count() == 1
    finally:
        db.close()
    assert not os.path.exists(path) and os.path.exists(opath)
    assert (b, okey) in _indexes(mgr) and not any(k == key for _, k in _indexes(mgr))
    assert feedback.get_store().list_memory(-t, f"tenant:{t}") == []
    assert len(feedback.get_store().list_memory(-other, f"tenant:{other}")) == 1
    assert audit.verify(all_tenants=True)["ok"]


def test_temp_upload_and_orphan_index_sweeps(mgr):
    from core import data_lifecycle
    p = _upload_copy()
    old = time.time() - 48 * 3600
    os.utime(p, (old, old))
    t = _bank()
    _, a = _mk_user(t, ["data_analyst"])
    cid, key, kept = _seed(t, [a], mgr)
    os.utime(kept, (old, old))
    assert data_lifecycle.purge_temp_uploads(24) >= 1
    assert not os.path.exists(p) and os.path.exists(kept)
    db = get_session()
    try:
        db.query(SavedConnection).filter_by(id=cid).delete()
        db.commit()
    finally:
        db.close()
    assert data_lifecycle.sweep_orphan_indexes() >= 1
    assert not any(k == key for _, k in _indexes(mgr))
