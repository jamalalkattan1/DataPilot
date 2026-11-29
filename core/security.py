"""Web-layer security controls: response headers, cookie flags, same-origin check for state-changing requests,
login throttling and prompt-injection neutralisation of database-derived text."""
from __future__ import annotations

import re
import threading
import time
from urllib.parse import urlparse

from flask import jsonify, request

from config import Config

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_INJECTION_RE = re.compile(
    r"(ignore|disregard|forget|override)\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier|system)\b|"
    r"\b(system|assistant)\s*(prompt|message|instruction)s?\b|you\s+are\s+now\b|new\s+instructions?\b|"
    r"\bdrop\s+table\b|\bdelete\s+from\b|<\s*/?\s*(script|iframe)|```", re.I)


def neutralise_text(value, limit: int = 60) -> str:
    """Make database-derived text safe to place inside an LLM prompt: one line, bounded, instruction-like
    phrases replaced."""
    text = " ".join(str(value).split())
    if _INJECTION_RE.search(text):
        text = _INJECTION_RE.sub("[filtered]", text)
    return text[:limit]


class LoginThrottle:
    """In-memory sliding-window throttle keyed by (identifier, client address). Per process only."""

    def __init__(self, max_failures: int | None = None, window_seconds: int | None = None, clock=time.time):
        self.max = max_failures or Config.LOGIN_MAX_FAILURES
        self.window = window_seconds or Config.LOGIN_WINDOW_SECONDS
        self.clock = clock
        self._fails: dict[tuple, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key):
        now = self.clock()
        kept = [t for t in self._fails.get(key, []) if now - t < self.window]
        self._fails[key] = kept
        return kept

    def blocked(self, identifier: str, addr: str) -> bool:
        with self._lock:
            return len(self._recent((identifier.lower(), addr))) >= self.max

    def failure(self, identifier: str, addr: str) -> None:
        with self._lock:
            self._recent((identifier.lower(), addr)).append(self.clock())

    def success(self, identifier: str, addr: str) -> None:
        with self._lock:
            self._fails.pop((identifier.lower(), addr), None)


throttle = LoginThrottle()


class RateLimiter:
    """Token buckets per (policy, principal-or-address). Policies: auth endpoints by client address, query/export endpoints and
    everything else by signed-in user (or address when anonymous). In-memory and per process: with several worker processes put a
    shared limiter (reverse proxy / gateway) in front, or replace `_buckets` with a shared store."""
    QUERY_PREFIXES = ("/api/chat", "/api/export", "/api/dashboard", "/api/insights", "/api/index/refresh", "/api/connect")

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._buckets: dict[tuple, list[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def policy(path: str) -> tuple[str, int]:
        if path.startswith("/api/auth/"):
            return "auth", Config.RATE_LIMIT_AUTH_PER_MIN
        if any(path == p or path.startswith(p + "/") for p in RateLimiter.QUERY_PREFIXES):
            return "query", Config.RATE_LIMIT_QUERY_PER_MIN
        return "default", Config.RATE_LIMIT_DEFAULT_PER_MIN

    def hit(self, key: tuple, per_minute: int) -> float:
        """Consumes one token; returns 0 when allowed, otherwise the seconds until a token is available."""
        now = self.clock()
        rate = per_minute / 60.0
        with self._lock:
            tokens, last = self._buckets.get(key, (float(per_minute), now))
            tokens = min(float(per_minute), tokens + (now - last) * rate)
            if tokens >= 1:
                self._buckets[key] = (tokens - 1, now)
                return 0.0
            self._buckets[key] = (tokens, now)
            return (1 - tokens) / rate if rate else 60.0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


limiter = RateLimiter()


class Metrics:
    """Per-process request counters and latency percentiles per route (for /api/admin/metrics); no identifiers or payloads."""

    def __init__(self, keep: int = 500):
        self.keep, self._lock = keep, threading.Lock()
        self.routes: dict = {}
        self.rate_limited = 0

    def observe(self, route: str, status: int, ms: float) -> None:
        with self._lock:
            r = self.routes.setdefault(route, {"count": 0, "errors": 0, "lat": []})
            r["count"] += 1
            r["errors"] += status >= 500
            r["lat"].append(ms)
            del r["lat"][:-self.keep]

    def snapshot(self) -> dict:
        with self._lock:
            out = {}
            for k, r in self.routes.items():
                lat = sorted(r["lat"])
                pick = lambda q: round(lat[min(len(lat) - 1, int(q * len(lat)))], 1) if lat else None  # noqa: E731
                out[k] = {"count": r["count"], "server_errors": r["errors"], "p50_ms": pick(0.5), "p95_ms": pick(0.95)}
            return out


metrics = Metrics()


def init_security(app) -> None:
    secret = app.config.get("SECRET_KEY", "")
    if Config.PRODUCTION and (secret in ("", "dev-secret-change-me") or len(secret) < 24):
        raise RuntimeError("FLASK_SECRET_KEY must be set to a random value of at least 24 characters in production.")
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=Config.PRODUCTION or Config.COOKIE_SECURE,
                      MAX_CONTENT_LENGTH=Config.MAX_UPLOAD_MB * 1024 * 1024)

    @app.before_request
    def _start_timer():
        from flask import g
        g._t0 = time.perf_counter()

    @app.after_request
    def _observe(resp):
        from flask import g
        if request.path.startswith("/api/") and hasattr(g, "_t0"):
            metrics.observe(request.url_rule.rule if request.url_rule else "unmatched", resp.status_code, (time.perf_counter() - g._t0) * 1000)
        return resp

    @app.before_request
    def _rate_limit():
        if not request.path.startswith("/api/") or not app.config.get("RATE_LIMIT_ENABLED", Config.RATE_LIMIT_ENABLED):
            return None
        from flask import session
        name, per_min = limiter.policy(request.path)
        who = ("ip", request.remote_addr or "") if name == "auth" or not session.get("user_id") else ("user", session["user_id"])
        wait = limiter.hit((name, *who), per_min)
        if not wait:
            return None
        from core import audit
        metrics.rate_limited += 1
        audit.record("rate_limited", user_id=session.get("user_id"), action=f"rate:{name}", resource=request.path, decision="deny",
                     outcome="throttled", risk="medium")
        resp = jsonify({"ok": False, "error": "Too many requests. Slow down and try again shortly."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(max(1, int(wait + 0.999)))
        return resp

    @app.before_request
    def _same_origin():
        if request.method in SAFE_METHODS or not request.path.startswith("/api/"):
            return None
        origin = request.headers.get("Origin")
        if origin and origin != "null" and urlparse(origin).netloc != request.host:
            return jsonify({"ok": False, "error": "Cross-origin request rejected."}), 403
        if origin == "null":
            return jsonify({"ok": False, "error": "Cross-origin request rejected."}), 403
        return None

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.path.startswith("/api/") or (resp.mimetype == "text/html" and not request.path.startswith("/static/")):
            # API answers and pages (which carry the account's name and access) are never cached: after signing out or losing access,
            # Back must not show them, and a changed page always loads its current scripts (static files carry ?v=<mtime>)
            resp.headers["Cache-Control"] = "no-store"
        if Config.PRODUCTION or Config.COOKIE_SECURE:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp
