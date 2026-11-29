"""Local LLM layer: every model call goes to a model served on infrastructure the organisation controls.

Two runtimes are supported behind one interface:
  ollama              Ollama's native API (/api/chat): per-request context size, separated reasoning, model management
  openai_compatible   any self-hosted /chat/completions server (llama.cpp server, vLLM)

There is no external AI provider and no external fallback. An endpoint is accepted only if it is local: a loopback or private
(RFC 1918 / link-local / unique-local) address, `localhost`, or a host named in LOCAL_LLM_ALLOWED_HOSTS (e.g. the organisation's
central inference host). Anything else is a `config` error before a request is sent, and is checked again at call time.

Each provider turns one request into a normalised `Completion` (text, token usage, finish reason, latency) or raises `LLMError`
with a classified `kind`:

  config        missing/invalid configuration, a non-local endpoint, or a model that is not installed (never retried)
  auth          401/403 from a protected local endpoint (never retried)
  quota         429 from a local gateway that rate-limits (retried within the backoff cap)
  unavailable   the local runtime is not reachable, timed out, or returned 5xx (retried)
  bad_request   the runtime rejected the payload (never retried)
  bad_response  no usable text came back (never retried)
  incomplete    the model stopped at its token limit before finishing (retried once with a larger completion budget)
  context_overflow  the prompt does not fit the model's context window (never retried; nothing is answered)

Messages never contain an API key. Responses are complete before they are returned: a caller never sees partial SQL.
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse


class LLMError(RuntimeError):
    """Model call failed. `kind` is one of the kinds in the module docstring. Messages never contain an API key."""

    def __init__(self, kind: str, message: str, *, retryable: bool = False, retry_after: float | None = None,
                 scope: str | None = None, provider: str = "", model: str = ""):
        super().__init__(message)
        self.kind, self.retryable, self.retry_after, self.scope = kind, retryable, retry_after, scope
        self.provider, self.model = provider, model


@dataclass
class Completion:
    text: str
    provider: str
    model: str
    prompt_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    finish_reason: str | None = None
    latency_ms: float = 0.0
    streamed: bool = False
    extra: dict = field(default_factory=dict)


def redact(text, secrets) -> str:
    text = str(text)
    for s in secrets:
        if s and len(s) >= 8:
            text = text.replace(s, "***")
    text = re.sub(r"(key=)[A-Za-z0-9._-]{12,}", r"\1***", text)
    return re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._-]{8,}", r"\1***", text)


def _seconds(value) -> float | None:
    """'37s', '1.5', '2m3.5s', '10h39m48.8s' -> seconds."""
    if value is None:
        return None
    s = str(value).strip()
    try:
        return float(s)
    except ValueError:
        pass
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m(?!s))?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?", s)
    if not m or not any(m.groups()):
        return None
    h, mi, se, ms = (float(g) if g else 0.0 for g in m.groups())
    return h * 3600 + mi * 60 + se + ms / 1000


def strip_reasoning(text: str) -> str:
    """Removes reasoning that a model wrote into its answer: a leading <think>...</think> block, or (models that always reason,
    e.g. qwen3 with thinking disabled) everything up to a closing </think> without an opening tag. An unclosed block means the
    answer never started, so nothing usable remains."""
    text = text or ""
    text = re.sub(r"(?s)^\s*<think>.*?</think>", "", text)
    if re.match(r"(?s)^\s*<think>", text):
        return ""
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    return text.strip()


def endpoint_is_local(url: str, allowed_hosts=(), policy: str | None = None) -> bool:
    """True for loopback / private / link-local addresses, `localhost`, and hosts listed explicitly. Other host names are refused
    rather than resolved: a name can point anywhere, so a central inference host must be listed by name.
    `policy` (default: Config.LLM_ENDPOINT_POLICY): "private" (current behaviour: loopback, private and link-local networks) or
    "loopback" (stricter, ADR-010 proposal: only this machine and explicitly listed hosts)."""
    host = (urlparse(url or "").hostname or "").lower()
    if not host:
        return False
    if host == "localhost" or host in {h.strip().lower() for h in allowed_hosts if h and h.strip()}:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if policy is None:
        try:
            from config import Config
            policy = getattr(Config, "LLM_ENDPOINT_POLICY", "private")
        except Exception:  # noqa: BLE001
            policy = "private"
    if str(policy).lower() == "loopback":
        return ip.is_loopback
    return ip.is_loopback or ip.is_private or ip.is_link_local


class Provider:
    """Interface every provider implements. `complete` takes chat messages ([{"role": "system"|"user"|"assistant", "content"}])."""
    name = "base"

    def __init__(self, model: str):
        self.model = model

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model}"

    def configured(self) -> bool:
        raise NotImplementedError

    def validate(self) -> list:
        raise NotImplementedError

    def complete(self, messages: list, *, json_mode: bool = False, max_tokens: int | None = None,
                 stream: bool | None = None, temperature: float = 0.0,
                 seed: int | None = None) -> Completion:
        raise NotImplementedError

    def _error(self, kind, message, **kw) -> LLMError:
        return LLMError(kind, message, provider=self.name, model=self.model, **kw)


CHARS_PER_TOKEN_ESTIMATE = 4.0
TRUNCATION_RATIO = 0.6


class _LocalHTTPProvider(Provider):
    def __init__(self, model: str, *, base_url: str, api_key: str = "", timeout: float, allowed_hosts=()):
        super().__init__(model)
        self._base, self._key, self._timeout = (base_url or "").rstrip("/"), api_key or "", timeout
        self._allowed = tuple(allowed_hosts or ())

    def configured(self) -> bool:
        return bool(self._base) and endpoint_is_local(self._base, self._allowed) and bool(self.model)

    def validate(self) -> list:
        problems = []
        if not re.fullmatch(r"https?://[^\s/]+(/[^\s]*)?", self._base or ""):
            problems.append(f"LLM_BASE_URL must be an http(s) URL of the local model server (e.g. {self.example_url})")
        elif not endpoint_is_local(self._base, self._allowed):
            problems.append("LLM_BASE_URL is not a local endpoint. DataPilot only uses models on loopback/private addresses or hosts "
                            "listed in LOCAL_LLM_ALLOWED_HOSTS; external AI services are not supported.")
        if not self.model:
            problems.append("LLM_MODEL is not set")
        return problems

    def _post(self, path: str, payload: dict) -> dict:
        import urllib.error
        import urllib.request
        if not self._base:
            raise self._error("config", "LLM_BASE_URL is not set.")
        if not endpoint_is_local(self._base, self._allowed):
            raise self._error("config", "Refused: LLM_BASE_URL is not a local endpoint (no request sent).")
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        try:
            req = urllib.request.Request(self._base + path, json.dumps(payload).encode(), headers)
            with urllib.request.urlopen(req, timeout=self._timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001 - the status code alone classifies the error
                pass
            low = body.lower()
            retry_after = _seconds((exc.headers or {}).get("Retry-After")) if getattr(exc, "headers", None) is not None else None
            if exc.code in (401, 403):
                raise self._error("auth", "Local LLM call failed (auth).") from None
            if exc.code == 404 and "not found" in low:
                raise self._error("config", f"Model '{self.model}' is not installed on the local model server "
                                  f"(install it with: ollama pull {self.model}).") from None
            if exc.code == 429:
                raise self._error("quota", "Local LLM call failed (quota).", retryable=True, scope="unknown", retry_after=retry_after) from None
            if exc.code >= 500:
                raise self._error("unavailable", "Local LLM call failed (unavailable).", retryable=True, retry_after=retry_after) from None
            if "context" in low and ("exceed" in low or "too long" in low or "n_ctx" in low):
                raise self._error("context_overflow", "Local LLM call failed (context_overflow): the prompt is larger than the "
                                  "server's context window.") from None
            raise self._error("bad_request", "Local LLM call failed (bad_request).") from None
        except (TimeoutError, socket.timeout):
            # not retried: the same request on the same host takes as long again (measured: 3 x 300 s for one index batch)
            raise self._error("unavailable", f"Local LLM call failed (unavailable): no answer within LLM_TIMEOUT_SECONDS={self._timeout:g} "
                              "(the model is too slow for this request on this host).", retryable=False) from None
        except (urllib.error.URLError, OSError) as exc:
            if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
                raise self._error("unavailable", f"Local LLM call failed (unavailable): no answer within LLM_TIMEOUT_SECONDS="
                                  f"{self._timeout:g}.", retryable=False) from None
            raise self._error("unavailable", "Local LLM call failed (unavailable): the local model server did not answer.",
                              retryable=True) from None
        except ValueError:
            raise self._error("bad_response", "Local LLM call failed (bad_response).") from None

    def _check_truncation(self, messages: list, reported: int) -> None:
        estimated = sum(len(str(m.get("content", ""))) for m in messages) / CHARS_PER_TOKEN_ESTIMATE
        if reported and estimated >= 1000 and reported < TRUNCATION_RATIO * estimated:
            # Ollama (and some llama.cpp setups) silently drop the start of a prompt longer than the context window and still answer
            # with HTTP 200: measured 2,050 prompt tokens reported for a ~6,400-token prompt. Answering from a truncated schema is
            # never acceptable, so this is an error.
            raise self._error("context_overflow", f"The local LLM server kept only {reported} of about {int(estimated)} prompt tokens "
                              "(its context window is too small; raise LLM_NUM_CTX / --ctx-size). Nothing was answered.")


class OllamaProvider(_LocalHTTPProvider):
    """Ollama's native API. The context window is sent with every request (`num_ctx`), so a long schema prompt is never silently
    cut to the server default; reasoning models return their reasoning separately (`think`), and it is never part of the answer."""
    name = "ollama"
    example_url = "http://127.0.0.1:11434"

    _capabilities: dict = {}  # (base_url, model) -> capability list, read once from /api/show

    def __init__(self, model: str, *, base_url: str, timeout: float, num_ctx: int = 8192, think="auto",
                 keep_alive: str = "30m", api_key: str = "", allowed_hosts=()):
        super().__init__(model, base_url=base_url, api_key=api_key, timeout=timeout, allowed_hosts=allowed_hosts)
        self.num_ctx, self.think, self.keep_alive = int(num_ctx), think, keep_alive

    def _think_flag(self) -> bool | None:
        """`auto`: True for models with the "thinking" capability (their reasoning then arrives in a separate field), otherwise no
        flag at all (a non-reasoning model rejects it)."""
        if isinstance(self.think, bool):
            return self.think
        value = str(self.think).strip().lower()
        if value in ("true", "1", "yes", "on"):
            return True
        if value in ("false", "0", "no", "off"):
            return False
        key = (self._base, self.model)
        if key not in self._capabilities:
            try:
                self._capabilities[key] = self._post("/api/show", {"model": self.model}).get("capabilities") or []
            except LLMError:
                return None  # unknown: send no flag; any reasoning written into the answer is still removed
        return True if "thinking" in self._capabilities[key] else None

    def complete(self, messages, *, json_mode=False, max_tokens=None, stream=None, temperature=0.0, seed=None) -> Completion:
        estimated = sum(len(str(m.get("content", ""))) for m in messages) / CHARS_PER_TOKEN_ESTIMATE
        budget = int(max_tokens or 0)
        if estimated + budget > self.num_ctx:
            raise self._error("context_overflow", f"The prompt (~{int(estimated)} tokens) plus the answer budget ({budget}) does not "
                              f"fit the model's context window LLM_NUM_CTX={self.num_ctx}. Nothing was sent.")
        options = {"num_ctx": self.num_ctx, "temperature": float(temperature or 0)}
        if seed is not None:
            options["seed"] = int(seed)  # reproducible sampling (self-consistency candidates)
        if max_tokens:
            options["num_predict"] = int(max_tokens)
        payload = {"model": self.model, "messages": messages, "stream": False, "options": options, "keep_alive": self.keep_alive}
        think = self._think_flag()
        if think is not None:
            payload["think"] = think
        if json_mode:
            payload["format"] = "json"
        t0 = time.perf_counter()
        data = self._post("/api/chat", payload)
        msg = data.get("message") or {}
        text = msg.get("content")
        if text is None:
            raise self._error("bad_response", "The local LLM returned no text.")
        reported = int(data.get("prompt_eval_count") or 0)
        self._check_truncation(messages, reported)
        if data.get("done_reason") == "length":
            raise self._error("incomplete", "The local LLM stopped at its token limit before finishing.", retryable=True)
        clean = strip_reasoning(text)
        if not clean:
            raise self._error("bad_response", "The local LLM returned no answer text.")
        thinking = msg.get("thinking") or ""
        return Completion(text=clean, provider=self.name, model=self.model, prompt_tokens=reported,
                          output_tokens=int(data.get("eval_count") or 0), reasoning_tokens=int(len(thinking) / CHARS_PER_TOKEN_ESTIMATE),
                          finish_reason=data.get("done_reason"), latency_ms=(time.perf_counter() - t0) * 1000,
                          extra={"load_ms": round((data.get("load_duration") or 0) / 1e6), "eval_ms": round((data.get("eval_duration") or 0) / 1e6)})


class OpenAICompatibleProvider(_LocalHTTPProvider):
    """A self-hosted /chat/completions server (llama.cpp server, vLLM). Same locality rule as Ollama."""
    name = "openai_compatible"
    example_url = "http://127.0.0.1:8080/v1"

    def complete(self, messages, *, json_mode=False, max_tokens=None, stream=None, temperature=0.0, seed=None) -> Completion:
        payload = {"model": self.model, "messages": messages, "temperature": float(temperature or 0)}
        if seed is not None:
            payload["seed"] = int(seed)
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        t0 = time.perf_counter()
        data = self._post("/chat/completions", payload)
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise self._error("bad_response", "The local LLM returned no text.") from None
        usage = data.get("usage") or {}
        self._check_truncation(messages, int(usage.get("prompt_tokens") or 0))
        if choice.get("finish_reason") == "length":
            raise self._error("incomplete", "The local LLM stopped at its token limit before finishing.", retryable=True)
        return Completion(text=strip_reasoning(text or ""), provider=self.name, model=self.model,
                          prompt_tokens=int(usage.get("prompt_tokens") or 0), output_tokens=int(usage.get("completion_tokens") or 0),
                          finish_reason=choice.get("finish_reason"), latency_ms=(time.perf_counter() - t0) * 1000)
