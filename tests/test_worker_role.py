"""Phase 5.3 (ADR-001): process roles - durable indexing jobs run by a separate worker process."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import uuid

import pytest

from config import Config
from core import db_connector, jobs
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.path.join(ROOT, "sample_databases", "demo_company.db")


def _mgr(tmp_path, name="v.db"):
    return indexer.IndexManager(VectorStore(str(tmp_path / name)), provider_factory=embeddings.local_provider,
                                llm_enabled=lambda: False)


def _sqlite_resolver(ref):
    return db_connector.connect("sqlite", sqlite_path=ref["sqlite_path"])


@pytest.fixture
def worker_mode(monkeypatch):
    monkeypatch.setattr(Config, "JOB_EXECUTION", "worker")


# ------------------------------------------------------------------------------------------------------ durable records
def test_enqueue_is_idempotent_and_carries_only_the_reference(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    a = st.enqueue("index", "t1", "k", {"ref": {"saved_connection_id": 7}}, idem_key="index:1:k")
    b = st.enqueue("index", "t1", "k", {"ref": {"saved_connection_id": 7}}, idem_key="index:1:k")
    assert b["existing"] and b["id"] == a["id"]
    with sqlite3.connect(st.path) as c:
        assert json.loads(c.execute("SELECT payload FROM jobs").fetchone()[0]) == {"ref": {"saved_connection_id": 7}}


def test_claim_is_tenant_fair_and_respects_tenant_limit(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    for i in range(3):
        st.enqueue("index", "busy", f"b{i}", {"i": i})
    st.enqueue("index", "quiet", "q0", {"i": 9})
    first = st.claim("w1", ("index",), tenant_limit=1)
    second = st.claim("w2", ("index",), tenant_limit=1)
    assert {first["tenant"], second["tenant"]} == {"busy", "quiet"}   # the quiet tenant is not starved by the backlog
    assert st.claim("w3", ("index",), tenant_limit=1) is None          # both tenants at their limit
    assert st.claim("w3", ("other",), tenant_limit=5) is None          # kinds are respected


def test_claim_is_atomic_across_concurrent_workers(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    for i in range(20):
        st.enqueue("index", f"t{i}", f"k{i}", {"i": i})
    got, lock = [], threading.Lock()

    def take(w):
        while True:
            j = jobs.JobStore(st.path).claim(w, ("index",), tenant_limit=1)
            if j is None:
                return
            with lock:
                got.append(j["id"])
    ts = [threading.Thread(target=take, args=(f"w{i}",)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 20 and len(set(got)) == 20


def test_cancel_queued_and_running(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    q = st.enqueue("index", "t", "k1", {})
    assert st.request_cancel(q["id"]) and st.claim("w", ("index",), 5) is None
    r = st.enqueue("index", "t", "k2", {})
    started, seen = threading.Event(), {}

    def slow(job):
        started.set()
        for _ in range(100):
            jobs.check_cancelled()
            time.sleep(0.05)
    w = jobs.Worker(st, {"index": slow}, heartbeat_seconds=0.1)
    t = threading.Thread(target=w.run_once)
    t.start()
    started.wait(5)
    assert st.request_cancel(r["id"])
    t.join(10)
    with sqlite3.connect(st.path) as c:
        seen = dict(c.execute("SELECT id, status FROM jobs").fetchall())
    assert seen == {q["id"]: "cancelled", r["id"]: "cancelled"}


def test_dead_worker_is_reaped_and_web_restart_keeps_durable_jobs(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    st.enqueue("index", "t", "k", {"user_id": 1, "key": "k"})
    st.enqueue("index", "t", "k2", {})
    claimed = st.claim("dead-worker", ("index",), 5)
    assert jobs.JobStore(st.path).mark_interrupted() == 0       # a web restart does not touch worker jobs
    with sqlite3.connect(st.path) as c:
        c.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = ?", (time.time() - 3600, claimed["id"]))
    reaped = []
    w = jobs.Worker(st, {"index": lambda j: None}, stale_after=60, on_reaped=reaped.append)
    assert w.reap() == 1 and reaped[0]["id"] == claimed["id"]
    with sqlite3.connect(st.path) as c:
        assert c.execute("SELECT status FROM jobs WHERE id = ?", (claimed["id"],)).fetchone()[0] == "interrupted"


def test_old_job_files_gain_the_new_columns(tmp_path):
    p = str(tmp_path / "old.db")
    with sqlite3.connect(p) as c:
        c.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, tenant TEXT, key TEXT, idem_key TEXT, status TEXT "
                  "NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT, started_at TEXT, finished_at TEXT, error TEXT "
                  "DEFAULT '', detail TEXT DEFAULT '{}')")
        c.execute("INSERT INTO jobs (id, kind, status) VALUES ('old', 'index', 'running')")
    st = jobs.JobStore(p)
    assert st.mark_interrupted() == 1                            # legacy in-process rows still recovered as before
    assert st.enqueue("index", "t", "k", {"x": 1})["status"] == "queued"


# ------------------------------------------------------------------------------------------------- index manager roles
def test_default_inline_mode_is_unchanged(tmp_path):
    assert Config.JOB_EXECUTION == "inline"
    m = _mgr(tmp_path)
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    m.set_job_ref(1, "k", {"sqlite_path": DEMO})
    assert m.ensure(1, "k", eng, s, label="x", db_type="sqlite", wait=True)["state"] == "ready"
    assert m.job_store.recent(5)[0]["status"] == "done"
    eng.dispose()


def test_worker_mode_web_records_and_worker_builds_identical_index(tmp_path, worker_mode):
    web = _mgr(tmp_path)
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    web.set_job_ref(1, "k", {"sqlite_path": DEMO})
    st = web.ensure(1, "k", eng, s, label="demo", db_type="sqlite")
    assert st["state"] != "ready"
    assert web._threads == {}                                    # nothing ran in the web process
    assert web._is_running(1, "k")
    assert web.ensure(1, "k", eng, s, label="demo", db_type="sqlite") and len(web.job_store.recent(10)) == 1  # idempotent
    wk = jobs.Worker(web.job_store, {"index": lambda job: web.run_index_job(job, _sqlite_resolver)})
    assert wk.run_once()
    assert web.status(1, "k", s.fingerprint)["state"] == "ready" and not web._is_running(1, "k")
    inline = _mgr(tmp_path, "inline.db")
    Config.JOB_EXECUTION = "inline"
    inline.ensure(1, "k", eng, s, label="demo", db_type="sqlite", wait=True)
    a, b = web.store.get_index(1, "k"), inline.store.get_index(1, "k")
    assert a["schema_fingerprint"] == b["schema_fingerprint"] and a["doc_count"] == b["doc_count"]
    eng.dispose()


def test_ad_hoc_connections_stay_inline_in_worker_mode(tmp_path, worker_mode):
    m = _mgr(tmp_path)
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    m.set_job_ref(1, "k", None)
    assert m.ensure(1, "k", eng, s, label="x", db_type="sqlite", wait=True)["state"] == "ready"
    assert all(r.get("status") == "done" for r in m.job_store.recent(5))
    eng.dispose()


def test_web_restart_does_not_fail_an_index_owned_by_a_worker(tmp_path, worker_mode):
    web = _mgr(tmp_path)
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    web.set_job_ref(1, "k", {"sqlite_path": DEMO})
    web.ensure(1, "k", eng, s, label="demo", db_type="sqlite")
    restarted = _mgr(tmp_path)                                   # same files, new process state
    assert restarted.store.get_index(1, "k")["status"] == "running"
    claimed = restarted.job_store.claim("w", ("index",), 5)
    with sqlite3.connect(restarted.job_store.path) as c:
        c.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = ?", (time.time() - 3600, claimed["id"]))
    jobs.Worker(restarted.job_store, {"index": lambda j: None}, stale_after=60, on_reaped=restarted.on_job_reaped).reap()
    row = restarted.store.get_index(1, "k")
    assert row["status"] == "failed" and "worker stopped" in row["error"]
    eng.dispose()


def test_worker_in_a_separate_process(tmp_path, worker_mode):
    """Real process boundary: the web side records the job; a different Python process claims and runs it."""
    web = _mgr(tmp_path)
    db = str(tmp_path / "copy.db")
    shutil.copy(DEMO, db)
    eng = db_connector.connect("sqlite", sqlite_path=db)
    s = db_connector.introspect_schema(eng)
    web.set_job_ref(1, "k", {"sqlite_path": db})
    web.ensure(1, "k", eng, s, label="demo", db_type="sqlite")
    script = tmp_path / "w.py"
    script.write_text(textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {ROOT!r})
        from config import Config
        Config.JOB_EXECUTION = "worker"
        from core import db_connector, jobs
        from core.rag import embeddings, indexer
        from core.rag.vector_store import VectorStore
        m = indexer.IndexManager(VectorStore({str(tmp_path / 'v.db')!r}), provider_factory=embeddings.local_provider,
                                 llm_enabled=lambda: False)
        w = jobs.Worker(m.job_store, {{"index": lambda j: m.run_index_job(j, lambda r: db_connector.connect("sqlite",
                        sqlite_path=r["sqlite_path"]))}})
        print("ran", w.run_once(), os.getpid())
    """))
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=300, cwd=str(tmp_path),
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.startswith("ran True") and out.stdout.split()[-1] != str(os.getpid())
    assert web.status(1, "k", s.fingerprint)["state"] == "ready"
    rec = web.job_store.recent(5)[0]
    assert rec["status"] == "done"
    eng.dispose()


# ------------------------------------------------------------------------------------------------------ app integration
def test_app_resolver_reopens_saved_connection_and_rechecks_access(tmp_path):
    import app as app_module
    from core import rbac
    from models import AppUser, SavedConnection, get_session
    from tests.test_tenancy_security import _bank, _mk_user
    t = _bank()
    _, uid = _mk_user(t, ["data_analyst"])
    d = app_module.UPLOAD_DIR
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{uuid.uuid4().hex}_demo.db")
    shutil.copy(DEMO, path)
    db = get_session()
    try:
        c = SavedConnection(user_id=uid, tenant_id=t, name="c", db_type="sqlite", sqlite_path=path, visibility="tenant",
                            encrypted_password="")
        db.add(c)
        db.commit()
        cid = c.id
    finally:
        db.close()
    ref = {"saved_connection_id": cid, "user_id": uid}
    eng = app_module.resolve_job_connection(ref)
    assert "employees" in {n.lower() for n in db_connector.introspect_schema(eng).tables}
    eng.dispose()
    db = get_session()
    try:
        db.get(AppUser, uid).is_active = False
        db.commit()
    finally:
        db.close()
    with pytest.raises(db_connector.ConnectionError):
        app_module.resolve_job_connection(ref)
    _, other = _mk_user(_bank(), ["data_analyst"])
    with pytest.raises(db_connector.ConnectionError):         # a user of another organisation cannot use it either
        app_module.resolve_job_connection({"saved_connection_id": cid, "user_id": other})


def test_start_indexing_registers_a_reference_only_for_saved_connections(monkeypatch):
    from types import SimpleNamespace
    import app as app_module
    m = indexer.get_manager()
    monkeypatch.setattr(app_module, "_uid", lambda: 42)
    monkeypatch.setattr(Config, "RAG_ENABLED", False)
    app_module._start_indexing(SimpleNamespace(connection_id=5), None, None, "key-a", "l", "sqlite")
    assert m._job_refs[(42, "key-a")] == {"saved_connection_id": 5, "user_id": 42}
    app_module._start_indexing(SimpleNamespace(connection_id=None), None, None, "key-a", "l", "sqlite")
    assert (42, "key-a") not in m._job_refs
