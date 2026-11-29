"""Production entry point: serves the Flask app with waitress (pure Python, works on Windows and Linux).
    python serve.py            # host/port from DATAPILOT_HOST / PORT (default 127.0.0.1:5003), threads from WAITRESS_THREADS
Put TLS in front (reverse proxy) and set DATAPILOT_ENV=production. On Linux, gunicorn ("gunicorn -w 1 --threads 8 app:app") also works;
keep one worker process per host unless rate limiting and metrics are moved to a shared store (they are per process).

LAN deployment (2026-11-29): scripts/ops/start-production.ps1 runs this on 127.0.0.1 with DATAPILOT_BEHIND_PROXY=1 and Caddy in front
(HTTPS on the LAN). With the proxy switch on, the app trusts one X-Forwarded-* hop, so it must not be reachable except through the
proxy: a non-loopback bind address is refused.

Process roles (ADR-001): by default indexing jobs run inside this web process. With DATAPILOT_JOB_EXECUTION=worker this process
only records indexing jobs of saved connections and `python worker.py` (a separate process, same configuration) runs them, so
heavy indexing does not compete with interactive requests."""
import logging
import os

from config import Config


def serve_settings(host: str, behind_proxy: bool) -> str:
    """The bind address for waitress; refuses a network address when forwarded headers are trusted (they could be forged)."""
    from app import _is_loopback
    if behind_proxy and not _is_loopback(host):
        raise SystemExit(f"Refusing to listen on {host!r} with DATAPILOT_BEHIND_PROXY=1: forwarded client addresses could be forged. "
                         "Listen on 127.0.0.1 and let the TLS proxy (Caddy) serve the network.")
    return host


if __name__ == "__main__":
    from waitress import serve

    from app import app
    host = serve_settings(os.getenv("DATAPILOT_HOST", "127.0.0.1"), Config.BEHIND_PROXY)
    if Config.JOB_EXECUTION == "worker":
        logging.getLogger("datapilot").warning("Web role only: indexing of saved connections is run by worker.py "
                                               "(DATAPILOT_JOB_EXECUTION=worker); start at least one worker process")
    serve(app, host=host, port=int(os.getenv("PORT", "5003")),
          threads=int(os.getenv("WAITRESS_THREADS", "8")), ident="DataPilot")
