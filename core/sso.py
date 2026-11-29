"""OpenID Connect single sign-on (authorization-code flow with PKCE), configured per tenant.

Security properties: `state` (CSRF) and `nonce` (replay) are random per attempt, kept server-side in the signed session and compared
in constant time; the code is exchanged with PKCE (S256); the ID token must be signed with an allowed asymmetric algorithm by a key
from the issuer's JWKS, and `iss`, `aud` (and `azp` when several audiences), `exp`, `iat`, `nonce` are enforced. Accounts are only ever
matched inside the configuring tenant: first by (issuer, subject); then, if the tenant allows it, by an e-mail address the IdP marks as
verified; then optional auto-provisioning with non-administrative roles. SAML 2.0 is not implemented."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
import urllib.request

import jwt

ALLOWED_ALGS = ("RS256", "RS384", "RS512", "ES256", "ES384", "PS256")
ADMIN_ROLES = {"bank_admin", "security_admin", "platform_admin"}
LEEWAY = 60
_META_CACHE: dict = {}
_JWKS_CACHE: dict = {}


class SSOError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _loopback(url: str) -> bool:
    return urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost", "::1")


def _http(url: str, data: dict | None = None, allow_http: bool = False, timeout: int = 10) -> dict:
    scheme = urllib.parse.urlparse(url).scheme
    if scheme != "https" and not (allow_http and _loopback(url)):
        raise SSOError("Identity provider URLs must use HTTPS.")
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if _loopback(url) else urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise SSOError(f"Identity provider returned HTTP {exc.code}.", 502) from exc
    except (urllib.error.URLError, ValueError, TimeoutError) as exc:
        raise SSOError("Identity provider is unreachable or returned invalid data.", 502) from exc


def metadata(cfg: dict) -> dict:
    issuer = cfg["issuer"].rstrip("/")
    cached = _META_CACHE.get(issuer)
    if cached and cached[0] > time.time():
        return cached[1]
    meta = _http(issuer + "/.well-known/openid-configuration", allow_http=cfg.get("allow_http_loopback", False))
    if meta.get("issuer", "").rstrip("/") != issuer:
        raise SSOError("Discovery document issuer does not match the configured issuer.")
    _META_CACHE[issuer] = (time.time() + 3600, meta)
    return meta


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def begin(cfg: dict, redirect_uri: str) -> tuple[str, dict]:
    meta = metadata(cfg)
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    params = {"response_type": "code", "client_id": cfg["client_id"], "redirect_uri": redirect_uri, "scope": "openid email profile",
              "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"}
    stored = {"state": state, "nonce": nonce, "verifier": verifier, "issued": int(time.time()), "redirect_uri": redirect_uri}
    return meta["authorization_endpoint"] + "?" + urllib.parse.urlencode(params), stored


def _signing_key(cfg: dict, meta: dict, token: str):
    header = jwt.get_unverified_header(token)
    if header.get("alg") not in ALLOWED_ALGS:
        raise SSOError("ID token uses a disallowed signing algorithm.")
    uri = meta["jwks_uri"]
    keys = _JWKS_CACHE.get(uri)
    if not keys or keys[0] < time.time() or not any(k.get("kid") == header.get("kid") for k in keys[1]):
        keys = (time.time() + 600, _http(uri, allow_http=cfg.get("allow_http_loopback", False)).get("keys", []))
        _JWKS_CACHE[uri] = keys
    for k in keys[1]:
        if k.get("kid") == header.get("kid"):
            return jwt.PyJWK(k).key, header["alg"]
    raise SSOError("ID token signing key is not published by the identity provider.")


def finish(cfg: dict, args: dict, stored: dict | None, client_secret: str) -> dict:
    if not stored:
        raise SSOError("No sign-in is in progress for this session.")
    if time.time() - stored.get("issued", 0) > 600:
        raise SSOError("The sign-in attempt expired; start again.")
    if args.get("error"):
        raise SSOError("The identity provider refused the sign-in.", 401)
    if not hmac.compare_digest(str(args.get("state", "")), stored["state"]):
        raise SSOError("State mismatch (possible CSRF); sign-in rejected.", 401)
    meta = metadata(cfg)
    tok = _http(meta["token_endpoint"], {"grant_type": "authorization_code", "code": args.get("code", ""), "redirect_uri": stored["redirect_uri"],
                                         "client_id": cfg["client_id"], "client_secret": client_secret, "code_verifier": stored["verifier"]},
                allow_http=cfg.get("allow_http_loopback", False))
    id_token = tok.get("id_token")
    if not id_token:
        raise SSOError("The identity provider returned no ID token.", 401)
    key, alg = _signing_key(cfg, meta, id_token)
    try:
        claims = jwt.decode(id_token, key=key, algorithms=[alg], audience=cfg["client_id"], issuer=meta["issuer"], leeway=LEEWAY,
                            options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except jwt.PyJWTError as exc:
        raise SSOError(f"ID token rejected: {type(exc).__name__}.", 401) from exc
    aud = claims.get("aud")
    if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != cfg["client_id"]:
        raise SSOError("ID token azp does not name this client.", 401)
    if not hmac.compare_digest(str(claims.get("nonce", "")), stored["nonce"]):
        raise SSOError("Nonce mismatch (possible replay); sign-in rejected.", 401)
    return claims


def resolve_account(db, tenant, cfg: dict, claims: dict):
    """Returns (user, how) or raises SSOError. Never matches a user of another tenant."""
    from models import AppUser
    iss, sub = claims["iss"], claims["sub"]
    user = db.query(AppUser).filter_by(sso_issuer=iss, sso_subject=sub).first()
    if user is not None:
        if user.tenant_id != tenant.id:
            raise SSOError("This identity belongs to another organisation.", 403)
        return user, "subject"
    email = str(claims.get("email") or "").lower()
    domains = [d.lower() for d in cfg.get("allowed_domains", [])]
    if domains and (not email or email.rsplit("@", 1)[-1] not in domains):
        raise SSOError("Your e-mail domain is not allowed for this organisation.", 403)
    verified = claims.get("email_verified") is True
    if email:
        existing = db.query(AppUser).filter(AppUser.email == email).first()
        if existing is not None:
            if existing.tenant_id != tenant.id:
                raise SSOError("This e-mail address belongs to another organisation.", 403)
            if existing.sso_subject:
                raise SSOError("This account is already linked to a different identity.", 403)
            if not (cfg.get("link_by_verified_email") and verified):
                raise SSOError("An account with this e-mail exists but automatic linking is not allowed.", 403)
            existing.sso_issuer, existing.sso_subject = iss, sub
            return existing, "linked-by-verified-email"
    if not cfg.get("auto_provision"):
        raise SSOError("No account exists for this identity; ask your administrator.", 403)
    if not verified:
        raise SSOError("The identity provider did not verify this e-mail address.", 403)
    roles = [r for r in cfg.get("default_roles", []) if r not in ADMIN_ROLES]
    return {"provision": True, "email": email, "username": (claims.get("preferred_username") or email.split("@")[0])[:60], "roles": roles,
            "iss": iss, "sub": sub}, "provisioned"
