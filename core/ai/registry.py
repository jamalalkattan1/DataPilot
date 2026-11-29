"""Approved local-model registry and remote-inference guards (P-31, P-44; ADR-010/011; technique N-08).

Three independent checks, applied whenever a provider is created (`core/llm_engine.make_provider`):

1. Cloud model names are always refused. Ollama serves cloud-hosted models through the *local* endpoint
   (e.g. `gpt-oss:120b-cloud`, `qwen3-coder:480b-cloud`, `gemma4:cloud`); the endpoint check alone cannot see that, so the
   name is checked. There is no legitimate local use of such a name.
2. Registry: every model has a record (licence, commercial use, evidence). In production (`DATAPILOT_ENV=production`) an
   unregistered model or one whose licence does not permit commercial use is refused; in development it is allowed with a
   logged warning, so existing development setups keep working. Operators add models with a JSON file
   (`LOCAL_MODEL_REGISTRY_PATH`): {"<name>": {"licence": "...", "commercial": true, "evidence": "..."}}.
3. Runtime remote marker: when the local runtime answers `/api/show` for the model and its metadata carries any key that
   marks a remote/cloud model (a key containing "remote"), the model is refused. The exact field Ollama 0.40.x uses was not
   observable while the runtime was stopped (blocker B-19); the check is deliberately broad and fails closed on any such key.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time

log = logging.getLogger("datapilot.ai.registry")

# Name markers of cloud-hosted models: a ":cloud" tag or a "-cloud" suffix on the tag/name.
_CLOUD_NAME = re.compile(r"(?:^|[:/])cloud$|-cloud(?:$|:)|:cloud\b", re.IGNORECASE)

# Licence records verified in research (internal research notes (not published), ARCHITECTURE_READINESS_REVIEW.md §7.2).
DEFAULT_REGISTRY: dict[str, dict] = {
    "qwen2.5-coder:3b": {"licence": "Qwen Research License", "commercial": False,
                         "evidence": "HF model card + LICENSE file read 2026-11-11 (non-commercial)"},
    "qwen2.5-coder:7b": {"licence": "Apache-2.0", "commercial": True,
                         "evidence": "HF model card metadata + licence text embedded in the installed model "
                                     "(Ollama /api/show 'license', 2026-11-11)"},
    "qwen3:4b": {"licence": "Apache-2.0", "commercial": True,
                 "evidence": "HF model card + licence text embedded in the installed model (Ollama /api/show, 2026-11-11)"},
}

_RUNTIME_CACHE: dict[str, tuple[float, str | None]] = {}
_RUNTIME_LOCK = threading.Lock()
_RUNTIME_TTL = 300.0
_UNREACHABLE_TTL = 30.0
_WARNED: set = set()   # development warnings are logged once per model and reason, not on every provider creation


def _warn_once(key: tuple, msg: str, *args) -> None:
    with _RUNTIME_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    log.warning(msg, *args)


class ModelPolicyError(Exception):
    """A model refused by the local-AI policy; `reason` is safe to show."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def is_cloud_model_name(name: str) -> bool:
    return bool(_CLOUD_NAME.search((name or "").strip()))


def registry() -> dict[str, dict]:
    from config import Config
    reg = {k.lower(): dict(v) for k, v in DEFAULT_REGISTRY.items()}
    path = (getattr(Config, "LOCAL_MODEL_REGISTRY_PATH", "") or "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                extra = json.load(fh)
            reg.update({str(k).lower(): dict(v) for k, v in extra.items() if isinstance(v, dict)})
        except (OSError, ValueError) as exc:
            log.warning("Model registry file could not be read (%s); using the built-in registry", type(exc).__name__)
    return reg


def check_model(name: str, production: bool | None = None) -> dict | None:
    """Raise ModelPolicyError for a refused model; return its registry record (or None when unregistered in development)."""
    from config import Config
    model = (name or "").strip()
    if not model:
        return None
    if is_cloud_model_name(model):
        raise ModelPolicyError(f"'{model}' is a cloud-hosted model name; DATAPILOT runs local models only.")
    production = Config.PRODUCTION if production is None else production
    record = registry().get(model.lower())
    if record is None:
        if production:
            raise ModelPolicyError(f"Model '{model}' is not in the approved local-model registry (LOCAL_MODEL_REGISTRY_PATH).")
        _warn_once((model, "unregistered"),
                   "Model '%s' is not in the approved local-model registry (allowed in development only)", model)
        return None
    if not record.get("commercial", False):
        if production:
            raise ModelPolicyError(f"Model '{model}' ({record.get('licence', 'unknown licence')}) is not licensed for "
                                   "commercial use; choose a registered commercial-use model.")
        _warn_once((model, "non_commercial"), "Model '%s' (%s) is not licensed for commercial use (allowed in development "
                   "only)", model, record.get("licence"))
    return record


def remote_marker(show: dict) -> str | None:
    """The first metadata key that marks a remote/cloud model, if any (searched one level deep)."""
    if not isinstance(show, dict):
        return None
    for k, v in show.items():
        if "remote" in str(k).lower() and v not in (None, "", False, [], {}):
            return str(k)
        if isinstance(v, dict):
            for k2, v2 in v.items():
                if "remote" in str(k2).lower() and v2 not in (None, "", False, [], {}):
                    return f"{k}.{k2}"
    return None


def check_runtime_model(name: str, show_fn) -> None:
    """Refuse a model the local runtime reports as remote. `show_fn(name) -> dict` queries the runtime; when it is unreachable
    the check is skipped (the provider call itself then fails with 'unavailable'). Results are cached for 5 minutes."""
    model = (name or "").strip()
    if not model:
        return
    now = time.monotonic()
    with _RUNTIME_LOCK:
        hit = _RUNTIME_CACHE.get(model)
    if hit is not None and now - hit[0] < _RUNTIME_TTL:
        marker = hit[1]
    else:
        try:
            marker = remote_marker(show_fn(model))
        except Exception:  # noqa: BLE001 - runtime not reachable / model unknown: nothing learned
            # remembered briefly so an unreachable runtime is not re-probed on every provider creation; the request that
            # follows goes to the same runtime and fails with 'unavailable' anyway
            with _RUNTIME_LOCK:
                _RUNTIME_CACHE[model] = (now - (_RUNTIME_TTL - _UNREACHABLE_TTL), None)
            return
        with _RUNTIME_LOCK:
            _RUNTIME_CACHE[model] = (now, marker)
    if marker:
        raise ModelPolicyError(f"The local runtime reports '{model}' as a remote model ({marker}); DATAPILOT runs local "
                               "models only.")


def clear_runtime_cache() -> None:
    with _RUNTIME_LOCK:
        _RUNTIME_CACHE.clear()
        _WARNED.clear()
