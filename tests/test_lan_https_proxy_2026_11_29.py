"""LAN deployment behind a local TLS proxy (multi-user deployment, phase 4, 2026-11-29).
- serve.py refuses to listen on a network address when forwarded headers are trusted (DATAPILOT_BEHIND_PROXY=1).
- With the switch on, the app sees the real client address, https and the browser's host (rate limits, audit, same-origin check),
  and production session cookies are Secure (they work only over https, which the proxy provides).
- With the switch off (the default, development), forged X-Forwarded-* headers are ignored.
Each case runs the real app in a separate process with temporary data stores; the live installation is not opened."""
import json
import os
import subprocess
import sys
import textwrap

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _env(tmp_path, **extra):
    d = str(tmp_path)
    e = dict(os.environ)
    e.update({"DATAPILOT_APP_DB": os.path.join(d, "app.db"), "VECTOR_STORE_PATH": os.path.join(d, "v.db"),
              "DATAPILOT_UPLOAD_DIR": os.path.join(d, "up"), "AUDIT_DB_PATH": os.path.join(d, "audit.db"),
              "AUDIT_LOG_PATH": os.path.join(d, "audit.jsonl"), "FEEDBACK_DB_PATH": os.path.join(d, "fb.db"),
              "QUERY_CACHE_PATH": os.path.join(d, "qc.db"), "HISTORY_DB_PATH": os.path.join(d, "h.db"),
              "COMPANY_DOCS_DB_PATH": os.path.join(d, "cd.db"), "BUSINESS_RULES_DB_PATH": os.path.join(d, "br.db"),
              "CATALOG_DB_PATH": os.path.join(d, "cat.db"), "AVATAR_DIR": os.path.join(d, "av"),
              "PASSWORD_RESET_OUTBOX_DIR": os.path.join(d, "out"), "LLM_PROVIDER": "none", "DATAPILOT_DOTENV_OVERRIDE": ""})
    e.update(extra)
    return e


def _run(code, env):
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


PROBE = """
    import json
    from flask import request
    import app as web
    @web.app.route("/__probe")
    def __probe():
        return {"addr": request.remote_addr, "scheme": request.scheme, "host": request.host}
    c = web.app.test_client()
    fwd = {"X-Forwarded-For": "192.168.219.50", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "192.168.219.10:5443"}
    probe = c.get("/__probe", headers=fwd).get_json()
    # an unsafe API call from the browser page served at https://192.168.219.10:5443 (same-origin check)
    origin = {"Origin": "https://192.168.219.10:5443", **fwd}
    same_origin = c.post("/api/auth/login", json={"identifier": "nobody", "password": "x"}, headers=origin).status_code
    from core import rbac
    from core.auth import register_user
    u = register_user("probe_user", "probe_user@example.com", "password123")
    rbac.add_user_to_tenant(u.id, rbac.create_tenant("probe_bank", "Probe Bank"), ["business_user"])
    login_post = c.post("/api/auth/login", json={"identifier": "probe_user", "password": "password123"}, headers=origin)
    cookies = [v for k, v in login_post.headers.items() if k.lower() == "set-cookie"]
    print(json.dumps({"probe": probe, "same_origin_status": same_origin, "login_status": login_post.status_code, "cookies": cookies}))
"""


def test_behind_the_proxy_the_app_sees_the_client_https_and_host(tmp_path):
    out = _run(PROBE, _env(tmp_path, DATAPILOT_BEHIND_PROXY="1", DATAPILOT_ENV="production", FLASK_SECRET_KEY="k" * 48,
                           PUBLIC_BASE_URL="https://192.168.219.10:5443"))
    assert out["probe"] == {"addr": "192.168.219.50", "scheme": "https", "host": "192.168.219.10:5443"}
    assert out["same_origin_status"] != 403                      # the browser's https origin matches the forwarded host
    assert out["login_status"] == 200
    sessions = [c for c in out["cookies"] if c.startswith("session=")]
    assert sessions and all("Secure" in c and "HttpOnly" in c for c in sessions)


def test_without_the_switch_forwarded_headers_are_ignored(tmp_path):
    out = _run(PROBE, _env(tmp_path, DATAPILOT_BEHIND_PROXY="0"))
    assert out["probe"]["addr"] == "127.0.0.1" and out["probe"]["scheme"] == "http" and out["probe"]["host"] == "localhost"
    assert out["same_origin_status"] == 403                      # a forged origin is still refused


@pytest.mark.parametrize("host,proxy,ok", [("127.0.0.1", True, True), ("localhost", True, True), ("0.0.0.0", True, False),
                                           ("192.168.219.10", True, False), ("0.0.0.0", False, True)])
def test_serve_refuses_a_network_bind_when_forwarded_headers_are_trusted(host, proxy, ok):
    import serve
    if ok:
        assert serve.serve_settings(host, proxy) == host
    else:
        with pytest.raises(SystemExit):
            serve.serve_settings(host, proxy)
