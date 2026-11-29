"""5.3 durable jobs: a job reaped as stale while its worker is still alive (heartbeats late, e.g. under lock contention) must not be
finished a second time. Found by internal research notes (not published)."""
import threading
import time

from core import jobs


def _status(st, jid):
    return next(r["status"] for r in st.recent(100) if r["id"] == jid)


def test_a_reaped_job_is_not_overwritten_by_its_late_worker(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    j = st.enqueue("t", "a", "k", {"x": 1})
    claimed = st.claim("w1", ("t",))
    assert claimed["id"] == j["id"] and not st.cancel_requested(j["id"])
    time.sleep(0.05)
    assert [r["id"] for r in st.reap_stale(0.01)] == [j["id"]]
    assert st.cancel_requested(j["id"])                                   # the live worker sees it lost the job
    assert st.finish_durable(j["id"], "done", worker_id="w1") is False
    assert _status(st, j["id"]) == "interrupted"


def test_only_the_claimant_finishes_a_running_job(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    j = st.enqueue("t", "a", "k", {"x": 1})
    st.claim("w1", ("t",))
    assert st.finish_durable(j["id"], "done", worker_id="w2") is False and _status(st, j["id"]) == "running"
    assert st.finish_durable(j["id"], "done", worker_id="w1") is True and _status(st, j["id"]) == "done"


def test_a_worker_whose_job_is_reaped_stops_at_its_next_checkpoint(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    j = st.enqueue("t", "a", "k", {"x": 1})
    seen = {}

    def handler(job):
        st.reap_stale(-1)                     # another worker reaps it now (as if this worker's heartbeats were late)
        time.sleep(1.1)                       # the durable cancel flag is re-read at most once per second
        try:
            jobs.check_cancelled()
            seen["stopped"] = False
        except jobs.JobCancelled:
            seen["stopped"] = True
            raise
    w = jobs.Worker(st, {"t": handler}, max_workers=1, heartbeat_seconds=30)
    assert w.run_once()
    assert seen["stopped"] is True and _status(st, j["id"]) == "interrupted"


def test_normal_jobs_are_unaffected(tmp_path):
    st = jobs.JobStore(str(tmp_path / "j.db"))
    ids = [st.enqueue("t", f"t{i}", f"k{i}", {"i": i})["id"] for i in range(5)]
    w = jobs.Worker(st, {"t": lambda job: None}, max_workers=2, poll_seconds=0.05)
    th = threading.Thread(target=w.run_forever, daemon=True)
    th.start()
    t0 = time.time()
    while time.time() - t0 < 10 and any(_status(st, i) != "done" for i in ids):
        time.sleep(0.05)
    w.stop()
    th.join(5)
    assert all(_status(st, i) == "done" for i in ids) and w.stats["done"] == 5
