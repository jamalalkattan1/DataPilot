"""Engine behaviour around a scripted local provider: retries, non-retryable errors, token redaction, usage accounting and
configuration validation. These test our client code, not a model."""
import pytest

from config import Config
from core import llm_engine, llm_providers

TOKEN = "local-gateway-token-abcdefghijklmnopqrstuvwxyz0123"


class Scripted(llm_providers.Provider):
    name = "ollama"

    def __init__(self, script):
        super().__init__("scripted:1b")
        self.script, self.calls = list(script), 0

    def configured(self):
        return True

    def validate(self):
        return []

    def complete(self, messages, *, json_mode=False, max_tokens=None, stream=None):
        self.calls += 1
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return llm_providers.Completion(text=step, provider=self.name, model=self.model, prompt_tokens=1000, output_tokens=200,
                                        latency_ms=50.0)


def err(kind, retryable=False, retry_after=None):
    return llm_providers.LLMError(kind, f"Local LLM call failed ({kind}) token={TOKEN}", retryable=retryable, retry_after=retry_after)


@pytest.fixture()
def fake(monkeypatch):
    monkeypatch.setattr(Config, "LLM_API_KEY", TOKEN)
    monkeypatch.setattr(Config, "LLM_MAX_RETRIES", 3)
    sleeps = []
    monkeypatch.setattr(llm_engine, "_sleep", sleeps.append)

    def install(script):
        f = Scripted(script)
        monkeypatch.setattr(llm_engine, "make_provider", lambda spec: f)
        llm_engine.reset_usage()
        return f, sleeps
    return install


def test_transient_errors_are_retried_with_backoff_and_retry_after(fake):
    f, sleeps = fake([err("unavailable", True), err("quota", True, retry_after=7), "SELECT 1"])
    assert llm_engine._generate("q") == "SELECT 1"
    assert f.calls == 3 and len(sleeps) == 2 and 5 <= sleeps[1] <= 9
    assert llm_engine.get_usage()["retries"] == 2


def test_auth_errors_fail_fast_and_never_leak_the_token(fake):
    f, sleeps = fake([err("auth")])
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert e.value.kind == "auth" and f.calls == 1 and not sleeps
    assert TOKEN not in str(e.value) and "***" in str(e.value)


def test_retry_budget_is_bounded(fake):
    f, _ = fake([err("unavailable", True)] * 10)
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert f.calls == 4 and e.value.kind == "unavailable"


def test_blocked_network_is_reported_as_blocked_not_retried(fake):
    f, _ = fake([err("blocked")])
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("q")
    assert e.value.kind == "blocked" and f.calls == 1


def test_usage_and_local_compute_accounting(fake):
    fake(["a", "b"])
    llm_engine._generate("x")
    llm_engine._generate("y")
    u = llm_engine.get_usage()
    assert u["calls"] == 2 and u["prompt_tokens"] == 2000 and u["output_tokens"] == 400 and u["latency_ms"] == 100.0
    assert u["providers"] == ["ollama:scripted:1b", "ollama:scripted:1b"]


def test_no_cost_is_invented_for_local_models(fake):
    fake(["a"])
    llm_engine._generate("x")
    assert "cost_usd" not in llm_engine.get_usage() and "cost_usd" not in llm_engine.process_totals()


def test_empty_answer_is_a_bad_response(fake):
    fake([err("bad_response")])
    with pytest.raises(llm_engine.LLMError) as e:
        llm_engine._generate("x")
    assert e.value.kind == "bad_response"


def test_config_validation(monkeypatch):
    monkeypatch.setattr(Config, "LLM_BASE_URL", "not a url")
    assert any("http(s) URL" in p for p in llm_engine.validate_config())
    monkeypatch.setattr(Config, "LLM_BASE_URL", "https://api.example-ai-cloud.com")
    assert any("not a local endpoint" in p for p in llm_engine.validate_config())
    monkeypatch.setattr(Config, "LLM_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(Config, "LLM_MODEL", "")
    assert any("LLM_MODEL" in p for p in llm_engine.validate_config())
    monkeypatch.setattr(Config, "LLM_MODEL", "qwen3:4b")
    monkeypatch.setattr(Config, "LLM_NUM_CTX", 1024)
    assert any("LLM_NUM_CTX" in p for p in llm_engine.validate_config())
    monkeypatch.setattr(Config, "LLM_NUM_CTX", 8192)
    assert llm_engine.validate_config() == []
