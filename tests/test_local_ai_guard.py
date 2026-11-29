"""P-31 / P-44 (ADR-010/011, N-08): local-only AI guards. ST-AI-01 ... ST-AI-04 (unit level; offline proof is Phase 11)."""
import json

import pytest

from config import Config
from core import llm_engine, llm_providers, local_models
from core.ai import registry


@pytest.fixture(autouse=True)
def _clear_cache():
    registry.clear_runtime_cache()
    yield
    registry.clear_runtime_cache()


# ST-AI-01: cloud model names are refused even through the local endpoint
@pytest.mark.parametrize("name", ["gpt-oss:120b-cloud", "qwen3-coder:480b-cloud", "gemma4:cloud", "deepseek-v3.1:671b-cloud",
                                  "GPT-OSS:20B-CLOUD"])
def test_st_ai_01_cloud_model_names_are_refused(name, monkeypatch):
    monkeypatch.setattr(Config, "LLM_BASE_URL", "http://127.0.0.1:11434")
    assert registry.is_cloud_model_name(name)
    with pytest.raises(llm_engine.LLMError) as exc:
        llm_engine.make_provider(f"ollama:{name}")
    assert "cloud-hosted" in str(exc.value)
    with pytest.raises(llm_engine.LLMError):
        llm_engine.make_provider(f"openai_compatible:{name}")


@pytest.mark.parametrize("name", ["qwen2.5-coder:3b", "qwen3:4b", "llama3.2:3b", "cloudberry-7b:q4", "hf.co/org/model:Q4_K_M"])
def test_local_model_names_are_not_mistaken_for_cloud(name):
    assert not registry.is_cloud_model_name(name)


# ST-AI-02: external providers stay refused (existing behaviour, re-asserted)
@pytest.mark.parametrize("spec", ["gemini", "groq:llama", "openai", "anthropic:claude", "bedrock", "azure"])
def test_st_ai_02_external_providers_refused(spec):
    with pytest.raises(llm_engine.LLMError) as exc:
        llm_engine.make_provider(spec)
    assert "external" in str(exc.value).lower() or "unknown" in str(exc.value).lower()


# ST-AI-03: registry enforcement in production; development keeps working with a warning
def test_st_ai_03_production_refuses_unregistered_and_non_commercial_models(monkeypatch):
    monkeypatch.setattr(Config, "PRODUCTION", True)
    with pytest.raises(registry.ModelPolicyError):
        registry.check_model("some-unregistered:7b")
    with pytest.raises(registry.ModelPolicyError) as exc:
        registry.check_model("qwen2.5-coder:3b")
    assert "commercial" in exc.value.reason
    assert registry.check_model("qwen3:4b")["commercial"] is True


def test_st_ai_03_development_allows_with_warning(monkeypatch, caplog):
    monkeypatch.setattr(Config, "PRODUCTION", False)
    assert registry.check_model("some-unregistered:7b") is None
    assert registry.check_model("qwen2.5-coder:3b")["commercial"] is False
    assert any("not in the approved" in r.message or "not licensed" in r.message for r in caplog.records)


def test_registry_file_extends_the_built_in_registry(tmp_path, monkeypatch):
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"phi4-mini:3.8b": {"licence": "MIT", "commercial": True, "evidence": "test"}}))
    monkeypatch.setattr(Config, "LOCAL_MODEL_REGISTRY_PATH", str(path))
    monkeypatch.setattr(Config, "PRODUCTION", True)
    assert registry.check_model("phi4-mini:3.8b")["licence"] == "MIT"


# ST-AI-04: a model the local runtime reports as remote is refused before any prompt is sent; the probe runs on the
# inference path only (creating a provider / health checks never touch the network)
def test_st_ai_04_runtime_remote_marker_refused(monkeypatch):
    monkeypatch.setattr(Config, "LLM_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(Config, "LLM_MODEL", "innocent-looking:7b")
    monkeypatch.setattr(local_models, "_call", lambda method, path, body=None, timeout=15.0:
                        {"modelfile": "...", "remote_host": "https://ollama.com:443", "remote_model": "x"})
    sent = []
    monkeypatch.setattr(llm_providers.OllamaProvider, "complete", lambda self, *a, **k: sent.append(a))
    with pytest.raises(llm_engine.LLMError) as exc:
        llm_engine.complete([{"role": "user", "content": "schema and question"}])
    assert "remote model" in str(exc.value) and exc.value.kind == "config"
    assert sent == []   # nothing was sent to the runtime


def test_runtime_local_model_passes(monkeypatch):
    monkeypatch.setattr(Config, "LLM_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(local_models, "_call", lambda method, path, body=None, timeout=15.0:
                        {"modelfile": "...", "details": {"format": "gguf", "quantization_level": "Q4_K_M"}})
    provider = llm_engine.make_provider("ollama:qwen3:4b")
    llm_engine._check_runtime_remote(provider)
    assert provider.model == "qwen3:4b"


def test_provider_creation_makes_no_network_call(monkeypatch):
    calls = []
    monkeypatch.setattr(local_models, "_call", lambda *a, **k: calls.append(a) or {})
    llm_engine.make_provider("ollama:qwen3:4b")
    llm_engine.provider_chain()
    llm_engine.llm_configured()
    assert calls == []


def test_unreachable_runtime_is_probed_at_most_once_per_window(monkeypatch):
    calls = []

    def boom(method, path, body=None, timeout=15.0):
        calls.append(timeout)
        raise llm_engine.LLMError("unavailable", "down")
    monkeypatch.setattr(local_models, "_call", boom)
    monkeypatch.setattr(Config, "LLM_TIMEOUT_SECONDS", 1.0)
    provider = llm_engine.make_provider("ollama:qwen3:4b")
    for _ in range(5):
        llm_engine._check_runtime_remote(provider)
    assert calls == [0.5]   # probed once, bounded by half the request timeout


# Endpoint policy (ADR-010): default unchanged; "loopback" mode restricts to this machine + allow-list
def test_endpoint_policy_default_keeps_private_networks():
    assert llm_providers.endpoint_is_local("http://192.168.1.20:11434", ()) is True


def test_endpoint_policy_loopback_mode(monkeypatch):
    monkeypatch.setattr(Config, "LLM_ENDPOINT_POLICY", "loopback")
    assert llm_providers.endpoint_is_local("http://127.0.0.1:11434", ()) is True
    assert llm_providers.endpoint_is_local("http://192.168.1.20:11434", ()) is False
    assert llm_providers.endpoint_is_local("http://gpu-box:11434", ("gpu-box",)) is True
    assert llm_providers.endpoint_is_local("https://api.openai.com", ()) is False


def test_development_warning_is_logged_once_per_model(monkeypatch, caplog):
    monkeypatch.setattr(Config, "PRODUCTION", False)
    for _ in range(5):
        registry.check_model("qwen2.5-coder:3b")
        registry.check_model("some-unregistered:7b")
    msgs = [r.message for r in caplog.records if r.name == "datapilot.ai.registry"]
    assert len(msgs) == 2
