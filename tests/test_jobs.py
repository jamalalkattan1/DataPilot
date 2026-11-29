"""Background job scheduler (core/jobs.py): bounded concurrency, tenant fairness, idempotency, cancellation, durable records."""
import threading
import time

from core import jobs


def _sleeper(seconds, log, tag, lock):
    def fn():
        with lock:
            log.append(("start", tag, time.perf_counter()))
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            jobs.check_cancelled()
            time.sleep(0.01)
        with lock:
            log.append(("end", tag, time.perf_counter()))
    return fn


def test_concurrency_is_bounded_and_tenants_are_served_fairly(tmp_path):
    s = jobs.FairScheduler(max_workers=2, tenant_limit=1, store=jobs.JobStore(str(tmp_path / "j.db")))
    log, lock = [], threading.Lock()
    a_jobs = [s.submit("index", "A", f"a{i}", _sleeper(0.2, log, f"A{i}", lock)) for i in range(4)]
    b_job = s.submit("index", "B", "b0", _sleeper(0.2, log, "B0", lock))
    for j in a_jobs + [b_job]:
        j.join(10)
    assert all(not j.is_alive() and j.status == "done" for j in a_jobs + [b_job])
    starts = [t for kind, t, _ in log if kind == "start"]
    # tenant A never ran two jobs at once, the host never ran more than two, and B did not wait for A's whole backlog
    assert s.stats["max_parallel"] <= 2
    assert starts.index("B0") <= 1
    running, peak_a = set(), 0
    for kind, tag, _ in sorted(log, key=lambda x: x[2]):
        running.add(tag) if kind == "start" else running.discard(tag)
        peak_a = max(peak_a, sum(1 for r in running if r.startswith("A")))
    assert peak_a == 1


def test_same_idempotency_key_returns_the_live_job(tmp_path):
    s = jobs.FairScheduler(max_workers=1, tenant_limit=1)
    gate = threading.Event()
    j1 = s.submit("index", "A", "k", gate.wait, idem_key="index:1:k")
    j2 = s.submit("index", "A", "k", gate.wait, idem_key="index:1:k")
    assert j1 is j2
    gate.set()
    j1.join(5)
    j3 = s.submit("index", "A", "k", lambda: None, idem_key="index:1:k")  # finished jobs are not reused
    assert j3 is not j1
    j3.join(5)


def test_cancel_a_queued_job_and_a_running_job(tmp_path):
    store = jobs.JobStore(str(tmp_path / "j.db"))
    s = jobs.FairScheduler(max_workers=1, tenant_limit=1, store=store)
    log, lock = [], threading.Lock()
    running = s.submit("index", "A", "r", _sleeper(5, log, "R", lock))
    queued = s.submit("index", "A", "q", _sleeper(5, log, "Q", lock))
    time.sleep(0.2)
    assert s.cancel(queued.id) and s.cancel(running.id)
    running.join(5)
    queued.join(5)
    assert queued.status == "cancelled" and running.status == "cancelled"
    assert ("start", "Q") not in [(k, t) for k, t, _ in log]
    statuses = {r["key"]: r["status"] for r in store.recent()}
    assert statuses == {"r": "cancelled", "q": "cancelled"}


def test_records_survive_a_restart_and_unfinished_jobs_are_marked_interrupted(tmp_path):
    path = str(tmp_path / "j.db")
    s1 = jobs.FairScheduler(max_workers=1, tenant_limit=1, store=jobs.JobStore(path))
    gate = threading.Event()
    s1.submit("index", "A", "slow", gate.wait)
    done = s1.submit("index", "B", "quick", lambda: None)
    time.sleep(0.3)
    jobs.FairScheduler(max_workers=1, tenant_limit=1, store=jobs.JobStore(path))  # a new process starts on the same records
    statuses = {r["key"]: r["status"] for r in jobs.JobStore(path).recent()}
    gate.set()
    done.join(5)
    assert statuses["slow"] == "interrupted"


def test_job_list_is_tenant_isolated_and_cancel_needs_platform_rights(tmp_path):
    from core.rag import embeddings, indexer
    from core.rag.vector_store import VectorStore
    from tests.test_tenancy_security import _bank, _login, _mk_user
    mgr = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    indexer.set_manager(mgr)
    try:
        ta, tb = _bank(), _bank()
        gate = threading.Event()
        ja = mgr.scheduler.submit("index", ta, "conn-a", gate.wait)
        jb = mgr.scheduler.submit("index", tb, "conn-b", gate.wait)
        admin_a, _ = _mk_user(ta, ["bank_admin", "security_admin"])
        c = _login(admin_a)
        body = c.get("/api/admin/jobs").get_json()
        assert body["ok"] and {r["key"] for r in body["jobs"]} == {"conn-a"} and "scheduler" not in body
        assert c.post(f"/api/admin/jobs/{jb.id}/cancel").status_code == 403  # an organisation admin cannot cancel jobs
        gate.set()
        ja.join(5)
        jb.join(5)
    finally:
        indexer.set_manager(None)


def test_a_failing_job_is_recorded_and_does_not_stop_the_worker(tmp_path):
    store = jobs.JobStore(str(tmp_path / "j.db"))
    s = jobs.FairScheduler(max_workers=1, tenant_limit=1, store=store)
    bad = s.submit("index", "A", "bad", lambda: 1 / 0)
    good = s.submit("index", "A", "good", lambda: None)
    bad.join(5)
    good.join(5)
    assert bad.status == "failed" and "ZeroDivisionError" in bad.error and good.status == "done"



def test_interactive_model_calls_go_before_background_indexing_calls(monkeypatch):
    import threading
    import time
    from config import Config
    from core import local_models
    monkeypatch.setattr(Config, "LLM_MAX_CONCURRENCY", 1)
    monkeypatch.setattr(Config, "LLM_TENANT_MAX_CONCURRENCY", 4)
    order = []
    first_bg_started = threading.Event()

    def background():
        with local_models.tenant_scope("t1"), local_models.background_scope():
            for i in range(6):
                with local_models.inference_slot():
                    order.append(f"bg{i}")
                    first_bg_started.set()
                    time.sleep(0.05)

    def interactive():
        first_bg_started.wait(2)
        with local_models.tenant_scope("t2"), local_models.inference_slot():
            order.append("user")
    tb, tu = threading.Thread(target=background), threading.Thread(target=interactive)
    tb.start(); tu.start(); tb.join(5); tu.join(5)
    assert "user" in order and order.index("user") <= 2, order  # served after at most the call already running (+1 race)



def test_admission_control_refuses_jobs_beyond_the_queue_limits():
    import threading
    import pytest
    from core.jobs import CapacityExceeded, FairScheduler
    gate, started = threading.Event(), threading.Event()
    s = FairScheduler(max_workers=1, tenant_limit=1, max_queued=3, tenant_max_queued=2)
    s.submit("x", "a", "k0", lambda: (started.set(), gate.wait(5)))  # running
    assert started.wait(5)
    s.submit("x", "a", "k1", lambda: None)              # queued 1 (tenant a)
    s.submit("x", "a", "k2", lambda: None)              # queued 2 (tenant a)
    with pytest.raises(CapacityExceeded):
        s.submit("x", "a", "k3", lambda: None)          # tenant a is at its limit
    s.submit("x", "b", "k4", lambda: None)              # another tenant still gets in (3 queued in total)
    with pytest.raises(CapacityExceeded):
        s.submit("x", "c", "k5", lambda: None)          # host-wide limit
    assert s.stats["rejected"] == 2
    gate.set()
