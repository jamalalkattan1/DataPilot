"""Background jobs: a bounded, tenant-fair scheduler with durable job records.

Expensive work (database indexing: profiling, relationship discovery, semantic analysis, embeddings) runs as jobs:
  - bounded concurrency: at most `max_workers` jobs run at once on the processing host;
  - fairness: each tenant may run at most `tenant_limit` jobs at once, and free workers are given to tenants in round-robin
    order, so one organisation's backlog never starves another's;
  - durable records: every job is stored (SQLite) with kind, tenant, key, status, attempts, timestamps and error; jobs left
    queued/running by a stopped process are marked `interrupted` at start-up (the work is re-submitted when the connection is used
    again: the job needs a live database connection, which is never persisted);
  - idempotency: submitting the same idempotency key while a job with that key is queued or running returns the existing job;
  - cancellation: `cancel()` drops a queued job at once, and asks a running job to stop at its next checkpoint
    (`check_cancelled()`), which raises `JobCancelled`.
The application stays responsive: submitting never blocks, and status is read from the records."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import sqlite3
import threading
import time
import uuid
from collections import deque

log = logging.getLogger("datapilot.jobs")
_current = threading.local()


class JobCancelled(Exception):
    pass


def check_cancelled() -> None:
    """Called by long jobs at safe points; raises JobCancelled when cancellation was requested for the running job."""
    job = getattr(_current, "job", None)
    if job is not None and job.cancel_requested.is_set():
        raise JobCancelled(f"job {job.id} cancelled")


class Job:
    def __init__(self, kind: str, tenant, key: str, fn, idem_key: str | None):
        self.id = uuid.uuid4().hex[:16]
        self.kind, self.tenant, self.key, self.fn, self.idem_key = kind, tenant, key, fn, idem_key
        self.status = "queued"
        self.error = ""
        self.done = threading.Event()
        self.cancel_requested = threading.Event()

    # Thread-like surface (callers that used a threading.Thread keep working)
    def is_alive(self) -> bool:
        return not self.done.is_set()

    def join(self, timeout: float | None = None) -> None:
        self.done.wait(timeout)


class JobStore:
    """Durable job records in a SQLite file (never holds credentials or connection objects)."""

    def __init__(self, path: str):
        self.path = path
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, tenant TEXT, key TEXT, idem_key TEXT, status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT, started_at TEXT, finished_at TEXT, error TEXT DEFAULT '',
                detail TEXT DEFAULT '{}')""")
            c.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status)")
            # Phase 5.3 durable-job columns (added in place to existing job files)
            have = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
            for col, decl in (("payload", "TEXT"), ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"), ("claimed_by", "TEXT"),
                              ("heartbeat_at", "REAL")):
                if col not in have:
                    c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _now() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def insert(self, job: Job) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO jobs (id, kind, tenant, key, idem_key, status, created_at) VALUES (?,?,?,?,?,?,?)",
                      (job.id, job.kind, str(job.tenant), job.key, job.idem_key, job.status, self._now()))

    def update(self, job_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE jobs SET {cols} WHERE id = ?", [*fields.values(), job_id])

    def mark_interrupted(self) -> int:
        """In-process jobs only (payload IS NULL). Durable worker jobs (5.3) outlive a web restart; a dead worker's jobs are
        reaped by heartbeat (`reap_stale`)."""
        with self._conn() as c:
            cur = c.execute("UPDATE jobs SET status = 'interrupted', finished_at = ?, error = 'the process stopped before the job "
                            "finished' WHERE status IN ('queued', 'running') AND payload IS NULL", (self._now(),))
            return cur.rowcount

    # ------------------------------------------------------------------ durable jobs for the worker role (Phase 5.3, ADR-001)
    def enqueue(self, kind: str, tenant, key: str, payload: dict, idem_key: str | None = None) -> dict:
        """Durable job for a worker process. `payload` is a reference to the work (ids, flags) - never credentials or
        connection objects. Idempotent on `idem_key` while a job with that key is queued or running."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if idem_key:
                row = c.execute("SELECT id, status FROM jobs WHERE idem_key = ? AND status IN ('queued', 'running') "
                                "ORDER BY created_at LIMIT 1", (idem_key,)).fetchone()
                if row:
                    c.execute("COMMIT")
                    return {"id": row[0], "status": row[1], "existing": True}
            job_id = uuid.uuid4().hex[:16]
            c.execute("INSERT INTO jobs (id, kind, tenant, key, idem_key, status, created_at, payload) VALUES (?,?,?,?,?,?,?,?)",
                      (job_id, kind, str(tenant), key, idem_key, "queued", self._now(), json.dumps(payload, sort_keys=True)))
            c.execute("COMMIT")
        return {"id": job_id, "status": "queued", "existing": False}

    def claim(self, worker_id: str, kinds: tuple, tenant_limit: int = 1) -> dict | None:
        """Atomically take the oldest queued job of the tenant with the fewest running jobs (below `tenant_limit`)."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            running = dict(c.execute("SELECT tenant, COUNT(*) FROM jobs WHERE status = 'running' AND payload IS NOT NULL "
                                     "GROUP BY tenant").fetchall())
            marks = ",".join("?" * len(kinds))
            rows = c.execute(f"SELECT id, kind, tenant, key, payload FROM jobs WHERE status = 'queued' AND payload IS NOT NULL "
                             f"AND kind IN ({marks}) ORDER BY created_at, rowid", tuple(kinds)).fetchall()
            best = None
            for r in rows:
                n = running.get(r[2], 0)
                if n < tenant_limit and (best is None or n < running.get(best[2], 0)):
                    best = r
            if best is not None:
                c.execute("UPDATE jobs SET status = 'running', claimed_by = ?, started_at = ?, heartbeat_at = ?, "
                          "attempts = attempts + 1 WHERE id = ?", (worker_id, self._now(), time.time(), best[0]))
            c.execute("COMMIT")
        if best is None:
            return None
        return {"id": best[0], "kind": best[1], "tenant": best[2], "key": best[3], "payload": json.loads(best[4])}

    def heartbeat(self, job_id: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET heartbeat_at = ? WHERE id = ? AND status = 'running'", (time.time(), job_id))

    def finish_durable(self, job_id: str, status: str, error: str = "", worker_id: str | None = None) -> bool:
        """Records the outcome. With `worker_id` (the claimant) the record is written only while the job is still `running`
        under that claim: a job reaped while its worker was alive but late with heartbeats stays `interrupted` (its owner
        has already repaired the domain state for it), instead of being overwritten afterwards. False when not written."""
        with self._conn() as c:
            if worker_id is None:
                cur = c.execute("UPDATE jobs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                                (status, self._now(), (error or "")[:300], job_id))
            else:
                cur = c.execute("UPDATE jobs SET status = ?, finished_at = ?, error = ? WHERE id = ? AND status = 'running' "
                                "AND claimed_by = ?", (status, self._now(), (error or "")[:300], job_id, worker_id))
            return cur.rowcount > 0

    def request_cancel(self, job_id: str) -> bool:
        """Durable job: a queued one is cancelled at once; a running one is asked to stop at its next checkpoint."""
        with self._conn() as c:
            cur = c.execute("UPDATE jobs SET status = 'cancelled', finished_at = ?, error = 'cancelled before it started', "
                            "cancel_requested = 1 WHERE id = ? AND status = 'queued' AND payload IS NOT NULL", (self._now(), job_id))
            if cur.rowcount:
                return True
            cur = c.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND status = 'running' AND payload IS NOT NULL",
                            (job_id,))
            return bool(cur.rowcount)

    def cancel_requested(self, job_id: str) -> bool:
        """True when cancellation was requested, or when the job is no longer `running` (it was reaped as stale while its
        worker was still alive): a worker that lost its job stops at the next checkpoint instead of finishing it twice."""
        with self._conn() as c:
            row = c.execute("SELECT cancel_requested, status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return bool(row and (row[0] or row[1] != "running"))

    def reap_stale(self, stale_after: float) -> list[dict]:
        """Running durable jobs whose worker stopped heart-beating become `interrupted`; returns them."""
        cutoff = time.time() - stale_after
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            rows = c.execute("SELECT id, kind, tenant, key, payload FROM jobs WHERE status = 'running' AND payload IS NOT NULL "
                             "AND (heartbeat_at IS NULL OR heartbeat_at < ?)", (cutoff,)).fetchall()
            for r in rows:
                c.execute("UPDATE jobs SET status = 'interrupted', finished_at = ?, error = 'the worker stopped before the job "
                          "finished' WHERE id = ?", (self._now(), r[0]))
            c.execute("COMMIT")
        return [{"id": r[0], "kind": r[1], "tenant": r[2], "key": r[3], "payload": json.loads(r[4])} for r in rows]

    def live_durable(self, idem_key: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT id, status FROM jobs WHERE idem_key = ? AND status IN ('queued', 'running') "
                            "AND payload IS NOT NULL ORDER BY created_at LIMIT 1", (idem_key,)).fetchone()
        return {"id": row[0], "status": row[1]} if row else None

    def live_durable_keys(self) -> set:
        with self._conn() as c:
            return {r[0] for r in c.execute("SELECT idem_key FROM jobs WHERE status IN ('queued', 'running') "
                                            "AND payload IS NOT NULL")}

    def recent(self, limit: int = 100, tenant=None) -> list[dict]:
        q, args = "SELECT id, kind, tenant, key, status, attempts, created_at, started_at, finished_at, error FROM jobs", []
        if tenant is not None:
            q, args = q + " WHERE tenant = ?", [str(tenant)]
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(q + " ORDER BY created_at DESC LIMIT ?", [*args, int(limit)])]


class CapacityExceeded(Exception):
    """A job was refused because the queue is full (host-wide or for one tenant)."""


class FairScheduler:
    def __init__(self, max_workers: int = 2, tenant_limit: int = 1, store: JobStore | None = None,
                 max_queued: int = 0, tenant_max_queued: int = 0):
        self.max_workers, self.tenant_limit, self.store = max(1, int(max_workers)), max(1, int(tenant_limit)), store
        self.max_queued, self.tenant_max_queued = max(0, int(max_queued)), max(0, int(tenant_max_queued))  # 0 = unlimited
        self._cv = threading.Condition()
        self._queues: dict = {}          # tenant -> deque[Job]
        self._order: deque = deque()     # round-robin order of tenants with queued jobs
        self._running: dict = {}         # tenant -> running count
        self._by_idem: dict = {}         # idem_key -> live Job
        self._jobs: dict = {}            # id -> Job (live and recent)
        self._workers = 0
        self.stats = {"submitted": 0, "completed": 0, "failed": 0, "cancelled": 0, "max_parallel": 0}
        if store is not None:
            n = store.mark_interrupted()
            if n:
                log.warning("%d job(s) from a previous process were interrupted; they are re-run when their database is used again", n)

    def submit(self, kind: str, tenant, key: str, fn, idem_key: str | None = None) -> Job:
        with self._cv:
            if idem_key and idem_key in self._by_idem and self._by_idem[idem_key].is_alive():
                return self._by_idem[idem_key]
            # Admission control: an explicit "busy" answer instead of an unbounded queue (the job is not accepted).
            queued_total = sum(len(q) for q in self._queues.values())
            queued_tenant = len(self._queues.get(tenant) or ())
            if self.max_queued and queued_total >= self.max_queued:
                self.stats["rejected"] = self.stats.get("rejected", 0) + 1
                raise CapacityExceeded(f"The server is busy ({queued_total} jobs waiting); try again later.")
            if self.tenant_max_queued and queued_tenant >= self.tenant_max_queued:
                self.stats["rejected"] = self.stats.get("rejected", 0) + 1
                raise CapacityExceeded(f"This organisation already has {queued_tenant} jobs waiting; try again later.")
            job = Job(kind, tenant, key, fn, idem_key)
            self._jobs[job.id] = job
            if idem_key:
                self._by_idem[idem_key] = job
            if tenant not in self._queues:
                self._queues[tenant] = deque()
            self._queues[tenant].append(job)
            if tenant not in self._order:
                self._order.append(tenant)
            self.stats["submitted"] += 1
            if self.store is not None:
                self.store.insert(job)
            self._spawn_if_needed()
            self._cv.notify_all()
            return job

    def cancel(self, job_id: str) -> bool:
        with self._cv:
            job = self._jobs.get(job_id)
            if job is None or not job.is_alive():
                return False
            job.cancel_requested.set()
            q = self._queues.get(job.tenant)
            if q is not None and job in q:  # not started: drop it now
                q.remove(job)
                self._finish(job, "cancelled", "cancelled before it started")
            return True

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def snapshot(self) -> dict:
        with self._cv:
            return {"max_workers": self.max_workers, "tenant_limit": self.tenant_limit, "workers": self._workers,
                    "running": {str(t): n for t, n in self._running.items() if n},
                    "queued": {str(t): len(q) for t, q in self._queues.items() if q}, **self.stats}

    # -------------------------------------------------------------------------------------------------------------- internals
    def _spawn_if_needed(self) -> None:
        idle = self._workers - sum(self._running.values())
        if self._workers < self.max_workers and idle < sum(len(q) for q in self._queues.values()):
            self._workers += 1
            threading.Thread(target=self._worker, daemon=True, name=f"job-worker-{self._workers}").start()

    def _next(self) -> Job | None:
        """Round-robin over tenants: the first tenant (in rotation order) below its limit with a queued job."""
        for _ in range(len(self._order)):
            tenant = self._order[0]
            self._order.rotate(-1)
            q = self._queues.get(tenant)
            if q and self._running.get(tenant, 0) < self.tenant_limit:
                job = q.popleft()
                if not q:
                    self._order.remove(tenant)
                return job
        return None

    def _worker(self) -> None:
        while True:
            with self._cv:
                job, idle_since = self._next(), time.monotonic()
                while job is None:  # nothing this worker may run now (empty queue, or every queued tenant at its limit)
                    if not any(self._queues.values()) and time.monotonic() - idle_since > 2:
                        self._workers -= 1
                        return
                    self._cv.wait(timeout=0.5)
                    job = self._next()
                self._running[job.tenant] = self._running.get(job.tenant, 0) + 1
                self.stats["max_parallel"] = max(self.stats["max_parallel"], sum(self._running.values()))
                job.status = "running"
            if self.store is not None:
                self.store.update(job.id, status="running", started_at=JobStore._now(), attempts=1)
            _current.job = job
            status, error = "done", ""
            try:
                job.fn()
            except JobCancelled:
                status, error = "cancelled", "cancelled while running"
            except Exception as exc:  # noqa: BLE001 - recorded on the job; the callable reports its own domain status
                status, error = "failed", f"{type(exc).__name__}: {str(exc)[:200]}"
                log.error("Job %s (%s %s) failed: %s", job.id, job.kind, job.key, error)
            finally:
                _current.job = None
            with self._cv:
                self._running[job.tenant] -= 1
                self._finish(job, status, error)
                self._cv.notify_all()

    def _finish(self, job: Job, status: str, error: str) -> None:
        job.status, job.error = status, error
        self.stats["completed" if status == "done" else status] = self.stats.get("completed" if status == "done" else status, 0) + 1
        if job.idem_key and self._by_idem.get(job.idem_key) is job:
            del self._by_idem[job.idem_key]
        if self.store is not None:
            self.store.update(job.id, status=status, finished_at=JobStore._now(), error=error)
        job.done.set()
        if len(self._jobs) > 2000:  # keep memory bounded; records stay in the store
            for jid in [j for j, o in self._jobs.items() if not o.is_alive()][:1000]:
                self._jobs.pop(jid, None)


# ------------------------------------------------------------------------------------------------- worker role (Phase 5.3)
class _DurableCancel:
    """`cancel_requested` of a durable job, read from the store at most once per second (seen by check_cancelled)."""

    def __init__(self, store: JobStore, job_id: str):
        self.store, self.job_id, self._last, self._value = store, job_id, 0.0, False

    def is_set(self) -> bool:
        now = time.monotonic()
        if not self._value and now - self._last >= 1.0:
            self._last = now
            try:
                self._value = self.store.cancel_requested(self.job_id)
            except sqlite3.Error:
                pass
        return self._value


class _RunningDurable:
    def __init__(self, store: JobStore, job_id: str):
        self.id = job_id
        self.cancel_requested = _DurableCancel(store, job_id)


class Worker:
    """Executes durable jobs (ADR-001 worker role). `handlers` maps job kind -> callable(job dict). Up to `max_workers` jobs at
    once, at most `tenant_limit` per tenant (enforced at claim), a heartbeat per running job; jobs whose worker died are reaped
    by any worker and passed to `on_reaped(job)` so the owner can repair its domain state (e.g. an index left 'running')."""

    def __init__(self, store: JobStore, handlers: dict, *, max_workers: int = 2, tenant_limit: int = 1, poll_seconds: float = 1.0,
                 heartbeat_seconds: float = 5.0, stale_after: float = 60.0, on_reaped=None, worker_id: str | None = None):
        self.store, self.handlers = store, dict(handlers)
        self.max_workers, self.tenant_limit = max(1, int(max_workers)), max(1, int(tenant_limit))
        self.poll_seconds, self.heartbeat_seconds, self.stale_after = poll_seconds, heartbeat_seconds, stale_after
        self.on_reaped = on_reaped
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._stop = threading.Event()
        self._slots = threading.BoundedSemaphore(self.max_workers)
        self.stats = {"done": 0, "failed": 0, "cancelled": 0, "reaped": 0}

    def stop(self) -> None:
        self._stop.set()

    def reap(self) -> int:
        reaped = self.store.reap_stale(self.stale_after)
        for job in reaped:
            self.stats["reaped"] += 1
            log.warning("Job %s (%s %s) was interrupted: its worker stopped", job["id"], job["kind"], job["key"])
            if self.on_reaped:
                try:
                    self.on_reaped(job)
                except Exception as exc:  # noqa: BLE001
                    log.error("Repair after reaping job %s failed: %s", job["id"], type(exc).__name__)
        return len(reaped)

    def run_once(self) -> bool:
        """Claim and run one job in the calling thread. False when nothing could be claimed."""
        job = self.store.claim(self.worker_id, tuple(self.handlers), self.tenant_limit)
        if job is None:
            return False
        self._execute(job)
        return True

    def run_forever(self) -> None:
        log.info("Worker %s started (max %d jobs, kinds %s)", self.worker_id, self.max_workers, ", ".join(self.handlers))
        last_reap = 0.0
        while not self._stop.is_set():
            if time.monotonic() - last_reap >= max(self.heartbeat_seconds, 1.0):
                self.reap()
                last_reap = time.monotonic()
            if not self._slots.acquire(timeout=self.poll_seconds):
                continue
            job = None
            try:
                job = self.store.claim(self.worker_id, tuple(self.handlers), self.tenant_limit)
            except sqlite3.Error as exc:
                log.warning("Claim failed (%s); retrying", type(exc).__name__)
            if job is None:
                self._slots.release()
                self._stop.wait(self.poll_seconds)
                continue
            threading.Thread(target=self._execute, args=(job, True), daemon=True, name=f"durable-{job['id']}").start()
        log.info("Worker %s stopped", self.worker_id)

    def _execute(self, job: dict, release: bool = False) -> None:
        done = threading.Event()

        def beat():
            while not done.wait(self.heartbeat_seconds):
                try:
                    self.store.heartbeat(job["id"])
                except sqlite3.Error:
                    pass
        threading.Thread(target=beat, daemon=True).start()
        _current.job = _RunningDurable(self.store, job["id"])
        status, error = "done", ""
        try:
            self.handlers[job["kind"]](job)
        except JobCancelled:
            status, error = "cancelled", "cancelled while running"
        except Exception as exc:  # noqa: BLE001 - recorded on the job record
            status, error = "failed", f"{type(exc).__name__}: {str(exc)[:200]}"
            log.error("Job %s (%s %s) failed: %s", job["id"], job["kind"], job["key"], error)
        finally:
            _current.job = None
            done.set()
            try:
                if not self.store.finish_durable(job["id"], status, error, worker_id=self.worker_id):
                    log.warning("Job %s (%s %s) finished as %s after it had been reaped as stale; the reaped state is kept",
                                job["id"], job["kind"], job["key"], status)
            finally:
                self.stats[status] = self.stats.get(status, 0) + 1
                if release:
                    self._slots.release()
