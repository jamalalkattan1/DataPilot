"""Offline acceptance: with every non-loopback network connection blocked at the socket layer, the whole AI path still works -
indexing with the LLM semantic pass, retrieval, SQL generation, validation, execution and the written explanation - against a model
served locally. Every connection attempt the process makes is recorded; the test fails if any of them leaves the machine.
The model is a scripted local server (this proves the network path, not accuracy; scripts/verify_offline_local_ai.py does the same
with the real local model)."""
import ipaddress
import json
import socket
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import app as app_module
from config import Config
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore

SQL = ("SELECT d.Department_Name, COUNT(*) AS headcount FROM Employees e JOIN Departments d ON d.Department_ID = e.Department_ID "
       "GROUP BY d.Department_Name")


class LocalModel(BaseHTTPRequestHandler):
    prompts: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        prompt = "".join(m.get("content", "") for m in body.get("messages", []))
        type(self).prompts.append(prompt[:200])
        if "You are analysing a relational database" in prompt:
            text = '{"tables": []}'
        elif "Analyse this question" in prompt:
            text = '{"intent": "aggregate", "concepts": [], "search_terms": []}'
        elif "plain sentences" in prompt:
            text = "Engineering has the most employees."
        else:
            text = SQL
        out = {"message": {"role": "assistant", "content": text}, "done_reason": "stop", "prompt_eval_count": len(prompt) // 4, "eval_count": 9}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(out).encode())

    def log_message(self, *a):
        pass


@pytest.fixture()
def no_internet(monkeypatch):
    """Blocks every connection that is not to a loopback address and records every attempt (connect and DNS lookups)."""
    attempts = []
    real_connect, real_getaddrinfo = socket.socket.connect, socket.getaddrinfo

    def is_loopback(host):
        if host in ("localhost",):
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) else str(address)
        attempts.append(("connect", host))
        if not is_loopback(host):
            raise OSError(f"network unreachable (offline test): {host}")
        return real_connect(self, address)

    def guarded_getaddrinfo(host, *a, **kw):
        attempts.append(("dns", host))
        if host is not None and not is_loopback(str(host)):
            raise socket.gaierror(f"no DNS in the offline test: {host}")
        return real_getaddrinfo(host, *a, **kw)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    return attempts


def test_the_whole_ai_path_works_with_no_network_beyond_the_machine(no_internet, monkeypatch, tmp_path):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    LocalModel.prompts = []
    monkeypatch.setattr(Config, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(Config, "LLM_BASE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(Config, "LLM_MODEL", "local-test:1b")
    monkeypatch.setattr(Config, "SEMANTIC_LLM_ENABLED", True)
    mgr = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.get_provider, llm_enabled=lambda: True)
    indexer.set_manager(mgr)
    try:
        app_module.app.config["TESTING"] = True
        c = app_module.app.test_client()
        name = f"offline_{uuid.uuid4().hex[:8]}"
        assert c.post("/api/auth/register", json={"username": name, "email": f"{name}@example.com", "password": "password123"}).get_json()["ok"]
        from models import AppUser, get_session
        db = get_session()
        uid = db.query(AppUser).filter_by(username=name).first().id
        db.close()
        assert c.post("/api/connect", json={"db_type": "sqlite"}).get_json()["ok"]
        key = indexer.make_connection_key(uid, "sqlite", sqlite_name="demo_company.db")
        mgr.wait(uid, key)
        idx = mgr.store.get_index(uid, key)
        assert idx["status"] == "ready" and idx["semantic_mode"] != "heuristic-only", dict(idx)
        body = c.post("/api/chat", json={"message": "How many employees are in each department?"}).get_json()
        assert body["ok"] and body["rows"] and "Departments" in body["sql"], body
    finally:
        indexer.set_manager(None)
        srv.shutdown()
    assert any("You are analysing a relational database" in p for p in LocalModel.prompts)  # the semantic pass ran on the local model
    hosts = {h for _, h in no_internet}
    assert hosts and all(h in ("127.0.0.1", "localhost", "::1") for h in hosts), hosts


def test_importing_the_application_loads_no_external_ai_client():
    code = ("import sys, app; bad = sorted(m for m in sys.modules if m.split('.')[0] in ('groq', 'openai', 'anthropic', 'cohere', "
            "'mistralai') or m.startswith(('google.genai', 'google.generativeai', 'vertexai'))); print(bad)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                         cwd=app_module.os.path.dirname(app_module.__file__))
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip().splitlines()[-1] == "[]"
