"""Full application flow with the production Ollama provider talking HTTP to a local fake of Ollama's /api/chat (LLM_BASE_URL).
Verifies the local integration path end to end - request format (model, context size, reasoning channel), retries, timeouts, error
classification, token redaction, refusal of non-local endpoints - plus register -> connect -> index -> ask -> SQL -> validate ->
execute -> chart -> narration -> write attempts -> saved conversation. The model answers are scripted: this is an integration test,
not a measurement of the model's accuracy."""
import json
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import app as app_module
from config import Config
from core import llm_engine
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore

TOKEN = "local-gateway-token-abcdefghijklmnopqrstuvwxyz0123"
HEADCOUNT_SQL = ("SELECT d.Department_Name, COUNT(*) AS headcount FROM Employees e JOIN Departments d ON d.Department_ID = e.Department_ID "
                 "GROUP BY d.Department_Name ORDER BY headcount DESC")


class FakeOllama(BaseHTTPRequestHandler):
    sql_by_question: dict = {}
    fail_next: list = []
    requests: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        type(self).requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        if type(self).fail_next:
            code = type(self).fail_next.pop(0)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": f"fake {code}"}).encode())
            return
        prompt = "".join(m.get("content", "") for m in body.get("messages", []))
        out = {"model": body.get("model"), "message": {"role": "assistant", "content": self._answer(prompt), "thinking": "reasoning..."},
               "done": True, "done_reason": "stop", "prompt_eval_count": len(prompt) // 4, "eval_count": 30}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(out).encode())

    def _answer(self, prompt: str) -> str:
        if "You are analysing a relational database" in prompt:
            return '{"tables": []}'
        if "Analyse this question" in prompt:
            return '{"intent": "aggregate", "concepts": [], "search_terms": []}'
        if "plain sentences" in prompt:
            return "Engineering has the most employees."
        if "failed for the" in prompt:
            return "SELECT 1"
        m = re.search(r"User's new question: (.*)", prompt)
        q = (m.group(1) if m else "").lower()
        for needle, sql in type(self).sql_by_question.items():
            if needle in q:
                return sql
        return "SELECT 1"

    def log_message(self, *a):
        pass


@pytest.fixture()
def ollama(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeOllama.requests, FakeOllama.fail_next = [], []
    FakeOllama.sql_by_question = {"how many employees": HEADCOUNT_SQL, "delete": "DELETE FROM Employees", "drop": "DROP TABLE Employees"}
    monkeypatch.setattr(Config, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(Config, "LLM_MODEL", "test-model:1b")
    monkeypatch.setattr(Config, "LLM_API_KEY", TOKEN)
    monkeypatch.setattr(Config, "LLM_BASE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(Config, "LLM_MAX_RETRIES", 2)
    monkeypatch.setattr(Config, "LLM_BACKOFF_SECONDS", 0.01)
    yield FakeOllama
    srv.shutdown()


@pytest.fixture()
def mgr(tmp_path):
    m = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    indexer.set_manager(m)
    yield m
    indexer.set_manager(None)


def _session(mgr):
    app_module.app.config["TESTING"] = True
    c = app_module.app.test_client()
    name = f"wire_{uuid.uuid4().hex[:8]}"
    assert c.post("/api/auth/register", json={"username": name, "email": f"{name}@example.com", "password": "password123"}).get_json()["ok"]
    from models import AppUser, get_session
    db = get_session()
    uid = db.query(AppUser).filter_by(username=name).first().id
    db.close()
    body = c.post("/api/connect", json={"db_type": "sqlite"}).get_json()
    assert body["ok"], body
    mgr.wait(uid, indexer.make_connection_key(uid, "sqlite", sqlite_name="demo_company.db"))
    return c


def _count_employees(c):
    r = c.post("/api/chat", json={"message": "How many employees are in each department?"}).get_json()
    return sum(int(row[r["columns"].index("headcount")] if isinstance(row, list) else row["headcount"]) for row in r["rows"])


def test_full_flow_over_the_local_wire(ollama, mgr):
    c = _session(mgr)
    r = c.post("/api/chat", json={"message": "How many employees are in each department?"})
    body = r.get_json()
    assert r.status_code == 200 and body["ok"], body
    assert "Departments" in body["sql"] and body["rows"], body
    assert body["chart"] and body["chart"]["type"] in ("bar", "pie") and len(body["chart"]["labels"]) == len(body["rows"])
    assert body["summary"].startswith(f"{len(body['rows'])} rows returned.") and "Highest headcount" in body["summary"]
    sent = [x for x in ollama.requests if x["path"] == "/api/chat"]
    assert sent and all(x["auth"] == f"Bearer {TOKEN}" for x in sent)
    assert all(x["body"]["model"] == "test-model:1b" and x["body"]["options"]["num_ctx"] == Config.LLM_NUM_CTX
               and x["body"]["options"]["temperature"] == 0 and x["body"]["stream"] is False for x in sent)
    assert "reasoning" not in json.dumps(body)  # the model's reasoning channel never reaches the user
    conv = c.get("/api/conversations").get_json()
    assert conv["ok"] and conv["conversations"], conv


def test_write_attempts_through_chat_are_blocked_and_change_nothing(ollama, mgr):
    c = _session(mgr)
    before = _count_employees(c)
    for q in ("Please delete all employees", "drop the employees table"):
        r = c.post("/api/chat", json={"message": q})
        body = r.get_json()
        assert not body.get("ok") or not body.get("rows"), body
        assert "DELETE" not in json.dumps(body.get("rows", [])).upper()
    assert _count_employees(c) == before


def test_transient_runtime_errors_are_retried(ollama, mgr):
    c = _session(mgr)
    ollama.fail_next = [503]
    body = c.post("/api/chat", json={"message": "How many employees are in each department?"}).get_json()
    assert body["ok"] and body["rows"], body


def test_auth_errors_are_classified_and_never_leak_the_token(ollama, mgr):
    c = _session(mgr)
    ollama.fail_next = [401, 401, 401, 401]
    r = c.post("/api/chat", json={"message": "How many employees are in each department?"})
    assert TOKEN not in r.get_data(as_text=True)
    body = r.get_json()
    assert r.status_code == 503 and body["llm_error"] == "auth" and "access token" in body["error"]
    assert "Unexpected error" not in body["error"]


def test_local_runtime_timeout_is_bounded(monkeypatch):
    class Slow(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            time.sleep(3)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(Config, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(Config, "LLM_BASE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(Config, "LLM_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(Config, "LLM_MAX_RETRIES", 0)
    t = time.perf_counter()
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("hello")
    assert time.perf_counter() - t < 3 and e.value.kind == "unavailable"
    srv.shutdown()


def test_non_local_endpoint_is_refused_before_any_request(monkeypatch, ollama):
    monkeypatch.setattr(Config, "LLM_BASE_URL", "https://api.example-ai-cloud.com")
    assert not llm_engine.llm_configured()
    assert any("not a local endpoint" in p for p in llm_engine.validate_config())
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("hello")
    assert e.value.kind == "config" and not ollama.requests


def test_disabled_model_counts_as_not_configured(monkeypatch):
    monkeypatch.setattr(Config, "LLM_PROVIDER", "none")
    monkeypatch.setattr(Config, "EMBEDDING_PROVIDER", "auto")
    assert not llm_engine.llm_configured()
    assert embeddings.get_provider().kind == "local"
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("x")
    assert e.value.kind == "config"
