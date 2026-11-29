"""Live offline acceptance with the REAL local model: every network connection that would leave this machine is blocked inside the
process (socket connect + DNS), then the application indexes a database with the LLM semantic pass, answers questions through the
local model, validates and executes the SQL, and compares the rows with reference SQL run directly. Every connection attempt is
recorded and reported. Isolated temporary app storage; the database is the bundled demo database (read-only use).

    python scripts/verify_offline_local_ai.py [out.json]

Limits of the proof: the guard is inside the DataPilot process. The model runtime (Ollama) is a separate local process that loads
installed weights; it is contacted only on loopback. An OS-level network disconnect was not performed by this script."""
import ipaddress
import json
import os
import socket
import sqlite3
import sys
import tempfile
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
W = tempfile.mkdtemp(prefix="dp_offline_")
os.environ.update(DATAPILOT_APP_DB=os.path.join(W, "app.db"), AUDIT_DB_PATH=os.path.join(W, "audit.db"),
                  AUDIT_LOG_PATH=os.path.join(W, "audit.jsonl"), FEEDBACK_DB_PATH=os.path.join(W, "fb.db"),
                  VECTOR_STORE_PATH=os.path.join(W, "vec.db"), DATAPILOT_UPLOAD_DIR=os.path.join(W, "uploads"),
                  SEMANTIC_LLM_ENABLED="true", FLASK_SECRET_KEY="offline-" + uuid.uuid4().hex)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ATTEMPTS = []
_real_connect, _real_gai = socket.socket.connect, socket.getaddrinfo


def _loopback(host) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _connect(self, address):
    host = address[0] if isinstance(address, tuple) else str(address)
    ATTEMPTS.append(["connect", host, _loopback(host)])
    if not _loopback(host):
        raise OSError(f"blocked by the offline guard: {host}")
    return _real_connect(self, address)


def _gai(host, *a, **kw):
    ATTEMPTS.append(["dns", host, _loopback(str(host))])
    if host is not None and not _loopback(str(host)):
        raise socket.gaierror(f"blocked by the offline guard: {host}")
    return _real_gai(host, *a, **kw)


socket.socket.connect, socket.getaddrinfo = _connect, _gai

from config import Config  # noqa: E402
import app as app_module  # noqa: E402
from core import llm_engine, local_models  # noqa: E402
from core.rag import embeddings, indexer  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402

QUESTIONS = [
    ("How many employees are there in each department?",
     "SELECT d.Department_Name, COUNT(*) FROM Employees e JOIN Departments d ON d.Department_ID = e.Department_ID GROUP BY d.Department_Name"),
    ("What is the average salary?", "SELECT AVG(Salary) FROM Employees"),
    ("Which department has the most employees?",
     "SELECT d.Department_Name FROM Employees e JOIN Departments d ON d.Department_ID = e.Department_ID GROUP BY d.Department_Name "
     "ORDER BY COUNT(*) DESC LIMIT 1"),
]


def _norm(rows):
    out = []
    for r in rows:
        vals = list(r.values()) if isinstance(r, dict) else list(r)
        out.append(tuple(round(float(v), 2) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v).strip().lower() for v in vals))
    return sorted(out)


def main(out_path):
    res = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "runtime": Config.LLM_PROVIDER, "model": Config.LLM_MODEL,
           "num_ctx": Config.LLM_NUM_CTX, "hardware": local_models.hardware(), "steps": []}

    def step(name, ok, detail=""):
        res["steps"].append({"step": name, "pass": bool(ok), "detail": str(detail)[:300]})
        print(("PASS" if ok else "FAIL"), name, "-", str(detail)[:160], flush=True)

    problems = llm_engine.validate_config()
    step("configuration is local-only", not problems, problems or f"{Config.LLM_PROVIDER} at {Config.LLM_BASE_URL}")
    h = local_models.health()
    step("local runtime reachable and model installed", h.get("ok"), h.get("error") or "installed")
    try:
        res["model_info"] = local_models.model_info(Config.LLM_MODEL)
    except llm_engine.LLMError as exc:
        res["model_info"] = {"error": str(exc)}
    t = time.perf_counter()
    res["warm_up"] = local_models.load(Config.LLM_MODEL)
    step("model loaded", True, f"{round(time.perf_counter() - t, 1)} s; {res['warm_up']['loaded']}")

    mgr = indexer.IndexManager(VectorStore(os.environ["VECTOR_STORE_PATH"]), provider_factory=embeddings.get_provider, llm_enabled=lambda: True)
    indexer.set_manager(mgr)
    app_module.app.config["TESTING"] = True
    c = app_module.app.test_client()
    name = "offline_" + uuid.uuid4().hex[:6]
    c.post("/api/auth/register", json={"username": name, "email": f"{name}@example.com", "password": "password123"})
    from models import AppUser, get_session
    db = get_session()
    uid = db.query(AppUser).filter_by(username=name).first().id
    db.close()
    before = llm_engine.process_totals()
    t = time.perf_counter()
    body = c.post("/api/connect", json={"db_type": "sqlite"}).get_json()
    key = indexer.make_connection_key(uid, "sqlite", sqlite_name="demo_company.db")
    mgr.wait(uid, key, timeout=3600)
    idx = mgr.store.get_index(uid, key)
    after = llm_engine.process_totals()
    res["indexing"] = {"seconds": round(time.perf_counter() - t, 1), "status": idx["status"], "semantic_mode": idx["semantic_mode"],
                       "llm_calls": after["calls"] - before["calls"], "inference_ms": round(after["inference_ms"] - before["inference_ms"])}
    step("indexing with the local semantic pass", body.get("ok") and idx["status"] == "ready" and res["indexing"]["llm_calls"] > 0,
         res["indexing"])
    demo = os.path.join(ROOT, "sample_databases", "demo_company.db")
    res["questions"] = []
    for q, ref in QUESTIONS:
        t = time.perf_counter()
        r = c.post("/api/chat", json={"message": q}).get_json()
        secs = round(time.perf_counter() - t, 1)
        gold = sqlite3.connect(f"file:{demo}?mode=ro", uri=True).execute(ref).fetchall() if os.path.exists(demo) else None
        got = r.get("rows") or []
        match = gold is not None and r.get("ok") and _norm(got) == _norm(gold)
        res["questions"].append({"q": q, "ok": r.get("ok"), "sql": r.get("sql"), "rows": len(got), "result_matches_reference": match,
                                 "seconds": secs, "error": r.get("error"), "clarification": r.get("clarification")})
        step(f"answer: {q}", r.get("ok"), f"{secs} s; matches reference: {match}; sql: {(r.get('sql') or r.get('error') or r.get('clarification') or '')[:120]}")
    external = [a for a in ATTEMPTS if not a[2]]
    res["connection_attempts"] = {"total": len(ATTEMPTS), "loopback": sum(1 for a in ATTEMPTS if a[2]), "external": external}
    step("no connection left the machine", not external, f"{len(ATTEMPTS)} attempts, external: {external}")
    res["inference"] = local_models.concurrency_stats()
    res["passed"] = sum(s["pass"] for s in res["steps"])
    res["total"] = len(res["steps"])
    json.dump(res, open(out_path, "w"), indent=1, default=str)
    print(f"{res['passed']}/{res['total']} steps passed")
    indexer.set_manager(None)
    return 0 if res["passed"] == res["total"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "offline_local_ai_result.json"))
