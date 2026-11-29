from config import Config
from core import security
from tests.test_tenancy_security import _bank, _client, _login, _mk_user


def test_api_rate_limits_per_user_and_auth_per_address(monkeypatch):
    monkeypatch.setattr(Config, "RATE_LIMIT_DEFAULT_PER_MIN", 5)
    monkeypatch.setattr(Config, "RATE_LIMIT_AUTH_PER_MIN", 4)
    t = _bank()
    a, _ = _mk_user(t, ["data_analyst"])
    b, _ = _mk_user(t, ["data_analyst"])
    ca, cb = _login(a), _login(b)
    codes = [ca.get("/api/connections").status_code for _ in range(8)]
    assert codes[:5] == [200] * 5 and codes[-1] == 429
    r = ca.get("/api/connections")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert cb.get("/api/connections").status_code == 200
    security.limiter.reset()
    c = _client()
    statuses = [c.post("/api/auth/login", json={"identifier": "nobody", "password": "x"}).status_code for _ in range(6)]
    assert statuses[-1] == 429


def test_token_bucket_refills_over_time():
    now = [0.0]
    lim = security.RateLimiter(clock=lambda: now[0])
    assert all(lim.hit(("k",), 60) == 0 for _ in range(60))
    assert lim.hit(("k",), 60) > 0
    now[0] += 1.0
    assert lim.hit(("k",), 60) == 0


def test_query_endpoints_have_their_own_stricter_policy():
    assert security.RateLimiter.policy("/api/chat")[0] == "query"
    assert security.RateLimiter.policy("/api/auth/login")[0] == "auth"
    assert security.RateLimiter.policy("/api/connections")[0] == "default"
