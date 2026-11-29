"""Self-service password reset through the real Flask app: request, emailed link (local outbox), token checks, new password,
enumeration resistance, expiry, one-time use, throttling, session invalidation and two-factor sign-in kept."""
import email
import glob
import os
import re
import uuid
from datetime import datetime, timedelta

import pytest

import app as app_module
from config import Config
from core import password_reset
from core.auth import register_user
from models import AppUser, PasswordResetToken, get_session

GENERIC = "If an account matches what you entered"


@pytest.fixture(autouse=True)
def _outbox(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "PASSWORD_RESET_DELIVERY", "outbox")
    monkeypatch.setattr(Config, "PASSWORD_RESET_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(Config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(Config, "PRODUCTION", False)
    monkeypatch.setattr(Config, "PASSWORD_RESET_COOLDOWN_SECONDS", 60)
    password_reset.limiter.clear()
    app_module.app.config["TESTING"] = True
    app_module.app.config["RATE_LIMIT_ENABLED"] = False
    yield tmp_path / "outbox"
    app_module.app.config.pop("RATE_LIMIT_ENABLED", None)


def _client():
    return app_module.app.test_client()


def _user(password="password123"):
    name = f"r_{uuid.uuid4().hex[:8]}"
    u = register_user(name, f"{name}@example.com", password)
    return name, u.id


def _mails(outbox):
    return sorted(glob.glob(os.path.join(str(outbox), "*.eml")))


def _token_from_last_mail(outbox):
    msg = email.message_from_bytes(open(_mails(outbox)[-1], "rb").read())
    body = msg.get_payload(decode=True).decode()
    return re.search(r"/reset-password\?token=([A-Za-z0-9_\-]+)", body).group(1), msg


def _request(c, ident):
    return c.post("/api/auth/password/forgot", json={"identifier": ident})


def test_full_reset_flow(_outbox):
    name, uid = _user()
    c = _client()
    assert c.get("/forgot-password").status_code == 200
    assert "Forgot password?" in c.get("/login").get_data(as_text=True)
    r = _request(c, name)
    assert r.status_code == 200 and GENERIC in r.get_json()["message"]
    token, msg = _token_from_last_mail(_outbox)
    assert msg["To"] == f"{name}@example.com"
    page = c.get(f"/reset-password?token={token}")
    assert page.status_code == 200 and page.headers["Referrer-Policy"] == "no-referrer" and page.headers["Cache-Control"] == "no-store"
    assert c.post("/api/auth/password/reset/check", json={"token": token}).get_json()["state"] == "valid"
    weak = c.post("/api/auth/password/reset", json={"token": token, "password": "short"})
    assert weak.status_code == 400 and "at least 8" in weak.get_json()["error"]
    ok = c.post("/api/auth/password/reset", json={"token": token, "password": "a-new-Passw0rd"})
    assert ok.status_code == 200 and ok.get_json()["ok"]
    assert not _client().post("/api/auth/login", json={"identifier": name, "password": "password123"}).get_json()["ok"]
    assert _client().post("/api/auth/login", json={"identifier": name, "password": "a-new-Passw0rd"}).get_json()["ok"]
    again = c.post("/api/auth/password/reset", json={"token": token, "password": "another-Passw0rd"})
    assert again.status_code == 400 and "already been used" in again.get_json()["error"]


def test_unknown_account_gets_the_same_answer_and_no_email(_outbox):
    name, _ = _user()
    known = _request(_client(), name)
    unknown = _request(_client(), f"nobody_{uuid.uuid4().hex[:6]}@example.com")
    assert known.status_code == unknown.status_code == 200
    assert known.get_json() == unknown.get_json()
    assert len(_mails(_outbox)) == 1


def test_only_the_digest_is_stored(_outbox):
    name, uid = _user()
    _request(_client(), name)
    token, _ = _token_from_last_mail(_outbox)
    db = get_session()
    try:
        rows = db.query(PasswordResetToken).filter_by(user_id=uid).all()
        assert len(rows) == 1 and rows[0].token_hash != token and len(rows[0].token_hash) == 64 and token not in rows[0].token_hash
    finally:
        db.close()


def test_expired_and_invalid_tokens_are_refused(_outbox):
    name, uid = _user()
    c = _client()
    _request(c, name)
    token, _ = _token_from_last_mail(_outbox)
    db = get_session()
    try:
        db.query(PasswordResetToken).filter_by(user_id=uid).update({PasswordResetToken.expires_at: datetime.utcnow() - timedelta(minutes=1)})
        db.commit()
    finally:
        db.close()
    assert c.post("/api/auth/password/reset/check", json={"token": token}).get_json()["state"] == "expired"
    r = c.post("/api/auth/password/reset", json={"token": token, "password": "a-new-Passw0rd"})
    assert r.status_code == 400 and "expired" in r.get_json()["error"]
    assert c.post("/api/auth/password/reset/check", json={"token": "not-a-token"}).get_json()["state"] == "invalid"
    assert c.post("/api/auth/password/reset", json={"token": "", "password": "a-new-Passw0rd"}).status_code == 400


def test_a_new_request_voids_the_earlier_link(_outbox, monkeypatch):
    monkeypatch.setattr(Config, "PASSWORD_RESET_COOLDOWN_SECONDS", 0)
    name, _ = _user()
    c = _client()
    _request(c, name)
    first, _ = _token_from_last_mail(_outbox)
    _request(c, name)
    second, _ = _token_from_last_mail(_outbox)
    assert first != second
    assert c.post("/api/auth/password/reset/check", json={"token": first}).get_json()["state"] == "used"
    assert c.post("/api/auth/password/reset/check", json={"token": second}).get_json()["state"] == "valid"


def test_cooldown_sends_no_second_email(_outbox):
    name, _ = _user()
    c = _client()
    assert _request(c, name).status_code == 200 and _request(c, name).status_code == 200
    assert len(_mails(_outbox)) == 1


def test_requests_are_throttled(_outbox, monkeypatch):
    monkeypatch.setattr(Config, "PASSWORD_RESET_MAX_REQUESTS", 3)
    c = _client()
    codes = [_request(c, "someone@example.com").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_reset_ends_existing_sessions_and_keeps_two_factor(_outbox):
    name, uid = _user()
    signed_in = _client()
    assert signed_in.post("/api/auth/login", json={"identifier": name, "password": "password123"}).get_json()["ok"]
    assert signed_in.get("/api/me").status_code == 200
    db = get_session()
    try:
        u = db.get(AppUser, uid)
        u.mfa_enabled = True
        db.commit()
    finally:
        db.close()
    c = _client()
    _request(c, name)
    token, _ = _token_from_last_mail(_outbox)
    assert c.post("/api/auth/password/reset", json={"token": token, "password": "a-new-Passw0rd"}).get_json()["ok"]
    assert signed_in.get("/api/me").status_code in (401, 302, 403)      # the old session no longer works
    login = _client().post("/api/auth/login", json={"identifier": name, "password": "a-new-Passw0rd"}).get_json()
    assert login["ok"] and login.get("mfa_required")                   # the second factor is still required


def test_password_equal_to_username_is_refused(_outbox):
    name, _ = _user()
    c = _client()
    _request(c, name)
    token, _ = _token_from_last_mail(_outbox)
    r = c.post("/api/auth/password/reset", json={"token": token, "password": name})
    assert r.status_code == 400 and "different from your username" in r.get_json()["error"]


def test_production_never_builds_the_link_from_the_host_header(monkeypatch, _outbox):
    monkeypatch.setattr(Config, "PRODUCTION", True)
    assert password_reset.base_url_for("http://evil.example/") is None
    monkeypatch.setattr(Config, "PUBLIC_BASE_URL", "https://datapilot.example.org")
    assert password_reset.base_url_for("http://evil.example/") == "https://datapilot.example.org"


def test_outbox_delivery_is_refused_in_production(monkeypatch, _outbox):
    monkeypatch.setattr(Config, "PRODUCTION", True)
    with pytest.raises(password_reset.DeliveryError):
        password_reset._deliver("a@example.com", "a", "https://x/reset-password?token=t")
    assert _mails(_outbox) == []


def test_nothing_secret_is_written_to_the_audit_log(_outbox):
    name, _ = _user()
    _request(_client(), name)
    token, _ = _token_from_last_mail(_outbox)
    for path in (Config.AUDIT_LOG_PATH,):
        if os.path.exists(path):
            assert token not in open(path, encoding="utf-8").read()


def test_signed_in_user_changes_password_and_other_sessions_end(_outbox):
    name, _ = _user()
    here, elsewhere = _client(), _client()
    for c in (here, elsewhere):
        assert c.post("/api/auth/login", json={"identifier": name, "password": "password123"}).get_json()["ok"]
    wrong = here.post("/api/auth/password/change", json={"current_password": "nope-nope", "new_password": "Brand-New-1"})
    assert wrong.status_code == 400 and "not correct" in wrong.get_json()["error"]
    same = here.post("/api/auth/password/change", json={"current_password": "password123", "new_password": "password123"})
    assert same.status_code == 400
    ok = here.post("/api/auth/password/change", json={"current_password": "password123", "new_password": "Brand-New-1"})
    assert ok.status_code == 200 and ok.get_json()["ok"]
    assert here.get("/api/me").status_code == 200                       # this session continues
    assert elsewhere.get("/api/me").status_code in (401, 302, 403)       # the other device is signed out
    assert _client().post("/api/auth/login", json={"identifier": name, "password": "Brand-New-1"}).get_json()["ok"]
    assert _client().post("/api/auth/password/change", json={"current_password": "x", "new_password": "y"}).status_code == 401
