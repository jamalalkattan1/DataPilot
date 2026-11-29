"""MFA enforced in the real login flow, and OIDC SSO against a locally running identity provider over real HTTP."""
import json
import threading
import time
import urllib.parse
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask, jsonify, redirect, request
from werkzeug.serving import make_server

import app as app_module
from core import mfa, sso
from models import AppUser, Tenant, get_session
from tests.test_tenancy_security import _bank, _client, _mk_user


def _set_tenant(t, **kv):
    db = get_session()
    try:
        x = db.get(Tenant, t)
        s = json.loads(x.settings_json or "{}")
        s.update(kv)
        x.settings_json = json.dumps(s)
        db.commit()
    finally:
        db.close()


def _login_raw(name, pw="password123"):
    c = _client()
    return c, c.post("/api/auth/login", json={"identifier": name, "password": pw}).get_json()


def _secret_of(uid):
    from core import crypto_utils
    db = get_session()
    try:
        u = db.get(AppUser, uid)
        return crypto_utils.decrypt(u.mfa_secret or u.mfa_pending_secret, tenant_id=u.tenant_id)
    finally:
        db.close()


def _enrol(name, uid):
    c, body = _login_raw(name)
    assert body.get("mfa_enrollment_required"), body
    start = c.post("/api/auth/mfa/enroll/start").get_json()
    assert start["ok"] and start["otpauth_uri"].startswith("otpauth://totp/") and "<svg" in start["qr_svg"]
    r = c.post("/api/auth/mfa/enroll/confirm", json={"code": mfa.code(start["secret"])}).get_json()
    assert r["ok"] and len(r["recovery_codes"]) == 10
    return c, start["secret"], r["recovery_codes"]


def test_mfa_required_blocks_every_protected_route_until_second_factor():
    t = _bank()
    _set_tenant(t, mfa_required=True)
    name, uid = _mk_user(t, ["data_analyst"])
    c, body = _login_raw(name)
    assert body["ok"] and body.get("mfa_enrollment_required")
    for url in ("/api/connections", "/api/feedback", "/api/approvals", "/api/audit/me", "/api/learning", "/api/admin/users"):
        assert c.get(url).status_code in (401, 403), url
    assert c.post("/api/chat", json={"message": "x"}).status_code in (401, 403)
    assert c.post("/api/auth/mfa/verify", json={"code": "123456"}).status_code in (400, 401)


def test_enrol_then_login_requires_totp_and_recovery_codes_are_single_use():
    t = _bank()
    _set_tenant(t, mfa_required=True)
    name, uid = _mk_user(t, ["data_analyst"])
    c, secret, codes = _enrol(name, uid)
    assert c.get("/api/connections").status_code == 200
    c.post("/api/auth/logout")
    c2, body = _login_raw(name)
    assert body.get("mfa_required") and c2.get("/api/connections").status_code in (401, 403)
    assert c2.post("/api/auth/mfa/verify", json={"code": "000000" if mfa.code(secret) != "000000" else "111111"}).status_code == 400
    assert c2.post("/api/auth/mfa/verify", json={"code": codes[0]}).get_json()["ok"]
    assert c2.get("/api/connections").status_code == 200
    c3, _ = _login_raw(name)
    assert c3.post("/api/auth/mfa/verify", json={"code": codes[0]}).status_code == 400
    assert c3.post("/api/auth/mfa/verify", json={"code": codes[1]}).get_json()["ok"]


def test_totp_code_cannot_be_replayed():
    t = _bank()
    name, uid = _mk_user(t, ["data_analyst"])
    _set_tenant(t, mfa_required=True)
    c, secret, _ = _enrol(name, uid)
    c.post("/api/auth/logout")
    c2, _ = _login_raw(name)
    now = mfa.code(secret, time.time() + 30)
    assert c2.post("/api/auth/mfa/verify", json={"code": now}).get_json()["ok"]
    c3, _ = _login_raw(name)
    assert c3.post("/api/auth/mfa/verify", json={"code": now}).status_code == 400


def test_mfa_brute_force_is_throttled():
    t = _bank()
    _set_tenant(t, mfa_required=True)
    name, uid = _mk_user(t, ["data_analyst"])
    c, secret, _ = _enrol(name, uid)
    c.post("/api/auth/logout")
    c2, _ = _login_raw(name)
    codes = []
    for i in range(12):
        bad = f"{(int(mfa.code(secret)) + 1 + i) % 1000000:06d}"
        codes.append(c2.post("/api/auth/mfa/verify", json={"code": bad}).status_code)
    assert 429 in codes
    assert c2.post("/api/auth/mfa/verify", json={"code": mfa.code(secret)}).status_code == 429


def test_mfa_reset_by_security_admin_only_and_revokes_sessions():
    t = _bank()
    _set_tenant(t, mfa_required=True)
    name, uid = _mk_user(t, ["data_analyst"])
    c, secret, _ = _enrol(name, uid)
    adm, aid = _mk_user(t, ["security_admin"])
    _set_tenant(t, mfa_required=False)
    ca, _ = _login_raw(adm)
    analyst2, _ = _mk_user(t, ["data_analyst"])
    cx, _ = _login_raw(analyst2)
    assert cx.post(f"/api/admin/users/{uid}/mfa/reset").status_code == 403
    assert ca.post(f"/api/admin/users/{aid}/mfa/reset").status_code == 403
    assert ca.post(f"/api/admin/users/{uid}/mfa/reset").get_json()["ok"]
    assert c.get("/api/connections").status_code in (401, 403)
    db = get_session()
    try:
        assert db.get(AppUser, uid).mfa_enabled is False
    finally:
        db.close()


def test_pending_mfa_session_expires():
    t = _bank()
    _set_tenant(t, mfa_required=True)
    name, uid = _mk_user(t, ["data_analyst"])
    c, secret, _ = _enrol(name, uid)
    c.post("/api/auth/logout")
    c2, _ = _login_raw(name)
    with c2.session_transaction() as s:
        s["mfa_pending"] = {**s["mfa_pending"], "since": s["mfa_pending"]["since"] - 3600}
    assert c2.post("/api/auth/mfa/verify", json={"code": mfa.code(secret, time.time() + 30)}).status_code == 401


# --------------------------------------------------------------------------------------------- OIDC
class IdP:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.app = Flask("idp")
        self.codes, self.claims_override, self.sign_with_other, self.alg = {}, {}, False, "RS256"
        self.srv = make_server("127.0.0.1", 0, self.app, threaded=True)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        a = self.app

        @a.get("/.well-known/openid-configuration")
        def disc():
            return jsonify({"issuer": self.url, "authorization_endpoint": self.url + "/authorize", "token_endpoint": self.url + "/token",
                            "jwks_uri": self.url + "/jwks"})

        @a.get("/jwks")
        def jwks():
            k = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            return jsonify({"keys": [{**k, "kid": "k1", "use": "sig", "alg": "RS256"}]})

        @a.get("/authorize")
        def authorize():
            code = uuid.uuid4().hex
            self.codes[code] = dict(request.args)
            return redirect(request.args["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": request.args["state"]}))

        @a.post("/token")
        def token():
            req = self.codes.pop(request.form["code"], None)
            if not req:
                return jsonify({"error": "invalid_grant"}), 400
            import base64
            import hashlib
            chal = base64.urlsafe_b64encode(hashlib.sha256(request.form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if chal != req["code_challenge"]:
                return jsonify({"error": "invalid_grant", "error_description": "pkce"}), 400
            now = int(time.time())
            claims = {"iss": self.url, "aud": req["client_id"], "sub": self.sub, "email": self.email, "email_verified": True,
                      "iat": now, "exp": now + 300, "nonce": req["nonce"], **self.claims_override}
            tok = jwt.encode(claims, self.other if self.sign_with_other else self.key, algorithm=self.alg, headers={"kid": "k1"})
            return jsonify({"id_token": tok, "token_type": "Bearer", "access_token": "x"})

    def __enter__(self):
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()


@pytest.fixture()
def idp():
    sso._META_CACHE.clear()
    sso._JWKS_CACHE.clear()
    with IdP() as i:
        yield i


def _configure(idp, tenant, **extra):
    adm, _ = _mk_user(tenant, ["bank_admin"])
    ca, _ = _login_raw(adm)
    r = ca.post("/api/admin/sso", json={"issuer": idp.url, "client_id": "datapilot", "client_secret": "s3cret", "allow_http_loopback": True, **extra})
    assert r.get_json()["ok"], r.get_json()
    assert "client_secret" not in json.dumps(ca.get("/api/admin/sso").get_json())


def _slug(t):
    db = get_session()
    try:
        return db.get(Tenant, t).slug
    finally:
        db.close()


def _sso_login(idp, t):
    import urllib.request
    c = _client()
    r = c.get(f"/api/auth/sso/{_slug(t)}/start")
    assert r.status_code == 302
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        opener.open(r.headers["Location"])
    except urllib.error.HTTPError as e:
        loc = e.headers["Location"]
    q = urllib.parse.urlparse(loc)
    return c, c.get(q.path + "?" + q.query)


class NoRedirect(__import__("urllib.request").request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def test_oidc_login_links_verified_email_and_grants_session(idp):
    t = _bank()
    name, uid = _mk_user(t, ["data_analyst"])
    _configure(idp, t, link_by_verified_email=True)
    idp.sub, idp.email = "idp-user-1", f"{name}@example.com"
    c, r = _sso_login(idp, t)
    assert r.status_code == 302, r.get_json()
    assert c.get("/api/connections").status_code == 200
    c2, r2 = _sso_login(idp, t)
    assert r2.status_code == 302


@pytest.mark.parametrize("tamper", ["wrong_aud", "wrong_iss", "expired", "bad_sig", "bad_nonce", "hs256"])
def test_oidc_rejects_invalid_id_tokens(idp, tamper):
    t = _bank()
    name, _ = _mk_user(t, ["data_analyst"])
    _configure(idp, t, link_by_verified_email=True)
    idp.sub, idp.email = f"s-{tamper}", f"{name}@example.com"
    if tamper == "wrong_aud":
        idp.claims_override = {"aud": "someone-else"}
    elif tamper == "wrong_iss":
        idp.claims_override = {"iss": "https://evil.example"}
    elif tamper == "expired":
        idp.claims_override = {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}
    elif tamper == "bad_sig":
        idp.sign_with_other = True
    elif tamper == "bad_nonce":
        idp.claims_override = {"nonce": "replayed"}
    elif tamper == "hs256":
        idp.alg = "HS256"
        idp.key = "shared-secret-guess-shared-secret-guess"
    c, r = _sso_login(idp, t)
    assert r.status_code in (400, 401), (tamper, r.status_code, r.get_json())
    assert c.get("/api/connections").status_code in (401, 403)


def test_oidc_state_mismatch_and_cross_tenant_email_are_rejected(idp):
    t, other = _bank(), _bank()
    victim, _ = _mk_user(other, ["data_analyst"])
    _configure(idp, t, link_by_verified_email=True)
    idp.sub, idp.email = "attacker", f"{victim}@example.com"
    c, r = _sso_login(idp, t)
    assert r.status_code == 403
    c = _client()
    c.get(f"/api/auth/sso/{_slug(t)}/start")
    assert c.get(f"/api/auth/sso/{_slug(t)}/callback?code=x&state=forged").status_code == 401


def test_oidc_auto_provision_never_grants_admin_roles_and_respects_mfa(idp):
    t = _bank()
    _configure(idp, t, auto_provision=True, default_roles=["data_analyst", "bank_admin"], allowed_domains=["corp.example"])
    _set_tenant(t, mfa_required=True)
    idp.sub, idp.email = "new-1", f"n{uuid.uuid4().hex[:6]}@corp.example"
    c, r = _sso_login(idp, t)
    assert r.status_code == 200 and r.get_json().get("mfa_enrollment_required")
    assert c.get("/api/connections").status_code in (401, 403)
    db = get_session()
    try:
        u = db.query(AppUser).filter_by(sso_subject="new-1").first()
        from models import Role, UserRole
        roles = {x.name for x in db.query(Role).join(UserRole, UserRole.role_id == Role.id).filter(UserRole.user_id == u.id)}
    finally:
        db.close()
    assert roles == {"data_analyst"}
    idp.sub, idp.email = "new-2", "x@other.example"
    assert _sso_login(idp, t)[1].status_code == 403


def test_non_https_identity_provider_is_refused():
    with pytest.raises(sso.SSOError):
        sso._http("http://idp.example.com/.well-known/openid-configuration", allow_http=True)
