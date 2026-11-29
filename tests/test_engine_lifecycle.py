"""Engine / file-handle lifecycle. Handle checks use psutil (works on Windows, macOS and Linux) so the tests verify
the real condition behind WinError 32, not just that dispose() was called."""
import glob
import os
import shutil
import threading
import time
import uuid

import pytest
from sqlalchemy import create_engine

import app as app_module
from core import db_connector, session_store
from core.rag import embeddings, indexer, profiler
from core.rag.vector_store import VectorStore
from models import AppUser, get_session

DEMO = os.path.join(app_module.SAMPLE_DIR, "demo_company.db")


def open_handles(path):
    psutil = pytest.importorskip("psutil")
    real = os.path.realpath(path)
    return sum(1 for f in psutil.Process().open_files() if os.path.realpath(f.path) == real)


def make_db(tmp_path, name=None):
    path = str(tmp_path / (name or f"{uuid.uuid4().hex[:8]}.db"))
    shutil.copy(DEMO, path)
    return path


def pooled_engine(path):
    engine = create_engine(f"sqlite:///{path}", pool_pre_ping=True)
    with engine.connect() as conn:
        conn.exec_driver_sql("select 1").fetchall()
    return engine


@pytest.fixture()
def mgr(tmp_path):
    m = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    indexer.set_manager(m)
    yield m
    indexer.set_manager(None)


@pytest.fixture(params=["nullpool", "queuepool"])
def pooling(request, monkeypatch):
    if request.param == "queuepool":
        real = db_connector.connect

        def pooled(db_type, **kw):
            if db_type != "sqlite":
                return real(db_type, **kw)
            return pooled_engine(kw["sqlite_path"])

        monkeypatch.setattr(db_connector, "connect", pooled)
    return request.param


def new_client():
    app_module.app.config["TESTING"] = True
    c = app_module.app.test_client()
    name = f"lc_{uuid.uuid4().hex[:8]}"
    assert c.post("/api/auth/register", json={"username": name, "email": f"{name}@example.com", "password": "password123"}).get_json()["ok"]
    db = get_session()
    uid = db.query(AppUser).filter_by(username=name).first().id
    db.close()
    return c, uid


def sid_of(client):
    with client.session_transaction() as s:
        return s.setdefault("sid", str(uuid.uuid4()))


def save_and_connect(client, uid, mgr, tmp=None):
    path = os.path.join(app_module.UPLOAD_DIR, f"lc_{uuid.uuid4().hex[:8]}.db")
    shutil.copy(DEMO, path)
    cid = client.post("/api/connections", json={"name": "c", "db_type": "sqlite", "sqlite_path": path}).get_json()["id"]
    assert client.post("/api/connect", json={"connection_id": cid}).get_json()["ok"]
    mgr.wait(uid, f"saved:{cid}")
    return cid, path


def state_of(client):
    return session_store.get(sid_of(client))


# ----------------------------------------------------------------- unit level
def test_replace_engine_disposes_previous_engine(tmp_path):
    p1, p2 = make_db(tmp_path), make_db(tmp_path)
    e1, e2 = pooled_engine(p1), pooled_engine(p2)
    state = session_store.SessionState()
    session_store.replace_engine(state, e1)
    assert open_handles(p1) == 1
    session_store.replace_engine(state, e2)
    assert state.engine is e2 and open_handles(p1) == 0 and open_handles(p2) == 1
    session_store.replace_engine(state, None)
    assert open_handles(p2) == 0


def test_replace_engine_with_itself_does_not_dispose(tmp_path):
    p = make_db(tmp_path)
    e = pooled_engine(p)
    state = session_store.SessionState()
    session_store.replace_engine(state, e)
    session_store.replace_engine(state, e)
    assert state.engine is e and open_handles(p) == 1
    with e.connect() as c:
        assert c.exec_driver_sql("select count(*) from Employees").scalar() > 0
    session_store.replace_engine(state, None)


def test_reset_disposes_engine_and_is_safe_when_nothing_to_reset(tmp_path):
    p = make_db(tmp_path)
    sid = f"unit-{uuid.uuid4().hex[:6]}"
    session_store.get(sid).engine = pooled_engine(p)
    assert open_handles(p) == 1
    assert session_store.reset(sid) is None
    assert open_handles(p) == 0
    session_store.reset("does-not-exist")
    session_store.get(sid)
    session_store.reset(sid)
    session_store.reset(sid)


def test_disposal_is_deferred_while_an_operation_holds_a_lease(tmp_path):
    p = make_db(tmp_path)
    e = pooled_engine(p)
    db_connector.acquire_engine(e)
    assert db_connector.dispose_engine(e) is False
    assert open_handles(p) == 1
    db_connector.release_engine(e)
    assert open_handles(p) == 0 and db_connector.active_leases() == 0


def test_lease_context_manager_releases_on_error(tmp_path):
    e = pooled_engine(make_db(tmp_path))
    with pytest.raises(RuntimeError):
        with db_connector.engine_lease(e):
            raise RuntimeError("boom")
    assert db_connector.active_leases() == 0
    e.dispose()


def test_sqlite_engines_hold_no_handle_between_operations(tmp_path):
    p = make_db(tmp_path)
    e = db_connector.connect("sqlite", sqlite_path=p)
    assert type(e.pool).__name__ == "NullPool"
    assert open_handles(p) == 0
    db_connector.introspect_schema(e)
    with db_connector.read_only_connection(e, 5) as conn:
        conn.exec_driver_sql("select 1").fetchall()
        assert open_handles(p) == 1
    assert open_handles(p) == 0
    os.remove(p)


def test_connect_failure_disposes_the_engine_it_created(monkeypatch):
    class Boom:
        disposed = 0
        def connect(self):
            from sqlalchemy.exc import OperationalError
            raise OperationalError("x", {}, Exception("down"))
        def dispose(self):
            Boom.disposed += 1

    kwargs = {}

    def fake_create(url, **kw):
        kwargs.update(kw)
        return Boom()

    monkeypatch.setattr(db_connector, "create_engine", fake_create)
    with pytest.raises(db_connector.ConnectionError):
        db_connector.connect("postgresql", host="127.0.0.1", port="5432", database="d", username="u", password="p")
    assert Boom.disposed == 1 and "poolclass" not in kwargs


def test_non_sqlite_engines_keep_their_normal_pool(monkeypatch):
    seen = {}

    class Ok:
        def connect(self):
            raise AssertionError("not reached")

    def fake_create(url, **kw):
        seen["kw"] = kw
        raise db_connector.SQLAlchemyError("stop")

    monkeypatch.setattr(db_connector, "create_engine", fake_create)
    for kind in ("postgresql", "mysql"):
        with pytest.raises(db_connector.ConnectionError):
            db_connector.connect(kind, host="127.0.0.1", port="1", database="d", username="u", password="p")
        assert "poolclass" not in seen["kw"] and seen["kw"].get("pool_pre_ping") is True


# ------------------------------------------------------------------ app level
def test_disconnect_releases_file_handle(pooling, mgr):
    client, uid = new_client()
    cid, path = save_and_connect(client, uid, mgr)
    assert open_handles(path) == (0 if pooling == "nullpool" else 1)
    assert client.post("/api/disconnect").get_json()["ok"]
    assert open_handles(path) == 0
    os.remove(path)


def test_logout_releases_file_handle(pooling, mgr):
    client, uid = new_client()
    cid, path = save_and_connect(client, uid, mgr)
    assert client.post("/api/auth/logout").get_json()["ok"]
    assert open_handles(path) == 0
    os.remove(path)


def test_deleting_the_active_saved_connection_releases_its_handle(pooling, mgr):
    client, uid = new_client()
    cid, path = save_and_connect(client, uid, mgr)
    assert client.delete(f"/api/connections/{cid}").get_json()["ok"]
    assert open_handles(path) == 0
    st = state_of(client)
    assert st.engine is None and st.schema is None and st.connection_id is None
    assert client.post("/api/chat", json={"message": "hi"}).status_code == 400
    assert mgr.store.get_index(uid, f"saved:{cid}") is None
    assert not os.path.exists(path)


def test_deleting_an_unrelated_saved_connection_keeps_the_active_database(pooling, mgr):
    client, uid = new_client()
    active_id, active_path = save_and_connect(client, uid, mgr)
    other = os.path.join(app_module.UPLOAD_DIR, f"lc_{uuid.uuid4().hex[:8]}.db")
    shutil.copy(DEMO, other)
    other_id = client.post("/api/connections", json={"name": "o", "db_type": "sqlite", "sqlite_path": other}).get_json()["id"]
    engine_before = state_of(client).engine
    assert client.delete(f"/api/connections/{other_id}").get_json()["ok"]
    st = state_of(client)
    assert st.engine is engine_before and st.connection_id == active_id
    assert client.get("/api/index/status").get_json()["ok"]
    with db_connector.read_only_connection(st.engine, 5) as conn:
        assert conn.exec_driver_sql("select count(*) from Employees").scalar() > 0
    client.post("/api/disconnect")
    os.remove(active_path)
    assert not os.path.exists(other)


def test_another_users_session_is_not_disconnected(pooling, mgr):
    a, uid_a = new_client()
    b, uid_b = new_client()
    cid_a, path_a = save_and_connect(a, uid_a, mgr)
    cid_b, path_b = save_and_connect(b, uid_b, mgr)
    engine_b = state_of(b).engine
    assert a.delete(f"/api/connections/{cid_a}").get_json()["ok"]
    assert state_of(b).engine is engine_b and state_of(b).connection_id == cid_b
    assert open_handles(path_b) == (0 if pooling == "nullpool" else 1)
    b.post("/api/disconnect")
    assert not os.path.exists(path_a)
    os.remove(path_b)


def test_resume_does_not_leak_the_previous_engine(pooling, mgr, monkeypatch):
    client, uid = new_client()
    cid, path = save_and_connect(client, uid, mgr)
    convo = client.get("/api/conversations").get_json()["conversations"][0]["id"]
    first_engine = state_of(client).engine
    assert client.post(f"/api/conversations/{convo}/resume").get_json()["ok"]
    mgr.wait(uid, f"saved:{cid}")
    st = state_of(client)
    assert st.engine is not first_engine and st.connection_id == cid and st.conversation_id == convo
    assert first_engine.pool.__class__.__name__ in ("NullPool", "QueuePool")
    if pooling == "queuepool":
        assert first_engine.pool.checkedin() == 0
    assert open_handles(path) == (0 if pooling == "nullpool" else 1)
    client.post("/api/disconnect")
    assert open_handles(path) == 0
    os.remove(path)


def test_failed_introspection_disposes_the_new_engine_on_connect(mgr, monkeypatch):
    client, uid = new_client()
    created, disposed = [], []
    real_connect, real_dispose = db_connector.connect, db_connector.dispose_engine

    def spy_connect(*a, **k):
        e = real_connect(*a, **k)
        created.append(e)
        return e

    def spy_dispose(e):
        disposed.append(e)
        return real_dispose(e)

    monkeypatch.setattr(db_connector, "connect", spy_connect)
    monkeypatch.setattr(db_connector, "dispose_engine", spy_dispose)
    monkeypatch.setattr(db_connector, "introspect_schema", lambda e: (_ for _ in ()).throw(RuntimeError("schema read failed")))
    before = state_of(client).engine
    r = client.post("/api/connect", json={"db_type": "sqlite"})
    assert r.status_code == 500 and not r.get_json()["ok"]
    assert created and created[0] in disposed
    assert state_of(client).engine is before


def test_failed_introspection_disposes_the_new_engine_on_resume(mgr, monkeypatch):
    client, uid = new_client()
    cid, path = save_and_connect(client, uid, mgr)
    convo = client.get("/api/conversations").get_json()["conversations"][0]["id"]
    active = state_of(client).engine
    created, disposed = [], []
    real_connect, real_dispose = db_connector.connect, db_connector.dispose_engine
    monkeypatch.setattr(db_connector, "connect", lambda *a, **k: created.append(real_connect(*a, **k)) or created[-1])
    monkeypatch.setattr(db_connector, "dispose_engine", lambda e: (disposed.append(e), real_dispose(e))[1])
    monkeypatch.setattr(db_connector, "introspect_schema", lambda e: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        client.post(f"/api/conversations/{convo}/resume")
    assert created and created[0] in disposed
    assert state_of(client).engine is active
    monkeypatch.undo()
    client.post("/api/disconnect")
    os.remove(path)


def test_indexing_leaves_the_sqlite_file_unlocked_after_completion(pooling, mgr):
    client, uid = new_client()
    cid, path = save_and_connect(client, uid, mgr)
    assert client.get("/api/index/status").get_json()["index"]["state"] == "ready"
    assert db_connector.active_leases() == 0
    assert open_handles(path) == (0 if pooling == "nullpool" else 1)
    if pooling == "nullpool":
        os.remove(path)
        path = None
    else:
        client.post("/api/disconnect")
        assert open_handles(path) == 0
        os.remove(path)


def test_session_reset_during_indexing_defers_disposal_and_indexing_completes(mgr, monkeypatch):
    errors = []
    monkeypatch.setattr(threading, "excepthook", lambda a: errors.append(a))
    original = profiler.profile_table

    def slow(*a, **k):
        time.sleep(0.15)
        return original(*a, **k)

    monkeypatch.setattr(profiler, "profile_table", slow)
    client, uid = new_client()
    path = os.path.join(app_module.UPLOAD_DIR, f"lc_{uuid.uuid4().hex[:8]}.db")
    shutil.copy(DEMO, path)
    monkeypatch.setattr(db_connector, "connect", lambda db_type, **kw: pooled_engine(kw["sqlite_path"]))
    cid = client.post("/api/connections", json={"name": "c", "db_type": "sqlite", "sqlite_path": path}).get_json()["id"]
    client.post("/api/connect", json={"connection_id": cid})
    assert mgr.status(uid, f"saved:{cid}")["state"] == "running"
    session_store.reset(sid_of(client))
    assert db_connector.active_leases() >= 1
    mgr.wait(uid, f"saved:{cid}")
    status = mgr.status(uid, f"saved:{cid}")
    assert status["state"] == "ready", status
    assert db_connector.active_leases() == 0 and open_handles(path) == 0 and not errors
    os.remove(path)


def test_failed_indexing_releases_its_lease_and_resources(pooling, mgr, monkeypatch):
    monkeypatch.setattr(profiler, "profile_table", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("profiling exploded")))
    client, uid = new_client()
    cid, path = save_and_connect(client, uid, mgr)
    status = client.get("/api/index/status").get_json()["index"]
    assert status["state"] == "failed"
    assert db_connector.active_leases() == 0
    client.post("/api/disconnect")
    assert open_handles(path) == 0
    os.remove(path)


def test_concurrent_connects_and_resets_do_not_corrupt_state(mgr):
    clients = [new_client() for _ in range(4)]
    errors = []

    def work(client, uid):
        try:
            for _ in range(3):
                cid, path = save_and_connect(client, uid, mgr)
                client.post("/api/disconnect")
                client.delete(f"/api/connections/{cid}")
                assert not os.path.exists(path)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=work, args=c) for c in clients]
    [t.start() for t in threads]
    [t.join(120) for t in threads]
    assert not errors, errors
    assert db_connector.active_leases() == 0
