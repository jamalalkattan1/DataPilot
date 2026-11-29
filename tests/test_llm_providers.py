"""Local provider layer (Ollama native API, OpenAI-compatible self-hosted servers, local fallback, inference slots) against a fake
local HTTP server. These test DataPilot's client code - request format, reasoning removal, truncation detection, retries, endpoint
locality, refusal of external services, fair concurrency, redaction - not any model's accuracy."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from config import Config
from core import llm_engine, llm_providers, local_models

TOKEN = "local-gateway-token-abcdefghijklmnopqrstuvwxyz0123"


class Fake(BaseHTTPRequestHandler):
    """Per-model scripts: each step is a dict (an Ollama /api/chat or OpenAI /chat/completions reply) or an int HTTP status, or a
    (status, headers) tuple. When a model's script is empty the reply is a plain OK answer."""
    scripts: dict = {}
    requests: list = []
    delay = 0.0

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/api/show":  # capability lookup (not a model call; not recorded)
            caps = ["completion", "thinking"] if body.get("model") == "main:4b" else ["completion"]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"capabilities": caps}).encode())
            return
        type(self).requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        if type(self).delay:
            time.sleep(type(self).delay)
        script = type(self).scripts.setdefault(body.get("model"), [])
        step = script.pop(0) if script else None
        if isinstance(step, (int, tuple)):
            code, headers = step if isinstance(step, tuple) else (step, {})
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(json.dumps({"error": f"model '{body.get('model')}' not found" if code == 404 else f"fake {code}"}).encode())
            return
        prompt = "".join(m.get("content", "") for m in body.get("messages", []))
        if self.path == "/api/chat":
            out = {"message": {"role": "assistant", "content": "SELECT 1", "thinking": "let me think"}, "done_reason": "stop",
                   "prompt_eval_count": len(prompt) // 4, "eval_count": 7}
        else:
            out = {"choices": [{"message": {"content": "SELECT 1"}, "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": len(prompt) // 4, "completion_tokens": 3}}
        if isinstance(step, dict):
            out.update(step)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(out).encode())

    def log_message(self, *a):
        pass


@pytest.fixture()
def srv(monkeypatch):
    s = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    Fake.scripts, Fake.requests, Fake.delay = {}, [], 0.0
    monkeypatch.setattr(Config, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(Config, "LLM_MODEL", "main:4b")
    monkeypatch.setattr(Config, "LLM_BASE_URL", f"http://127.0.0.1:{s.server_port}")
    monkeypatch.setattr(Config, "LLM_MAX_RETRIES", 3)
    monkeypatch.setattr(Config, "LLM_NUM_CTX", 8192)
    sleeps = []
    monkeypatch.setattr(llm_engine, "_sleep", sleeps.append)
    llm_engine.reset_usage()
    Fake.sleeps = sleeps
    yield Fake
    s.shutdown()


def test_ollama_request_carries_context_size_reasoning_channel_and_returns_the_answer(srv):
    assert llm_engine._generate("question") == "SELECT 1"
    b = srv.requests[-1]["body"]
    assert srv.requests[-1]["path"] == "/api/chat" and b["model"] == "main:4b" and b["stream"] is False
    assert b["options"]["num_ctx"] == 8192 and b["options"]["temperature"] == 0 and b["think"] is True and b["keep_alive"]


def test_sampled_candidates_carry_a_seed_and_the_main_answer_does_not(srv):
    llm_engine.generate_rag_sql("q", "ctx", "sqlite", [], temperature=0.7, seed=3)
    o = srv.requests[-1]["body"]["options"]
    assert o["temperature"] == 0.7 and o["seed"] == 3
    llm_engine.generate_rag_sql("q", "ctx", "sqlite", [])
    assert "seed" not in srv.requests[-1]["body"]["options"]


def test_thinking_flag_follows_the_model_capability_unless_forced(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_THINK", "auto")
    llm_providers.OllamaProvider._capabilities.clear()
    llm_engine._generate("q")
    monkeypatch.setattr(Config, "LLM_MODEL", "coder:3b")  # no "thinking" capability: the flag is not sent at all
    llm_engine._generate("q")
    monkeypatch.setattr(Config, "LLM_THINK", "false")
    llm_engine._generate("q")
    assert [r["body"].get("think", "absent") for r in srv.requests] == [True, "absent", False]


def test_reasoning_written_into_the_answer_is_removed(srv):
    srv.scripts["main:4b"] = [{"message": {"content": "We need to count rows.\nSo the query is simple.\n</think>\n\nSELECT COUNT(*) FROM t"}}]
    assert llm_engine._generate("q") == "SELECT COUNT(*) FROM t"


def test_an_answer_that_never_left_its_reasoning_block_is_not_an_answer(srv):
    srv.scripts["main:4b"] = [{"message": {"content": "<think>still thinking"}}] * 4
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert e.value.kind == "bad_response"


def test_stop_at_token_limit_is_retried_once_with_a_bigger_budget(srv):
    srv.scripts["main:4b"] = [{"done_reason": "length"}, {}]
    assert llm_engine.complete([{"role": "user", "content": "q"}], max_tokens=1000) == "SELECT 1"
    assert [r["body"]["options"].get("num_predict") for r in srv.requests] == [1000, 2000]


def test_stop_at_token_limit_twice_is_an_error_never_partial_sql(srv):
    srv.scripts["main:4b"] = [{"done_reason": "length"}] * 5
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine.complete([{"role": "user", "content": "q"}], max_tokens=1000)
    assert e.value.kind == "incomplete" and len(srv.requests) == 2


def test_silent_prompt_truncation_by_the_server_is_detected(srv):
    srv.scripts["main:4b"] = [{"prompt_eval_count": 2048}]
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("schema text " * 2500)  # ~7,500 tokens sent, the server says it read 2,048
    assert e.value.kind == "context_overflow"


def test_a_prompt_that_cannot_fit_the_context_is_refused_before_sending(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_NUM_CTX", 2048)
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("x" * 20000)
    assert e.value.kind == "context_overflow" and not srv.requests


def test_a_model_that_is_not_installed_is_a_config_error_with_the_install_command(srv):
    srv.scripts["main:4b"] = [404]
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert e.value.kind == "config" and "ollama pull main:4b" in str(e.value) and len(srv.requests) == 1


def test_runtime_errors_are_retried_with_backoff_and_the_stated_wait(srv):
    srv.scripts["main:4b"] = [503, (429, {"Retry-After": "7"}), {}]
    assert llm_engine._generate("q") == "SELECT 1"
    assert len(srv.requests) == 3 and len(srv.sleeps) == 2 and 5 <= srv.sleeps[1] <= 9
    assert llm_engine.get_usage()["retries"] == 2


def test_retry_budget_is_bounded(srv):
    srv.scripts["main:4b"] = [500] * 10
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert e.value.kind == "unavailable" and len(srv.requests) == 4


def test_auth_error_is_not_retried_and_the_token_never_appears(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_API_KEY", TOKEN)
    srv.scripts["main:4b"] = [401]
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert e.value.kind == "auth" and len(srv.requests) == 1 and TOKEN not in str(e.value)
    assert srv.requests[0]["auth"] == f"Bearer {TOKEN}"
    assert llm_providers.redact(f"Authorization: Bearer {TOKEN}", []) == "Authorization: Bearer ***"


@pytest.mark.parametrize("url,allowed,local", [
    ("http://127.0.0.1:11434", (), True), ("http://localhost:11434", (), True), ("http://[::1]:8080/v1", (), True),
    ("http://10.0.4.7:11434", (), True), ("http://192.168.1.20:8080/v1", (), True), ("http://172.20.0.5:11434", (), True),
    ("http://inference.corp.local:11434", ("inference.corp.local",), True),
    ("http://inference.corp.local:11434", (), False), ("https://api.groq.com/openai/v1", (), False),
    ("https://generativelanguage.googleapis.com", (), False), ("http://8.8.8.8:11434", (), False), ("not a url", (), False)])
def test_endpoint_locality_rule(url, allowed, local):
    assert llm_providers.endpoint_is_local(url, allowed) is local


@pytest.mark.parametrize("spec", ["gemini", "groq", "groq:fallback", "openai", "anthropic"])
def test_external_ai_services_are_refused_by_name(spec):
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine.make_provider(spec)
    assert e.value.kind == "config" and "local models only" in str(e.value)


def test_an_external_fallback_is_a_configuration_error(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_FALLBACK_PROVIDERS", "groq")
    assert any("external AI service" in p for p in llm_engine.validate_config())


def test_a_local_fallback_model_is_used_only_when_the_first_is_unavailable(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_FALLBACK_PROVIDERS", "ollama:small:1b")
    monkeypatch.setattr(Config, "LLM_FALLBACK_ON", "unavailable")
    srv.scripts["main:4b"] = [503] * 4
    assert llm_engine._generate("q") == "SELECT 1"
    assert [r["body"]["model"] for r in srv.requests][-1] == "small:1b"
    assert llm_engine.get_usage()["fallbacks"] == 1


def test_auth_failure_never_triggers_the_fallback(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_FALLBACK_PROVIDERS", "ollama:small:1b")
    srv.scripts["main:4b"] = [403]
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert e.value.kind == "auth" and all(r["body"]["model"] == "main:4b" for r in srv.requests)


def test_openai_compatible_local_server(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_PROVIDER", "openai_compatible")
    assert llm_engine._generate("q") == "SELECT 1"
    assert srv.requests[-1]["path"] == "/chat/completions" and srv.requests[-1]["body"]["temperature"] == 0
    srv.scripts["main:4b"] = [{"usage": {"prompt_tokens": 2050}}]
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("schema " * 4000)
    assert e.value.kind == "context_overflow"


def test_inference_slots_bound_concurrency_and_keep_tenants_fair(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(Config, "LLM_TENANT_MAX_CONCURRENCY", 1)
    srv.delay = 0.3
    active, peak, done, lock = {"A": 0, "B": 0, "all": 0}, {"A": 0, "B": 0, "all": 0}, [], threading.Lock()
    real = llm_providers.OllamaProvider.complete

    def tracked(self, *a, **kw):
        t = local_models.current_tenant()
        with lock:
            active[t] += 1
            active["all"] += 1
            peak[t], peak["all"] = max(peak[t], active[t]), max(peak["all"], active["all"])
        try:
            return real(self, *a, **kw)
        finally:
            with lock:
                active[t] -= 1
                active["all"] -= 1

    monkeypatch.setattr(llm_providers.OllamaProvider, "complete", tracked)

    def ask(tenant):
        with local_models.tenant_scope(tenant):
            llm_engine.reset_usage()
            llm_engine._generate("q")
        done.append((tenant, time.perf_counter()))
    threads = [threading.Thread(target=ask, args=("A",)) for _ in range(4)] + [threading.Thread(target=ask, args=("B",))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(done) == 5 and peak["A"] == 1 and peak["B"] == 1 and peak["all"] <= 2
    b_done = next(ts for tn, ts in done if tn == "B")
    assert b_done < max(ts for tn, ts in done if tn == "A")  # B was not starved behind A's queue


def test_a_full_queue_is_refused_clearly_instead_of_piling_up(srv, monkeypatch):
    monkeypatch.setattr(Config, "LLM_MAX_CONCURRENCY", 1)
    monkeypatch.setattr(Config, "LLM_QUEUE_TIMEOUT_SECONDS", 0.2)
    srv.delay = 1.0
    errors = []

    def ask():
        llm_engine.reset_usage()
        try:
            llm_engine._generate("q")
        except llm_engine.LLMError as exc:
            errors.append(exc)
    with local_models.tenant_scope("T"):
        t1 = threading.Thread(target=ask)
        t1.start()
        time.sleep(0.1)
        ask()
        t1.join(10)
    assert len(errors) == 1 and errors[0].kind == "unavailable" and "busy" in str(errors[0])


def test_local_compute_is_accounted(srv):
    before = llm_engine.process_totals()
    llm_engine._generate("q")
    after = llm_engine.process_totals()
    assert after["calls"] == before["calls"] + 1 and after["inference_ms"] >= before["inference_ms"]
    assert "ollama:main:4b" in after["by_provider"] and "cost_usd" not in after


def test_retry_delay_parsing():
    assert llm_providers._seconds("37s") == 37 and llm_providers._seconds("1.5") == 1.5
    assert llm_providers._seconds("2m3.5s") == 123.5 and llm_providers._seconds("450ms") == 0.45
    assert llm_providers._seconds("soon") is None
