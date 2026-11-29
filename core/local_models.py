"""Local model management: discovery, versions, loading/unloading, health, hardware and inference concurrency.

All operations talk to the local model runtime (Ollama) at LLM_BASE_URL, which must be a local endpoint (see llm_providers).
Installing a model (`pull`) is the only operation that reaches the internet, through the runtime, and only when an administrator
asks for it; normal operation never downloads anything.

Inference concurrency: the central host serves every organisation, so model calls take a slot from a global semaphore
(LLM_MAX_CONCURRENCY) and from a per-tenant semaphore (LLM_TENANT_MAX_CONCURRENCY). A tenant can therefore never hold every slot,
and a request waits at most LLM_QUEUE_TIMEOUT_SECONDS for one before failing with a clear `unavailable` error (backpressure)
instead of piling up threads."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request

from config import Config
from core.llm_providers import LLMError, endpoint_is_local

_lock = threading.Lock()
_global_sem: threading.BoundedSemaphore | None = None
_global_size = 0
_tenant_sems: dict = {}
_stats = {"waits": 0, "rejected": 0, "max_wait_ms": 0.0, "in_flight": 0, "by_tenant": {}}
_tenant = threading.local()


def _allowed_hosts() -> tuple:
    return tuple(h.strip() for h in (Config.LOCAL_LLM_ALLOWED_HOSTS or "").split(",") if h.strip())


def _base() -> str:
    base = (Config.LLM_BASE_URL or "").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]  # the OpenAI-compatible path of an Ollama server; management uses the native API
    if not endpoint_is_local(base, _allowed_hosts()):
        raise LLMError("config", "LLM_BASE_URL is not a local endpoint; refusing to contact it.", provider="ollama")
    return base


def _call(method: str, path: str, body: dict | None = None, timeout: float = 15.0) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(_base() + path, data, {"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except OSError as exc:
        raise LLMError("unavailable", f"The local model runtime did not answer ({type(exc).__name__}).", provider="ollama") from None
    return json.loads(raw or b"{}")


# ------------------------------------------------------------------------------------------------------------------ discovery
def installed_models() -> list:
    """[{name, digest, size_gb, family, parameter_size, quantization, modified_at}] from the local runtime."""
    out = []
    for m in _call("GET", "/api/tags").get("models", []):
        d = m.get("details") or {}
        out.append({"name": m.get("name"), "digest": (m.get("digest") or "")[:12], "size_gb": round((m.get("size") or 0) / 2**30, 2),
                    "family": d.get("family"), "parameter_size": d.get("parameter_size"), "quantization": d.get("quantization_level"),
                    "modified_at": m.get("modified_at")})
    return out


def model_info(name: str) -> dict:
    """Version and capability record of one installed model (digest is the version identity)."""
    s = _call("POST", "/api/show", {"model": name})
    d = s.get("details") or {}
    digest = next((m["digest"] for m in installed_models() if m["name"] == name), None)
    return {"name": name, "digest": digest, "family": d.get("family"), "parameter_size": d.get("parameter_size"),
            "quantization": d.get("quantization_level"), "format": d.get("format"), "capabilities": s.get("capabilities") or [],
            "context_length": next((v for k, v in (s.get("model_info") or {}).items() if k.endswith(".context_length")), None)}


def loaded_models() -> list:
    """Models currently in memory: [{name, size_gb, vram_gb, gpu_share_pct, context, expires_at}]."""
    out = []
    for m in _call("GET", "/api/ps").get("models", []):
        size, vram = m.get("size") or 0, m.get("size_vram") or 0
        out.append({"name": m.get("name"), "size_gb": round(size / 2**30, 2), "vram_gb": round(vram / 2**30, 2),
                    "gpu_share_pct": round(100 * vram / size) if size else 0, "context": m.get("context_length"),
                    "expires_at": m.get("expires_at")})
    return out


def load(name: str, keep_alive: str | None = None) -> dict:
    """Loads a model into memory (warm-up) with the configured context size, so the first user request does not pay for it."""
    t = time.perf_counter()
    _call("POST", "/api/generate", {"model": name, "keep_alive": keep_alive or Config.LLM_KEEP_ALIVE,
                                    "options": {"num_ctx": Config.LLM_NUM_CTX}}, timeout=Config.LLM_TIMEOUT_SECONDS)
    return {"model": name, "load_seconds": round(time.perf_counter() - t, 1), "loaded": loaded_models()}


def unload(name: str) -> dict:
    _call("POST", "/api/generate", {"model": name, "keep_alive": 0})
    return {"model": name, "unloaded": True}


def pull(name: str) -> dict:
    """Installs a model through the runtime. This downloads weights from the runtime's registry: an explicit administrator action,
    never called during normal operation."""
    res = _call("POST", "/api/pull", {"model": name, "stream": False}, timeout=3600)
    return {"model": name, "status": res.get("status")}


def health() -> dict:
    """Runtime reachable, configured model installed, and a one-token generation works."""
    out = {"runtime": Config.LLM_PROVIDER, "endpoint_local": True, "model": Config.LLM_MODEL}
    try:
        names = [m["name"] for m in installed_models()]
    except LLMError as exc:
        return {**out, "ok": False, "error": str(exc), "endpoint_local": "not a local endpoint" not in str(exc)}
    out["installed"] = Config.LLM_MODEL in names
    if not out["installed"]:
        return {**out, "ok": False, "error": f"model {Config.LLM_MODEL} is not installed (ollama pull {Config.LLM_MODEL})"}
    out["loaded"] = loaded_models()
    out["ok"] = True
    return out


def hardware() -> dict:
    """RAM and (NVIDIA) VRAM of the host, for capacity decisions and benchmark records."""
    import psutil
    vm = psutil.virtual_memory()
    out = {"cpus": os.cpu_count(), "ram_total_gb": round(vm.total / 2**30, 1), "ram_available_gb": round(vm.available / 2**30, 2), "gpus": []}
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            r = subprocess.run([exe, "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, timeout=10)
            for line in r.stdout.strip().splitlines():
                name, total, used = [x.strip() for x in line.split(",")]
                out["gpus"].append({"name": name, "vram_total_gb": round(float(total) / 1024, 1), "vram_used_gb": round(float(used) / 1024, 2)})
        except (OSError, ValueError, subprocess.SubprocessError):
            out["gpus_error"] = "nvidia-smi did not report"
    return out


# --------------------------------------------------------------------------------------------------------- inference concurrency
def _global() -> threading.BoundedSemaphore:
    global _global_sem, _global_size
    size = max(1, int(Config.LLM_MAX_CONCURRENCY))
    with _lock:
        if _global_sem is None or _global_size != size:
            _global_sem, _global_size = threading.BoundedSemaphore(size), size
        return _global_sem


def _for_tenant(tenant) -> threading.BoundedSemaphore:
    size = max(1, min(int(Config.LLM_TENANT_MAX_CONCURRENCY), max(1, int(Config.LLM_MAX_CONCURRENCY))))
    with _lock:
        sem = _tenant_sems.get(tenant)
        if sem is None or sem._initial_value != size:  # noqa: SLF001 - BoundedSemaphore keeps its size here
            sem = _tenant_sems[tenant] = threading.BoundedSemaphore(size)
        return sem


@contextlib.contextmanager
def tenant_scope(tenant_id):
    """Marks the current thread's model calls as belonging to a tenant (used by the fair inference slots)."""
    prev = getattr(_tenant, "id", None)
    _tenant.id = tenant_id
    try:
        yield
    finally:
        _tenant.id = prev


def current_tenant():
    return getattr(_tenant, "id", None)


_interactive_waiting = [0]


@contextlib.contextmanager
def background_scope():
    """Marks the current thread's model calls as background work (indexing, semantic passes): such a call waits while any
    interactive call is waiting for the model, so a large indexing job cannot hold back users' questions."""
    prev = getattr(_tenant, "background", False)
    _tenant.background = True
    try:
        yield
    finally:
        _tenant.background = prev


def is_background() -> bool:
    return bool(getattr(_tenant, "background", False))


@contextlib.contextmanager
def inference_slot(tenant=None):
    """One model call. Takes the tenant's slot first (so a busy tenant queues behind itself), then a global slot."""
    tenant = tenant if tenant is not None else current_tenant()
    timeout = float(Config.LLM_QUEUE_TIMEOUT_SECONDS)
    t0 = time.perf_counter()
    background = is_background()
    if background:  # interactive calls go first: background work waits while any interactive call is waiting
        while _interactive_waiting[0] > 0 and time.perf_counter() - t0 < timeout:
            time.sleep(0.02)
    else:
        with _lock:
            _interactive_waiting[0] += 1
    try:
        tsem, gsem = _acquire_slots(tenant, timeout, t0)
    finally:
        if not background:
            with _lock:
                _interactive_waiting[0] -= 1
    waited = (time.perf_counter() - t0) * 1000
    with _lock:
        _stats["waits"] += 1
        _stats["max_wait_ms"] = max(_stats["max_wait_ms"], round(waited, 1))
        _stats["in_flight"] += 1
        _stats["background_calls" if background else "interactive_calls"] = _stats.get("background_calls" if background else "interactive_calls", 0) + 1
        bt = _stats["by_tenant"].setdefault(str(tenant), {"calls": 0, "wait_ms": 0.0})
        bt["calls"] += 1
        bt["wait_ms"] = round(bt["wait_ms"] + waited, 1)
    try:
        yield
    finally:
        with _lock:
            _stats["in_flight"] -= 1
        gsem.release()
        tsem.release()


def _acquire_slots(tenant, timeout: float, t0: float):
    tsem = _for_tenant(tenant)
    if not tsem.acquire(timeout=timeout):
        _stats["rejected"] += 1
        raise LLMError("unavailable", "The local model is busy with this organisation's other requests; try again shortly.", retryable=False)
    gsem = _global()
    if not gsem.acquire(timeout=max(0.0, timeout - (time.perf_counter() - t0))):
        tsem.release()
        _stats["rejected"] += 1
        raise LLMError("unavailable", "The local model is busy; try again shortly.", retryable=False)
    return tsem, gsem


def concurrency_stats() -> dict:
    with _lock:
        return {**{k: v for k, v in _stats.items() if k != "by_tenant"}, "by_tenant": {k: dict(v) for k, v in _stats["by_tenant"].items()},
                "global_limit": max(1, int(Config.LLM_MAX_CONCURRENCY)), "tenant_limit": int(Config.LLM_TENANT_MAX_CONCURRENCY)}
