"""Database-lifecycle verification through the real server (waitress) and HTTP, for Windows and Linux/macOS:

    python scripts/verify_app_lifecycle.py            # Windows: .\\.venv\\Scripts\\python.exe scripts\\verify_app_lifecycle.py

Steps: start -> register -> upload + connect + save a SQLite file -> index -> query the index -> disconnect -> delete the saved
connection (the uploaded copy must be removable) -> reconnect -> application restart -> sign in again -> resume -> indexing restarts
and completes -> concurrent requests during a forced re-index -> the original database file can be deleted (no lingering lock,
WinError 32) -> shutdown. Everything runs in a temporary data directory; no LLM key is needed. Writes app_lifecycle_result.json and
exits non-zero on any failure."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
RESULTS = []


def step(name, ok, detail=""):
    RESULTS.append({"step": name, "ok": bool(ok), "detail": str(detail)[:300]})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""), flush=True)
    return ok


def main() -> int:
    import requests
    from evaluation import databases
    work = tempfile.mkdtemp(prefix="dp_life_")
    src = databases.build_shop_db(os.path.join(work, "shop.db"))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = dict(os.environ, PORT=str(port), FLASK_SECRET_KEY="lifecycle-" + os.urandom(8).hex(), LLM_PROVIDER="none", EMBEDDING_PROVIDER="local",
               SEMANTIC_LLM_ENABLED="false", DATAPILOT_ENV="development", DATAPILOT_APP_DB=os.path.join(work, "app.db"),
               AUDIT_DB_PATH=os.path.join(work, "audit.db"), AUDIT_LOG_PATH=os.path.join(work, "audit.jsonl"),
               FEEDBACK_DB_PATH=os.path.join(work, "fb.db"), VECTOR_STORE_PATH=os.path.join(work, "vec.db"),
               DATAPILOT_UPLOAD_DIR=os.path.join(work, "uploads"))
    os.makedirs(env["DATAPILOT_UPLOAD_DIR"], exist_ok=True)
    base = f"http://127.0.0.1:{port}"

    def start():
        p = subprocess.Popen([sys.executable, "serve.py"], cwd=ROOT, env=env, stdout=open(os.path.join(work, "server.log"), "a"),
                             stderr=subprocess.STDOUT)
        for _ in range(120):
            try:
                if requests.get(base + "/login", timeout=2).status_code == 200:
                    return p
            except requests.RequestException:
                time.sleep(0.5)
        return p

    def wait_index(s, timeout=180):
        t = time.time()
        while time.time() - t < timeout:
            st = s.get(base + "/api/index/status").json().get("index", {})
            if st.get("state") == "ready":
                return st
            if st.get("state") == "failed":
                return st
            time.sleep(0.5)
        return st

    srv = start()
    try:
        step("server starts", srv.poll() is None)
        s = requests.Session()
        r = s.post(base + "/api/auth/register", json={"username": "life", "email": "life@example.com", "password": "password123"})
        step("register and sign in", r.json().get("ok"), r.text)
        with open(src, "rb") as fh:
            r = s.post(base + "/api/connect", data={"db_type": "sqlite", "save_as": "Lifecycle DB"}, files={"sqlite_file": ("shop.db", fh)})
        step("upload, connect and save a SQLite database", r.json().get("ok"), r.text)
        st = wait_index(s)
        step("indexing completes", st.get("state") == "ready", st)
        sm = s.get(base + "/api/index/summary").json()
        step("schema understood (summary)", sm.get("ok") and len(sm.get("tables", {})) >= 3, len(sm.get("tables", {})))
        d = s.get(base + "/api/dictionary").json()
        step("data dictionary available", d.get("ok") and d.get("tables"), "")
        step("disconnect", s.post(base + "/api/disconnect").json().get("ok"))
        conns = s.get(base + "/api/connections").json()["connections"]
        cid = conns[0]["id"]
        uploads_before = os.listdir(env["DATAPILOT_UPLOAD_DIR"])
        step("delete the saved connection", s.delete(base + f"/api/connections/{cid}").json().get("ok"))
        leftover = [f for f in os.listdir(env["DATAPILOT_UPLOAD_DIR"]) if f in uploads_before]
        step("uploaded copy removed after delete (no file lock)", not leftover, leftover)
        with open(src, "rb") as fh:
            r = s.post(base + "/api/connect", data={"db_type": "sqlite", "save_as": "Lifecycle DB 2"}, files={"sqlite_file": ("shop.db", fh)})
        step("reconnect", r.json().get("ok"), r.text)
        step("re-index after reconnect", wait_index(s).get("state") == "ready")

        srv.terminate()
        srv.wait(timeout=30)
        step("application stops cleanly", srv.returncode is not None)
        srv = start()
        step("application restarts", srv.poll() is None)
        s2 = requests.Session()
        step("sign in after restart", s2.post(base + "/api/auth/login", json={"identifier": "life", "password": "password123"}).json().get("ok"))
        conns = s2.get(base + "/api/connections").json()["connections"]
        step("saved connection persisted", any(c["name"] == "Lifecycle DB 2" for c in conns), conns)
        r = s2.post(base + "/api/connect", json={"connection_id": conns[0]["id"]})
        step("reconnect to the saved connection after restart", r.json().get("ok"), r.text)
        step("index available after restart", wait_index(s2).get("state") == "ready")
        r = s2.post(base + "/api/index/refresh", json={"force": True})
        step("forced re-index starts", r.json().get("ok"), r.text)
        errors = []

        def hammer():
            for _ in range(10):
                try:
                    for url in ("/api/index/status", "/api/index/summary", "/api/dictionary", "/api/conversations"):
                        rr = s2.get(base + url, timeout=60)
                        if rr.status_code >= 500:
                            errors.append(f"{url} {rr.status_code}")
                except requests.RequestException as exc:
                    errors.append(type(exc).__name__)
        threads = [threading.Thread(target=hammer) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        step("concurrent requests during background indexing: no server errors", not errors, errors[:5])
        step("background re-index completes", wait_index(s2).get("state") == "ready")
        step("disconnect after restart", s2.post(base + "/api/disconnect").json().get("ok"))
        try:
            os.remove(src)
            gone = not os.path.exists(src)
        except OSError as exc:
            gone = False
            step("original database file can be deleted", False, exc)
        if gone:
            step("original database file can be deleted", True)
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=30)
        except subprocess.TimeoutExpired:
            srv.kill()
    ok = all(r["ok"] for r in RESULTS)
    out = {"platform": sys.platform, "python": sys.version.split()[0], "passed": sum(r["ok"] for r in RESULTS), "total": len(RESULTS),
           "ok": ok, "steps": RESULTS, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with open(os.path.join(ROOT, "app_lifecycle_result.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1)
    print(f"{out['passed']}/{out['total']} steps passed on {sys.platform}")
    shutil.rmtree(work, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
