"""Worker process role (Phase 5.3, ADR-001): runs indexing jobs outside the web process.

    DATAPILOT_JOB_EXECUTION=worker python serve.py      # web role: records indexing jobs, does not run them
    DATAPILOT_JOB_EXECUTION=worker python worker.py     # worker role: claims and runs them (start one or more)
    python worker.py --drain                            # run every queued job, then exit (maintenance / tests)

Both roles use the same configuration (.env / environment): the same application database (saved connections, users), vector
store and job records. A job carries only a reference (saved connection id + requesting user); the worker reopens the connection
from the application database and re-checks that the user may still use it. Ad-hoc connections (credentials typed in and never
stored) keep indexing inside the web process. Concurrency: INDEX_MAX_WORKERS jobs at once, INDEX_TENANT_MAX_CONCURRENCY per
organisation; a worker that dies is detected by heartbeat (WORKER_STALE_AFTER_SECONDS) and its index is left retryable."""
import argparse
import logging
import signal
import sys

from config import Config


def build_worker():
    import app as web  # one codebase: same models, RBAC, confirmations provider and index manager as the web role
    from core import jobs
    from core.rag import indexer
    mgr = indexer.get_manager()
    if mgr.job_store is None:
        raise SystemExit("Job records are unavailable (VECTOR_STORE_PATH); the worker cannot run.")
    return jobs.Worker(mgr.job_store, {"index": lambda job: mgr.run_index_job(job, web.resolve_job_connection)},
                       max_workers=Config.INDEX_MAX_WORKERS, tenant_limit=Config.INDEX_TENANT_MAX_CONCURRENCY,
                       heartbeat_seconds=Config.WORKER_HEARTBEAT_SECONDS, stale_after=Config.WORKER_STALE_AFTER_SECONDS,
                       on_reaped=mgr.on_job_reaped)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--drain", action="store_true", help="run every queued job, then exit")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    worker = build_worker()
    worker.reap()
    if args.drain:
        n = 0
        while worker.run_once():
            n += 1
        print(f"drained {n} job(s): {worker.stats}")
        return 0
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: worker.stop())
        except (ValueError, OSError):
            pass
    worker.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
