import io
import os
import secrets
import smtplib
import time
import uuid

from flask import (Flask, jsonify, redirect, render_template, request,
                    send_file, session, url_for)

from config import Config
from werkzeug.utils import secure_filename

from core import (llm_engine, approvals, audit, business_rules, crypto_utils, dashboard, data_dictionary, data_protection, db_connector, export_utils, feedback, rbac, security,
                   access_tickets, data_lifecycle, db_access, db_overview, llm_engine, local_models, mfa, session_store, sso, text_to_sql)
from core.auth import AuthError, authenticate_user, login_required, register_user
from core.db_connector import ConnectionError as DBConnectionError
from core.rag import indexer
from core.safety import redact_secrets
from core.rbac import AuthorizationError, current_principal, requires
from models import (AppUser, ConnectionGrant, Conversation, DataPolicy, Message, Role, SavedConnection, Tenant, UserRole, get_session,
                    init_db)

app = Flask(__name__)
app.config["SECRET_KEY"] = Config.SECRET_KEY


@app.context_processor
def _intro_video_available():
    """The optional introduction video (static/media/datapilot-intro.mp4) is not part of the repository; the sign-in page
    offers it only when that file is present."""
    return {"intro_video": os.path.isfile(os.path.join(app.static_folder, "media", "datapilot-intro.mp4"))}

if Config.BEHIND_PROXY:  # one trusted hop: the local TLS proxy (serve.py refuses this unless the app listens on loopback)
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
security.init_security(app)

UPLOAD_DIR = os.environ.get("DATAPILOT_UPLOAD_DIR") or os.path.join(os.path.dirname(__file__), "uploaded_sqlite")
SAMPLE_DIR = os.path.join(os.path.dirname(__file__), "sample_databases")
os.makedirs(UPLOAD_DIR, exist_ok=True)
init_db()


def _backfill_history_knowledge():
    """The organisation's stored conversations of the last 12 months become history knowledge (idempotent, once per start, in the
    background so a large import never delays start-up)."""
    try:
        from core.rag import history_knowledge
        store = history_knowledge.get_store()
        if store is not None:
            res = history_knowledge.backfill_from_messages(store)
            if res["imported"]:
                import logging
                logging.getLogger("datapilot.history").info("history knowledge backfill: %s", res)
    except Exception as exc:  # noqa: BLE001 - history is optional knowledge; start-up never fails because of it
        import logging
        logging.getLogger("datapilot.history").warning("history knowledge backfill failed: %s", type(exc).__name__)


if Config.HISTORY_KNOWLEDGE and os.environ.get("DATAPILOT_HISTORY_BACKFILL", "1") != "0":
    import threading as _threading
    _threading.Thread(target=_backfill_history_knowledge, name="history-backfill", daemon=True).start()


def _allowed_sqlite_path(path: str) -> bool:
    if not path:
        return False
    real = os.path.realpath(path)
    for base in (UPLOAD_DIR, SAMPLE_DIR):
        base_real = os.path.realpath(base)
        if real == base_real or real.startswith(base_real + os.sep):
            return True
    return False


def _sid() -> str:
    if "sid" not in session:
        session["sid"] = str(uuid.uuid4())
    return session["sid"]


def _uid() -> int:
    return session["user_id"]


def _tenant_settings(principal) -> dict:
    import json
    db = get_session()
    try:
        t = db.get(Tenant, principal.tenant_id) if principal.tenant_id else None
        return json.loads(t.settings_json or "{}") if t else {}
    except ValueError:
        return {}
    finally:
        db.close()


def _protection(state):
    p = current_principal()
    db = get_session()
    try:
        from sqlalchemy import or_
        rows = db.query(DataPolicy).filter(DataPolicy.tenant_id == p.tenant_id,
                                           or_(DataPolicy.connection_id.is_(None), DataPolicy.connection_id == getattr(state, "connection_id", None))).all()
        db.expunge_all()
    finally:
        db.close()
    return data_protection.ProtectionContext(p, rows, state.schema, _tenant_settings(p))


def _provision_personal_tenant(user) -> None:
    db = get_session()
    try:
        tenant = Tenant(slug=f"u{user.id}-{user.username.lower()}"[:60], name=f"{user.username} workspace")
        db.add(tenant)
        db.flush()
        rbac.seed_builtin_roles(db, tenant.id)
        db.commit()
        tid = tenant.id
    finally:
        db.close()
    rbac.add_user_to_tenant(user.id, tid, ["bank_admin", "data_engineer", "data_analyst"])


class RegistrationNotConfigured(Exception):
    pass


def _place_new_account(user) -> str:
    """A self-registered account joins the organisation with the least access (Normal User) unless the installation has no
    organisation yet; see Config.SELF_REGISTRATION_MODE. Returns 'joined' or 'own_workspace'."""
    if Config.SELF_REGISTRATION_MODE == "own_workspace":
        _provision_personal_tenant(user)
        return "own_workspace"
    db = get_session()
    try:
        if Config.SELF_REGISTRATION_TENANT:
            tenant = db.query(Tenant).filter_by(slug=Config.SELF_REGISTRATION_TENANT).first()
            if tenant is None:
                raise RegistrationNotConfigured(Config.SELF_REGISTRATION_TENANT)
        else:
            tenant = db.query(Tenant).order_by(Tenant.id).first()
        tid = tenant.id if tenant else None
    finally:
        db.close()
    if tid is None:                       # the first account of a new installation sets it up and administers it
        _provision_personal_tenant(user)
        return "own_workspace"
    rbac.add_user_to_tenant(user.id, tid, [Config.SELF_REGISTRATION_ROLE])
    return "joined"


@app.template_global()
def asset_url(filename: str) -> str:
    """A static file's URL with its modification time as version, so a browser never keeps an outdated script or stylesheet."""
    try:
        v = int(os.path.getmtime(os.path.join(app.static_folder, filename)))
    except OSError:
        v = 0
    return url_for("static", filename=filename, v=v)


# ---------------------------------------------------------------- pages ---
@app.route("/")
@login_required
def index():
    principal = current_principal()
    if principal is None:
        session.clear()
        return redirect(url_for("login_page"))
    from core import avatars
    return render_template("index.html", app_name=Config.APP_NAME, username=principal.username,
                           principal=principal, legacy_engines=Config.LEGACY_ENGINES_ENABLED, access_state=_access_payload(principal),
                           avatar_version=avatars.version(principal.user_id))


@app.route("/login", methods=["GET"])
def login_page():
    if session.get("user_id"):
        return redirect(url_for("index"))
    return render_template("login.html", app_name=Config.APP_NAME)


@app.route("/register", methods=["GET"])
def register_page():
    if session.get("user_id"):
        return redirect(url_for("index"))
    return render_template("register.html", app_name=Config.APP_NAME)


@app.route("/forgot-password", methods=["GET"])
def forgot_password_page():
    return render_template("forgot_password.html", app_name=Config.APP_NAME,
                           ttl_minutes=Config.PASSWORD_RESET_TTL_MINUTES)


@app.route("/reset-password", methods=["GET"])
def reset_password_page():
    resp = app.make_response(render_template("reset_password.html", app_name=Config.APP_NAME))
    resp.headers["Referrer-Policy"] = "no-referrer"          # the token in the address must not leak to any other site
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/auth/password/forgot", methods=["POST"])
def api_password_forgot():
    from core import password_reset
    data = request.json or {}
    result = password_reset.request_reset(str(data.get("identifier", "")), request.remote_addr or "",
                                          password_reset.base_url_for(request.host_url))
    if result.get("throttled"):
        return jsonify({"ok": False, "error": "Too many reset requests. Please wait a few minutes and try again."}), 429
    return jsonify({"ok": True, "message": result["message"]})


@app.route("/api/auth/password/reset/check", methods=["POST"])
def api_password_reset_check():
    from core import password_reset
    state = password_reset.token_state(str((request.json or {}).get("token", "")))
    return jsonify({"ok": state == "valid", "state": state, "error": password_reset.STATE_MESSAGES.get(state, "")})


@app.route("/api/auth/password/reset", methods=["POST"])
def api_password_reset():
    from core import password_reset
    data = request.json or {}
    addr = request.remote_addr or ""
    if not password_reset.limiter.hit(("reset", addr), Config.PASSWORD_RESET_MAX_REQUESTS * 4, Config.PASSWORD_RESET_WINDOW_SECONDS):
        return jsonify({"ok": False, "error": "Too many attempts. Please wait a few minutes and try again."}), 429
    try:
        password_reset.reset_password(str(data.get("token", "")), str(data.get("password", "")))
    except password_reset.ResetError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    session.clear()
    return jsonify({"ok": True, "message": "Your password has been changed. Sign in with your new password."})


@app.route("/api/auth/password/change", methods=["POST"])
def api_password_change():
    from core import password_reset
    p = current_principal()
    if p is None:
        return jsonify({"ok": False, "error": "Sign in first."}), 401
    data = request.json or {}
    key, addr = f"pwchange:{p.user_id}", request.remote_addr or ""
    if security.throttle.blocked(key, addr):
        return jsonify({"ok": False, "error": "Too many failed attempts. Try again later."}), 429
    try:
        epoch = password_reset.change_password(p.user_id, str(data.get("current_password", "")), str(data.get("new_password", "")))
    except password_reset.ResetError as exc:
        security.throttle.failure(key, addr)
        return jsonify({"ok": False, "error": str(exc)}), 400
    security.throttle.success(key, addr)
    session["epoch"] = epoch          # this session stays signed in; every other session of the account ends
    return jsonify({"ok": True, "message": "Password changed. Other devices have been signed out."})


# ------------------------------------------------------------- auth API ---
@app.route("/api/auth/register", methods=["POST"])
def api_register():
    data = request.json or {}
    if not Config.ALLOW_SELF_REGISTRATION:
        audit.record("register_blocked", decision="deny", outcome="denied", reason="self-registration disabled", risk="low")
        return jsonify({"ok": False, "error": "Accounts are created by your bank administrator."}), 403
    try:
        user = register_user(data.get("username", ""), data.get("email", ""), data.get("password", ""))
        try:
            placement = _place_new_account(user)
        except Exception as exc:  # noqa: BLE001 - an account without an organisation must not stay behind
            db = get_session()
            try:
                orphan = db.get(AppUser, user.id)
                if orphan is not None:
                    db.delete(orphan)
                    db.commit()
            finally:
                db.close()
            if isinstance(exc, RegistrationNotConfigured):
                return jsonify({"ok": False, "error": "Registration is not available right now. Ask your administrator for an account."}), 503
            raise
        session.clear()
        session["user_id"] = user.id
        session["epoch"] = user.session_epoch or 0
        session["username"] = user.username
        audit.log("register", user.id, placement=placement)
        return jsonify({"ok": True})
    except AuthError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    data = request.json or {}
    identifier, addr = str(data.get("identifier", ""))[:200], request.remote_addr or ""
    if security.throttle.blocked(identifier, addr):
        audit.log("login_throttled", None, identifier=identifier)
        return jsonify({"ok": False, "error": "Too many failed attempts. Try again later."}), 429
    try:
        user = authenticate_user(identifier, data.get("password", ""))
        if rbac.load_principal(user.id) is None and user.tenant_id is not None:
            audit.record("login_denied", user_id=user.id, tenant_id=user.tenant_id, decision="deny", outcome="denied",
                         reason="account or bank disabled", risk="medium")
            return jsonify({"ok": False, "error": "This account is disabled."}), 403
        security.throttle.success(identifier, addr)
        return _after_primary_auth(user, "password")
    except AuthError as exc:
        security.throttle.failure(identifier, addr)
        audit.log("login_failed", None, identifier=identifier)
        return jsonify({"ok": False, "error": str(exc)}), 400


def _complete_login(user, method: str):
    old_sid = session.get("sid")
    session.clear()
    if old_sid:
        session_store.reset(old_sid)
    session["user_id"] = user.id
    session["epoch"] = user.session_epoch or 0
    session["username"] = user.username
    session["auth_method"] = method
    audit.record("login", user_id=user.id, tenant_id=user.tenant_id, action="auth:login", decision="allow", outcome="success", risk="low",
                 method=method)
    return jsonify({"ok": True})


def _mfa_required_for(user) -> bool:
    if user.tenant_id is None:
        return bool(user.mfa_enabled)
    import json as _json
    db = get_session()
    try:
        t = db.get(Tenant, user.tenant_id)
        settings = _json.loads(t.settings_json or "{}") if t else {}
    finally:
        db.close()
    return bool(user.mfa_enabled or settings.get("mfa_required"))


def _after_primary_auth(user, method: str, idp_mfa: bool = False):
    """Password or SSO succeeded. With MFA enabled or required by the bank the session stays *pending*: it carries no user_id, so
    every protected route still refuses it (no alternate path can skip the second factor)."""
    if not _mfa_required_for(user) or idp_mfa:
        return _complete_login(user, method + ("+idp_mfa" if idp_mfa else ""))
    session.clear()
    session["mfa_pending"] = {"user_id": user.id, "epoch": user.session_epoch or 0, "method": method, "since": int(time.time())}
    if user.mfa_enabled:
        audit.record("mfa_challenge", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="pending", outcome="challenge", risk="low")
        return jsonify({"ok": True, "mfa_required": True})
    audit.record("mfa_enrolment_required", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="pending", outcome="enrol", risk="low")
    return jsonify({"ok": True, "mfa_enrollment_required": True})


def _mfa_subject():
    """(user, pending) for MFA endpoints: a fully logged-in user, or a password-verified pending session (valid 10 minutes)."""
    from models import AppUser
    pend = session.get("mfa_pending")
    db = get_session()
    if pend and time.time() - pend.get("since", 0) <= 600:
        user = db.get(AppUser, pend["user_id"])
        if user and (user.session_epoch or 0) == pend.get("epoch") and user.is_active is not False:
            return db, user, True
    elif session.get("user_id") and current_principal() is not None:
        return db, db.get(AppUser, session["user_id"]), False
    db.close()
    return None, None, False


@app.route("/api/auth/mfa/enroll/start", methods=["POST"])
def api_mfa_enroll_start():
    db, user, pending = _mfa_subject()
    if user is None:
        return jsonify({"ok": False, "error": "Sign in first."}), 401
    try:
        if user.mfa_enabled:
            return jsonify({"ok": False, "error": "MFA is already enabled; ask a security administrator to reset it."}), 409
        data = mfa.start_enrollment(user, user.tenant_id)
        db.commit()
        audit.record("mfa_enrolment_started", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="allow", outcome="started", risk="medium")
        return jsonify({"ok": True, "otpauth_uri": data["otpauth_uri"], "secret": data["secret"], "qr_svg": data["qr_svg"]})
    finally:
        db.close()


@app.route("/api/auth/mfa/enroll/confirm", methods=["POST"])
def api_mfa_enroll_confirm():
    db, user, pending = _mfa_subject()
    if user is None:
        return jsonify({"ok": False, "error": "Sign in first."}), 401
    key = f"mfa:{user.id}"
    try:
        if security.throttle.blocked(key, request.remote_addr or ""):
            return jsonify({"ok": False, "error": "Too many attempts. Try again later."}), 429
        try:
            codes = mfa.confirm_enrollment(user, user.tenant_id, (request.json or {}).get("code", ""))
        except mfa.MFAError as exc:
            security.throttle.failure(key, request.remote_addr or "")
            audit.record("mfa_enrolment_failed", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="deny", outcome="bad_code", risk="medium")
            return jsonify({"ok": False, "error": str(exc)}), 400
        db.commit()
        security.throttle.success(key, request.remote_addr or "")
        audit.record("mfa_enabled", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="allow", outcome="enabled", risk="medium")
        resp = {"ok": True, "recovery_codes": codes, "message": "Store these recovery codes now; they are shown only once."}
        if pending:
            method = session["mfa_pending"]["method"]
            _complete_login(user, method + "+totp")
        return jsonify(resp)
    finally:
        db.close()


@app.route("/api/auth/mfa/verify", methods=["POST"])
def api_mfa_verify():
    db, user, pending = _mfa_subject()
    if user is None or not pending:
        return jsonify({"ok": False, "error": "No sign-in is waiting for a second factor."}), 401
    key, addr = f"mfa:{user.id}", request.remote_addr or ""
    try:
        if security.throttle.blocked(key, addr):
            audit.record("mfa_throttled", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="deny", outcome="throttled", risk="high")
            return jsonify({"ok": False, "error": "Too many attempts. Try again later."}), 429
        try:
            how = mfa.verify_login(user, user.tenant_id, (request.json or {}).get("code", ""))
        except mfa.MFAError as exc:
            security.throttle.failure(key, addr)
            audit.record("mfa_failed", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="deny", outcome="bad_code", risk="medium")
            return jsonify({"ok": False, "error": str(exc)}), 400
        db.commit()
        security.throttle.success(key, addr)
        audit.record("mfa_verified", user_id=user.id, tenant_id=user.tenant_id, action="auth:mfa", decision="allow", outcome=how, risk="high" if how == "recovery" else "low")
        method = session["mfa_pending"]["method"]
        return _complete_login(user, f"{method}+{how}")
    finally:
        db.close()


@app.route("/api/admin/users/<int:user_id>/mfa/reset", methods=["POST"])
@requires("security:manage", workspace="admin")
def api_admin_mfa_reset(user_id):
    from models import AppUser
    p = current_principal()
    if user_id == p.user_id:
        return jsonify({"ok": False, "error": "You cannot reset your own MFA."}), 403
    db = get_session()
    try:
        u = db.query(AppUser).filter_by(id=user_id, tenant_id=p.tenant_id).first()
        if not u:
            return jsonify({"ok": False, "error": "Not found."}), 404
        mfa.reset(u)
        u.session_epoch = (u.session_epoch or 0) + 1
        db.commit()
    finally:
        db.close()
    audit.record("mfa_reset", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="security:manage", resource=f"user:{user_id}",
                 decision="allow", outcome="reset", risk="high")
    return jsonify({"ok": True})


@app.route("/api/admin/sso", methods=["GET", "POST"])
@requires("tenant:manage", workspace="admin")
def api_admin_sso():
    import json as _json
    p = current_principal()
    db = get_session()
    try:
        t = db.get(Tenant, p.tenant_id)
        settings = _json.loads(t.settings_json or "{}")
        if request.method == "GET":
            cfg = dict(settings.get("sso") or {})
            cfg.pop("client_secret_enc", None)
            return jsonify({"ok": True, "sso": cfg})
        d = request.json or {}
        missing = [k for k in ("issuer", "client_id", "client_secret") if not d.get(k)]
        if missing:
            return jsonify({"ok": False, "error": "Missing: " + ", ".join(missing)}), 400
        roles = [r for r in d.get("default_roles", []) if r not in sso.ADMIN_ROLES]
        settings["sso"] = {"issuer": str(d["issuer"]).rstrip("/"), "client_id": str(d["client_id"]),
                           "client_secret_enc": crypto_utils.encrypt(str(d["client_secret"]), tenant_id=p.tenant_id),
                           "link_by_verified_email": bool(d.get("link_by_verified_email")), "auto_provision": bool(d.get("auto_provision")),
                           "default_roles": roles, "allowed_domains": [str(x).lower() for x in d.get("allowed_domains", [])],
                           "trust_idp_mfa": bool(d.get("trust_idp_mfa")), "allow_http_loopback": bool(d.get("allow_http_loopback")) and not Config.PRODUCTION}
        t.settings_json = _json.dumps(settings)
        db.commit()
    finally:
        db.close()
    audit.record("sso_configured", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="tenant:manage", resource="sso",
                 decision="allow", outcome="configured", risk="high")
    return jsonify({"ok": True})


def _sso_tenant(slug):
    import json as _json
    db = get_session()
    try:
        t = db.query(Tenant).filter_by(slug=slug).first()
        if not t or t.status != "active":
            return None, None
        cfg = (_json.loads(t.settings_json or "{}") or {}).get("sso")
        db.expunge(t)
        return t, cfg
    finally:
        db.close()


@app.route("/api/auth/sso/<slug>/start", methods=["GET"])
def api_sso_start(slug):
    t, cfg = _sso_tenant(slug)
    if not cfg:
        return jsonify({"ok": False, "error": "Single sign-on is not configured for this organisation."}), 404
    try:
        url, stored = sso.begin(cfg, url_for("api_sso_callback", slug=slug, _external=True))
    except sso.SSOError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    session.clear()
    session["sso_pending"] = {**stored, "slug": slug}
    return redirect(url)


@app.route("/api/auth/sso/<slug>/callback", methods=["GET"])
def api_sso_callback(slug):
    t, cfg = _sso_tenant(slug)
    stored = session.pop("sso_pending", None)
    if not cfg:
        return jsonify({"ok": False, "error": "Single sign-on is not configured for this organisation."}), 404
    if not stored or stored.get("slug") != slug:
        stored = None
    try:
        claims = sso.finish(cfg, request.args.to_dict(), stored, crypto_utils.decrypt(cfg["client_secret_enc"], tenant_id=t.id))
        db = get_session()
        try:
            tenant = db.get(Tenant, t.id)
            user, how = sso.resolve_account(db, tenant, cfg, claims)
            if isinstance(user, dict):
                from core.auth import register_user as _reg
                new = _reg(user["username"], user["email"], secrets.token_urlsafe(32))
                rbac.add_user_to_tenant(new.id, tenant.id, user["roles"])
                u = db.get(type(new), new.id)
                u.sso_issuer, u.sso_subject = user["iss"], user["sub"]
                user = u
            db.commit()
            db.refresh(user)
            db.expunge(user)
        finally:
            db.close()
    except (sso.SSOError, AuthError) as exc:
        audit.record("sso_login_failed", tenant_id=t.id if t else None, action="auth:sso", decision="deny", outcome="rejected", risk="medium", reason=str(exc)[:200])
        return jsonify({"ok": False, "error": str(exc)}), getattr(exc, "status", 400)
    if rbac.load_principal(user.id) is None:
        return jsonify({"ok": False, "error": "This account is disabled."}), 403
    audit.record("sso_login", user_id=user.id, tenant_id=user.tenant_id, action="auth:sso", decision="allow", outcome=how, risk="low")
    amr = claims.get("amr") or []
    idp_mfa = bool(cfg.get("trust_idp_mfa")) and any(a in ("mfa", "otp", "hwk", "swk", "fpt") for a in amr)
    resp = _after_primary_auth(user, "sso", idp_mfa)
    if resp.get_json().get("ok") and session.get("user_id"):
        return redirect(url_for("index"))
    return resp


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    audit.log("logout", session.get("user_id"))
    rbac.revoke_sessions(session.get("user_id"))
    session_store.reset(_sid())
    session.clear()
    return jsonify({"ok": True})


# -------------------------------------------------------- saved connections
@app.route("/api/connections", methods=["GET"])
@requires("connection:use")
def list_connections():
    db = get_session()
    try:
        p = current_principal()
        conns = [c for c in db.query(SavedConnection).filter_by(tenant_id=p.tenant_id).order_by(SavedConnection.id.desc()).all()
                 if rbac.can_use_connection(p, c).allowed]
        return jsonify({"ok": True, "connections": [
            {"id": c.id, "name": c.name, "db_type": c.db_type, "database": c.database,
             "host": c.host} for c in conns
        ]})
    finally:
        db.close()


@app.route("/api/connections", methods=["POST"])
@requires("connection:manage", workspace="advanced")
def save_connection():
    data = request.json or {}
    name = (data.get("name") or "").strip()
    db_type = data.get("db_type", "")
    if not name or db_type not in db_connector.SUPPORTED_DB_TYPES:
        return jsonify({"ok": False, "error": "Name and a valid database type are required."}), 400
    if db_type not in db_connector.enabled_db_types():
        return jsonify({"ok": False, "error": db_connector.OUT_OF_SCOPE_MESSAGE.format(db=db_type)}), 400
    if db_type == "sqlite" and not _allowed_sqlite_path(data.get("sqlite_path", "")):
        return jsonify({"ok": False, "error": "SQLite connections must use an uploaded database file."}), 400

    db = get_session()
    try:
        conn = SavedConnection(
            user_id=_uid(), tenant_id=current_principal().tenant_id, visibility=("tenant" if data.get("shared") else "private"), name=name, db_type=db_type,
            host=data.get("host", ""), port=str(data.get("port", "")),
            database=data.get("database", ""), username=data.get("username", ""),
            encrypted_password=crypto_utils.encrypt(data.get("password", ""), tenant_id=current_principal().tenant_id),
            sqlite_path=data.get("sqlite_path", ""),
        )
        db.add(conn)
        db.commit()
        audit.record("connection_created", user_id=_uid(), tenant_id=conn.tenant_id, action="connection:create", resource=f"connection:{conn.id}",
                     decision="allow", outcome="success", risk="medium", db_type=db_type)
        return jsonify({"ok": True, "id": conn.id})
    finally:
        db.close()


@app.route("/api/connections/<int:conn_id>", methods=["DELETE"])
@requires("connection:manage", workspace="advanced")
def delete_connection(conn_id):
    db = get_session()
    try:
        p = current_principal()
        conn = db.query(SavedConnection).filter_by(id=conn_id, tenant_id=p.tenant_id).first()
        if not conn or not (conn.user_id == p.user_id or p.has("tenant:manage")):
            audit.record("authz_denied", user_id=p.user_id, tenant_id=p.tenant_id, action="connection:delete", resource=f"connection:{conn_id}",
                         decision="deny", outcome="denied", risk="medium")
            return jsonify({"ok": False, "error": "Not found."}), 404
        session_store.release_connection(_uid(), conn_id)
        removed = data_lifecycle.delete_connection_data(conn, actor_id=p.user_id)
        db.query(ConnectionGrant).filter_by(connection_id=conn.id).delete()
        db.delete(conn)
        db.commit()
        audit.record("connection_deleted", user_id=p.user_id, tenant_id=p.tenant_id, action="connection:delete", resource=f"connection:{conn_id}",
                     decision="allow", outcome="success", risk="medium")
        return jsonify({"ok": True, "removed": removed})
    finally:
        db.close()


# -------------------------------------------------------------- connect ---
def _saved_key_and_label(conn: SavedConnection) -> tuple[str, str]:
    sqlite_name = os.path.basename(conn.sqlite_path or "").split("_", 1)[-1]
    return (indexer.make_connection_key(_uid(), conn.db_type, saved_id=conn.id),
            indexer.make_label(conn.db_type, conn.host, conn.database, sqlite_name))


_KEY_CONNECTION: dict = {}


_SHARED_SCOPE_KINDS = ("database", "tenant", "platform")


def _confirmed_meanings(user_id: int, key: str, schema) -> dict:
    """Approved data-dictionary meanings visible to this user for this connection (user, team, database, tenant, platform scopes).
    A saved connection's index is shared by everyone allowed to use it, so only the meanings everyone shares are built into it
    (database, organisation, platform); personal and team meanings still apply to each person's own questions at answer time."""
    principal = rbac.load_principal(user_id)
    if principal is None:
        return {}
    conn_id = int(key.split(":", 1)[1]) if indexer.is_shared_key(key) else _KEY_CONNECTION.get(key)
    scopes = approvals.visible_scopes(principal, key, conn_id)
    if indexer.is_shared_key(key):
        scopes = [s for s in scopes if s[2] in _SHARED_SCOPE_KINDS]
    return data_dictionary.confirmations(scopes, schema)


indexer.set_confirmation_provider(_confirmed_meanings)


def _saved_connection_owner(_user_id: int, key: str) -> int | None:
    """Owner of a saved connection ('saved:<id>'): its single shared index is stored under this id (indexer.index_owner)."""
    db = get_session()
    try:
        conn = db.get(SavedConnection, int(key.split(":", 1)[1]))
        return conn.user_id if conn is not None else None
    except (ValueError, IndexError):
        return None
    finally:
        db.close()


indexer.set_index_owner_provider(_saved_connection_owner)


def _index_uid(key: str | None) -> int:
    """The id the open connection's index is stored under: the connection owner's for a saved connection (shared), the person's
    own otherwise. Every caller reaches this only with a connection the person may use (checked at connect and on every request)."""
    return indexer.get_manager().index_owner(_uid(), key) if key else _uid()


def _may_build_shared_index(key: str | None) -> bool:
    """Who may start, force or feed a rebuild of an index: anyone for their own ad-hoc index; for a shared index the connection
    owner or someone holding index:manage. Readers of a shared index never start an indexing job by connecting or asking."""
    if not key or _index_uid(key) == _uid():
        return True
    p = current_principal()
    return bool(p and p.has("index:manage"))


def _start_indexing(state, engine, schema, key: str, label: str, db_type: str, force: bool = False) -> dict:
    state.connection_key, state.connection_label, state.db_type = key, label, db_type
    if getattr(state, "connection_id", None):
        _KEY_CONNECTION[key] = state.connection_id
    owner = _index_uid(key)
    mgr = indexer.get_manager()
    # Phase 5.3: a saved connection can be reopened by the worker process (by id; credentials stay encrypted in the app DB). The
    # job runs for the index owner; the requester is kept so the worker re-checks that this person may still use the connection.
    mgr.set_job_ref(owner, key, {"saved_connection_id": int(state.connection_id), "user_id": _uid()}
                    if getattr(state, "connection_id", None) else None)
    if not Config.RAG_ENABLED:
        return {"state": "disabled", "progress": 0, "message": "Semantic indexing is disabled.", "error": ""}
    if not _may_build_shared_index(key):
        # a reader of a shared index: use it as it is; granting access never starts indexing
        status = mgr.status(owner, key, schema.fingerprint)
        if status.get("state") in ("none", "failed"):
            status["message"] = ("This database has not been prepared yet. Its owner or an administrator needs to open it once "
                                 "so DataPilot can learn it.")
        return status
    return mgr.ensure(owner, key, engine, schema, label=label, db_type=db_type, force=force)


def _discard_unused_engine(engine, state) -> None:
    if engine is not None and state.engine is not engine:
        db_connector.dispose_engine(engine)


def _connect_engine_from_saved(conn: SavedConnection):
    tenant_id = conn.tenant_id
    if conn.db_type == "sqlite":
        if not _allowed_sqlite_path(conn.sqlite_path):
            raise DBConnectionError("This saved SQLite connection points outside the allowed upload folder.")
        return db_connector.connect("sqlite", sqlite_path=conn.sqlite_path)
    return db_connector.connect(
        conn.db_type, host=conn.host, port=conn.port, database=conn.database,
        username=conn.username, password=crypto_utils.decrypt(conn.encrypted_password, tenant_id=tenant_id),
    )


def resolve_job_connection(ref: dict):
    """Worker role (Phase 5.3): reopen the saved connection a durable job refers to. The requesting user must still be allowed
    to use it (access may have been revoked after the job was queued)."""
    db = get_session()
    try:
        saved = db.query(SavedConnection).filter_by(id=int(ref["saved_connection_id"])).first()
        principal = rbac.load_principal(int(ref["user_id"]))
        decision = rbac.can_use_connection(principal, saved) if (saved and principal) else None
        if not saved or not decision or not decision.allowed:
            raise DBConnectionError("The connection of this job no longer exists or may no longer be used by its user.")
        return _connect_engine_from_saved(saved)
    finally:
        db.close()


@app.route("/api/connect", methods=["POST"])
@requires("connection:use")
def api_connect():
    state = session_store.get(_sid())
    saved_connection_id = None
    conn_key, conn_label, conn_db_type = None, "", ""
    engine = None
    uploaded_path = None

    try:
        is_json = bool(request.is_json)
        payload_in = (request.json or {}) if is_json else request.form
        conn_id = payload_in.get("connection_id")

        if conn_id:
            db = get_session()
            try:
                p = current_principal()
                saved = db.query(SavedConnection).filter_by(id=int(conn_id), tenant_id=p.tenant_id).first()
                decision = rbac.can_use_connection(p, saved) if saved else None
            finally:
                db.close()
            if not saved or not decision.allowed:
                audit.record("authz_denied", user_id=p.user_id, tenant_id=p.tenant_id, action="connection:use", resource=f"connection:{conn_id}",
                             decision="deny", outcome="denied", reason=(decision.reason if decision else "not found"), risk="medium")
                return jsonify({"ok": False, "error": "Saved connection not found."}), 404
            engine = _connect_engine_from_saved(saved)
            saved_connection_id = saved.id
            conn_key, conn_label = _saved_key_and_label(saved)
            conn_db_type = saved.db_type
        else:
            if not current_principal().has("connection:manage"):
                audit.record("authz_denied", user_id=_uid(), tenant_id=current_principal().tenant_id, action="connection:adhoc",
                             decision="deny", outcome="denied", risk="medium")
                return jsonify({"ok": False, "error": "Choose a connection shared with you; entering new credentials requires connection:manage."}), 403
            db_type = payload_in.get("db_type", "")
            sqlite_path = ""
            sqlite_name = ""
            if db_type == "sqlite":
                if "sqlite_file" in request.files and request.files["sqlite_file"].filename:
                    f = request.files["sqlite_file"]
                    sqlite_name = secure_filename(f.filename) or "upload.db"
                    sqlite_path = os.path.join(UPLOAD_DIR, f"{_sid()}_{sqlite_name}")
                    f.save(sqlite_path)
                    uploaded_path = sqlite_path
                else:
                    sqlite_name = "demo_company.db"
                    sqlite_path = os.path.join(SAMPLE_DIR, sqlite_name)
                engine = db_connector.connect("sqlite", sqlite_path=sqlite_path)
            else:
                engine = db_connector.connect(
                    db_type,
                    host=payload_in.get("host", ""), port=payload_in.get("port", ""),
                    database=payload_in.get("database", ""), username=payload_in.get("username", ""),
                    password=payload_in.get("password", ""),
                )

            if saved_connection_id is None:
                conn_db_type = db_type
                conn_key = indexer.make_connection_key(
                    _uid(), db_type, None, payload_in.get("host", ""), payload_in.get("port", ""),
                    payload_in.get("database", ""), sqlite_name)
                conn_label = indexer.make_label(db_type, payload_in.get("host", ""),
                                                 payload_in.get("database", ""), sqlite_name)

            # Optionally save this profile for reuse next time.
            save_name = payload_in.get("save_as")
            if save_name:
                db = get_session()
                try:
                    record = SavedConnection(
                        user_id=_uid(), name=save_name, db_type=db_type,
                        host=payload_in.get("host", ""), port=str(payload_in.get("port", "")),
                        database=payload_in.get("database", ""), username=payload_in.get("username", ""),
                        encrypted_password=crypto_utils.encrypt(payload_in.get("password", ""), tenant_id=current_principal().tenant_id),
                        sqlite_path=sqlite_path if db_type == "sqlite" else "", tenant_id=current_principal().tenant_id,
                    )
                    db.add(record)
                    db.commit()
                    saved_connection_id = record.id
                    conn_key = indexer.make_connection_key(_uid(), db_type, saved_id=record.id)
                finally:
                    db.close()

        schema = db_connector.introspect_schema(engine)
        session_store.replace_engine(state, engine)
        state.user_id = _uid()
        state.schema = schema
        state.connection_id = saved_connection_id
        state.sqlite_path = (sqlite_path if (not conn_id and db_type == "sqlite" and saved_connection_id is None) else "")
        state.last_sql = ""
        state.last_result = None
        index_status = _start_indexing(state, engine, schema, conn_key, conn_label, conn_db_type)

        # Start a fresh conversation tied to this connection.
        db = get_session()
        try:
            convo = Conversation(user_id=_uid(), connection_id=saved_connection_id,
                                  title=f"Chat about {schema.dbms} database")
            db.add(convo)
            db.commit()
            state.conversation_id = convo.id
        finally:
            db.close()

        visible = _protection(state).visible_schema()
        table_summary = [
            {"table": t, "columns": [c["name"] for c in info["columns"]]}
            for t, info in visible.tables.items()
        ]
        audit.record("database_connected", user_id=_uid(), tenant_id=current_principal().tenant_id, action="connection:use",
                     resource=f"connection:{saved_connection_id}" if saved_connection_id else "adhoc", database=conn_label, decision="allow",
                     outcome="success", risk="low", tables=len(schema.tables))
        can_explore = current_principal().can_access_workspace("advanced")
        return jsonify({
            "ok": True, "dbms": schema.dbms, "tables": table_summary if can_explore else [], "connection_id": saved_connection_id,
            "saved": saved_connection_id is not None,
            "table_count": len(table_summary) if can_explore else 0, "conversation_id": state.conversation_id,
            "index": index_status if can_explore else None,
        })
    except DBConnectionError as exc:
        _discard_unused_engine(engine, state)
        if uploaded_path and engine is None and os.path.isfile(uploaded_path):
            os.remove(uploaded_path)
        return jsonify({"ok": False, "error": redact_secrets(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        _discard_unused_engine(engine, state)
        return jsonify({"ok": False, "error": f"Unexpected error: {redact_secrets(exc)}"}), 500


@app.route("/api/session/connection", methods=["GET"])
@login_required
def api_session_connection():
    """The database open in this browser session, so a page reload continues where the person was instead of showing
    "no database connected". It answers after the access check of every request (_enforce_live_connection_access): a database
    whose access was revoked is already closed here. Only the conversation's own messages are returned, and only while readable."""
    p = current_principal()
    if p is None:
        return jsonify({"ok": False, "error": "Please log in."}), 401
    sid = session.get("sid")
    state = session_store.peek(sid) if sid else None
    if state is None or state.engine is None or state.schema is None:
        return jsonify({"ok": True, "connected": False})
    can_explore = p.can_access_workspace("advanced")
    visible = _protection(state).visible_schema().tables if can_explore else {}
    messages = []
    cid = getattr(state, "conversation_id", None)
    if cid:
        db = get_session()
        try:
            convo = (db.query(Conversation).filter_by(id=cid, user_id=p.user_id).filter(_readable_conversation_filter(db, p)).first())
            messages = [{"role": m.role, "content": m.content, "sql": m.sql_text} for m in convo.messages] if convo else []
        finally:
            db.close()
    index_status = (indexer.get_manager().status(_index_uid(state.connection_key), state.connection_key, state.schema.fingerprint)
                    if can_explore and state.connection_key else None)
    return jsonify({"ok": True, "connected": True, "dbms": state.schema.dbms, "connection_id": getattr(state, "connection_id", None),
                    "conversation_id": cid, "messages": messages, "index": index_status,
                    "tables": [{"table": t, "columns": [c["name"] for c in info["columns"]]} for t, info in visible.items()],
                    "table_count": len(visible) if can_explore else 0})


@app.route("/api/disconnect", methods=["POST"])
@requires("connection:use")
def api_disconnect():
    session_store.reset(_sid())
    return jsonify({"ok": True})


# ------------------------------------------------------------------ chat ---
def _recent_history(conversation_id: int, limit: int = 6) -> list[dict]:
    db = get_session()
    try:
        msgs = (
            db.query(Message)
            .filter_by(conversation_id=conversation_id)
            .order_by(Message.id.desc())
            .limit(limit)
            .all()
        )
        return [{"role": m.role, "content": m.content} for m in reversed(msgs)]
    finally:
        db.close()


def _save_message(conversation_id: int, role: str, content: str, sql_text: str = ""):
    db = get_session()
    try:
        db.add(Message(conversation_id=conversation_id, role=role, content=content, sql_text=sql_text))
        db.commit()
    finally:
        db.close()


def _ensure_conversation(state, question: str) -> None:
    """The active conversation may have been deleted from the history while the database stays connected: the next question then
    starts a new conversation on the same connection instead of writing into a deleted one."""
    db = get_session()
    try:
        cid = getattr(state, "conversation_id", None)
        if cid and db.query(Conversation.id).filter_by(id=cid, user_id=_uid()).first():
            return
        convo = Conversation(user_id=_uid(), connection_id=getattr(state, "connection_id", None),
                             title=f"Chat about {state.schema.dbms} database")
        db.add(convo)
        db.commit()
        state.conversation_id = convo.id
    finally:
        db.close()


@app.route("/api/chat", methods=["POST"])
@requires("query:run")
def api_chat():
    state = session_store.get(_sid())
    if not state.engine or not state.schema:
        return jsonify({"ok": False, "error": "Connect to a database first."}), 400

    question = str((request.json or {}).get("message", "")).strip()
    if not question:
        return jsonify({"ok": False, "error": "Empty message."}), 400
    if len(question) > Config.MAX_QUESTION_CHARS:
        return jsonify({"ok": False, "error": f"Question is too long (limit {Config.MAX_QUESTION_CHARS} characters)."}), 400

    _ensure_conversation(state, question)
    history = _recent_history(state.conversation_id)
    _save_message(state.conversation_id, "user", question)
    raw_sql = ""

    try:
        p = current_principal()
        protection = _protection(state)
        approved = feedback.get_store().approved_columns(_uid(), state.connection_key) if getattr(state, "connection_key", None) else set()
        outcome = text_to_sql.run_question(user_id=_uid(), state=state, question=question, history=history, protection=protection,
                                           approved_columns=approved)
        raw_sql = outcome.raw_sql
        rag = outcome.rag
        denied_by_policy = outcome.status == "blocked" and "Not permitted for your role" in (outcome.error or "")
        audit.record("query_denied" if denied_by_policy else "query", user_id=_uid(), tenant_id=p.tenant_id, roles=list(p.roles),
                     action="query:run", database=state.connection_label, resource=f"connection:{getattr(state, 'connection_id', None)}",
                     decision="deny" if denied_by_policy else "allow", outcome=outcome.status, risk="medium" if denied_by_policy else "low",
                     reason=(outcome.error[:200] if denied_by_policy else None), sql=outcome.sql or raw_sql,
                     row_count=(outcome.result or {}).get("row_count"), tables=(rag or {}).get("tables"), attempts=outcome.attempts,
                     learned=(rag or {}).get("learned"), classifications=(outcome.result or {}).get("classifications"),
                     masked=(outcome.result or {}).get("masked_columns"), warnings=len(outcome.warnings))

        if outcome.status == "clarification":
            _save_message(state.conversation_id, "assistant", outcome.clarification)
            return jsonify({
                "ok": True, "clarification": outcome.clarification, "narration": outcome.clarification,
                "sql": "", "columns": [], "rows": [], "row_count": 0, "execution_time_ms": 0,
                "warnings": outcome.warnings, "rag": rag,
            })
        if outcome.status == "indexing":
            _save_message(state.conversation_id, "error", outcome.error)
            return jsonify({"ok": False, "error": outcome.error, "rag": rag}), 409
        if outcome.status == "blocked":
            _save_message(state.conversation_id, "error", f"Blocked query: {outcome.error}", raw_sql)
            return jsonify({"ok": False, "error": outcome.error, "sql": raw_sql, "rag": rag}), 400
        if outcome.status == "error":
            _save_message(state.conversation_id, "error", outcome.error, raw_sql)
            return jsonify({"ok": False, "error": outcome.error, "sql": raw_sql, "rag": rag}), 400

        result = outcome.result
        state.last_sql = outcome.sql
        state.last_result = result
        state.last_question = question
        _save_message(state.conversation_id, "assistant", outcome.narration, outcome.sql)

        return jsonify({
            "ok": True, "sql": outcome.sql, "narration": outcome.narration, "summary": outcome.summary, "chart": outcome.chart,
            "columns": result["columns"], "rows": result["rows"], "truncated": bool(result.get("truncated")),
            "row_count": result["row_count"], "execution_time_ms": result["execution_time_ms"],
            "warnings": outcome.warnings, "rag": rag, "attempts": outcome.attempts,
            "total_rows": result.get("total_rows"), "source": result.get("source", "sql"),
            "parts": outcome.parts, "timings_ms": outcome.timings_ms, "conversation_id": state.conversation_id,
        })
    except llm_engine.LLMError as exc:
        message = _LLM_ERROR_TEXT.get(exc.kind, "The AI service could not answer right now; please try again.")
        if exc.kind == "quota" and getattr(exc, "scope", None) == "day":
            message = _LLM_ERROR_TEXT["quota_day"]
        _save_message(state.conversation_id, "error", message, raw_sql)
        audit.record("llm_unavailable", user_id=_uid(), tenant_id=current_principal().tenant_id, action="query:run", decision="allow",
                     outcome=exc.kind, risk="low")
        return jsonify({"ok": False, "error": message, "llm_error": exc.kind, "llm_error_scope": getattr(exc, "scope", None)}), 503
    except Exception as exc:  # noqa: BLE001
        message = f"Unexpected error: {redact_secrets(exc)}"
        _save_message(state.conversation_id, "error", message, raw_sql)
        return jsonify({"ok": False, "error": message}), 500


_LLM_ERROR_TEXT = {
    "config": "The local AI model is not set up. An administrator must run the local model server (Ollama), install the model "
              "(LLM_MODEL) and point LLM_BASE_URL at it; scripts/check_llm.py shows what is missing.",
    "auth": "The local model server rejected the configured access token (LLM_API_KEY).",
    "quota": "The local model gateway asked to slow down. Please try again in a minute.",
    "quota_day": "The local model gateway paused requests. Please try again later.",
    "incomplete": "The AI model stopped before finishing its answer, so nothing was run. Please try again or simplify the question.",
    "context_overflow": "The question needed more database context than the AI model accepts. Please narrow the question.",
    "bad_request": "The local model server rejected the request (configuration problem). An administrator should run scripts/check_llm.py.",
    "unavailable": "The local AI model is busy or not running. Please try again shortly.",
    "blocked": "The local model server could not be reached (network policy).",
    "bad_response": "The AI model returned an unusable answer. Please rephrase or try again.",
}


# ---------------------------------------------------------- semantic index ---
def _require_connection():
    state = session_store.get(_sid())
    if not state.engine or not state.schema or not state.connection_key:
        return None, (jsonify({"ok": False, "error": "Connect to a database first."}), 400)
    return state, None


@app.route("/api/index/status", methods=["GET"])
@requires("schema:view", workspace="advanced")
def api_index_status():
    state, error = _require_connection()
    if error:
        return error
    status = indexer.get_manager().status(_index_uid(state.connection_key), state.connection_key, state.schema.fingerprint)
    return jsonify({"ok": True, "index": status, "label": state.connection_label})


@app.route("/api/index/refresh", methods=["POST"])
@requires("index:manage", workspace="advanced")
def api_index_refresh():
    state, error = _require_connection()
    if error:
        return error
    force = bool((request.json or {}).get("force"))
    try:
        with db_connector.engine_lease(state.engine):
            schema = db_connector.introspect_schema(state.engine)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"Could not read the schema: {redact_secrets(exc)}"}), 400
    state.schema = schema
    status = _start_indexing(state, state.engine, schema, state.connection_key, state.connection_label,
                             state.db_type, force=force)
    return jsonify({"ok": True, "index": status})


@app.route("/api/index/summary", methods=["GET"])
@requires("schema:view", workspace="advanced")
def api_index_summary():
    state, error = _require_connection()
    if error:
        return error
    return jsonify({"ok": True, **indexer.get_manager().summary(_index_uid(state.connection_key), state.connection_key)})


@app.route("/api/index/definitions", methods=["GET", "POST", "DELETE"])
@requires("feedback:submit", workspace="advanced")
def api_index_definitions():
    state, error = _require_connection()
    if error:
        return error
    manager = indexer.get_manager()
    if request.method == "GET":
        return jsonify({"ok": True, "definitions": manager.store.list_definitions(_index_uid(state.connection_key), state.connection_key)})
    if not _may_build_shared_index(state.connection_key):
        return jsonify({"ok": False, "error": "This database is shared with you; its definitions are maintained by its owner or an "
                                       "administrator. Suggest a meaning through feedback instead."}), 403
    data = request.json or {}
    target = (data.get("object") or "").strip()
    kind, _, name = target.partition(":")
    table, _, column = (name, "", "") if kind == "table" else name.rpartition(".")
    info = state.schema.tables.get(table)
    valid = info is not None and (
        (kind == "table" and not column) or
        (kind == "column" and column in {c["name"] for c in info["columns"]}))
    if not valid:
        return jsonify({"ok": False, "error": "Use object = 'table:<name>' or 'column:<table>.<column>' of this database."}), 400
    if request.method == "DELETE":
        manager.store.delete_definition(_index_uid(state.connection_key), state.connection_key, target)
    else:
        definition = " ".join(str(data.get("definition") or "").split())[:500]
        if not definition:
            return jsonify({"ok": False, "error": "A definition is required."}), 400
        manager.store.put_definition(_index_uid(state.connection_key), state.connection_key, target, definition)
    audit.record("definition_changed", user_id=_uid(), tenant_id=current_principal().tenant_id, action="feedback:submit", resource=target,
                 decision="allow", outcome="deleted" if request.method == "DELETE" else "saved", risk="low", scope="user")
    status = manager.ensure(_index_uid(state.connection_key), state.connection_key, state.engine, state.schema,
                            label=state.connection_label, db_type=state.db_type, rebuild=True)
    return jsonify({"ok": True, "index": status})


# ---------------------------------------------------------- data dictionary ---
def _dictionary_context():
    state, error = _require_connection()
    if error:
        return None, None, error
    return state, current_principal(), None


def _dictionary_payload(state, p) -> dict:
    mgr = indexer.get_manager()
    scopes = approvals.visible_scopes(p, state.connection_key, getattr(state, "connection_id", None))
    conf = data_dictionary.confirmations(scopes, state.schema)
    cid = getattr(state, "connection_id", None)
    pending = [a for a in approvals.get_service().list(p, ["awaiting_confirmation"])
               if a.get("connection_key") == state.connection_key or (cid and a.get("connection_id") == cid)]
    return data_dictionary.listing(mgr.store, _index_uid(state.connection_key), state.connection_key, state.schema, conf, pending,
                                   data_dictionary.relationship_decisions(scopes, state.schema))


@app.route("/api/business-rules", methods=["GET", "POST", "DELETE"])
@requires("learning:manage")
def api_business_rules():
    """Versioned business rules of the current connection, scoped to the caller's organisation (core/business_rules.py).
    GET lists active rules (+ ?history=<name>); POST {name, definition, tables, kind: rule|term, source: user|data_owner|documentation,
    evidence, confidence, owner, dependencies, effective_from} creates or versions an entry; POST {name, validate: true|false} confirms
    or rejects a proposal; DELETE {name} retires it."""
    state, p, error = _dictionary_context()
    if error:
        return error
    store = business_rules.get_store()
    tenant = p.tenant_id if p.tenant_id is not None else f"user:{p.user_id}"
    if request.method == "GET":
        if request.args.get("history"):
            return jsonify({"ok": True, "history": store.history(tenant, state.connection_key, request.args["history"])})
        return jsonify({"ok": True, "rules": store.active(tenant, state.connection_key)})
    body = request.get_json(silent=True) or {}
    if request.method == "DELETE":
        ok = store.retire(tenant, state.connection_key, str(body.get("name") or ""))
        audit.record("business_rule_retire", user_id=p.user_id, tenant_id=p.tenant_id, action="learning:manage", decision="allow",
                     outcome="success" if ok else "not_found", risk="medium", detail={"name": body.get("name")})
        return (jsonify({"ok": True}), 200) if ok else (jsonify({"ok": False, "error": "No active rule with that name."}), 404)
    tables = [t for t in (body.get("tables") or []) if t in state.schema.tables]
    if body.get("validate") is not None:  # a person confirms or rejects a proposed rule/term
        rule = store.validate(tenant, state.connection_key, str(body.get("name") or ""), p.user_id, accept=bool(body.get("validate")))
        if rule is None:
            return jsonify({"ok": False, "error": "No active rule with that name."}), 404
        audit.record("business_rule_validate", user_id=p.user_id, tenant_id=p.tenant_id, action="learning:manage", decision="allow",
                     outcome=rule["validation"], risk="medium", detail={"name": rule["name"], "version": rule["version"]})
        return jsonify({"ok": True, "rule": rule}), 200
    source = str(body.get("source") or "user")
    if source not in ("user", "data_owner", "documentation"):  # engine sources are written by the engine, never through the API
        return jsonify({"ok": False, "error": "source must be user, data_owner or documentation"}), 400
    try:
        rule = store.upsert(tenant, state.connection_key, str(body.get("name") or ""), str(body.get("definition") or ""), tables, p.user_id,
                            kind=str(body.get("kind") or "rule"), source=source, evidence=str(body.get("evidence") or "")[:2000],
                            confidence=float(body.get("confidence", 1.0)), owner=str(body.get("owner") or "")[:200],
                            dependencies=[str(d) for d in (body.get("dependencies") or [])][:20],
                            effective_from=str(body.get("effective_from") or "")[:10])
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    audit.record("business_rule_change", user_id=p.user_id, tenant_id=p.tenant_id, action="learning:manage", decision="allow",
                 outcome="success", risk="medium", detail={"name": rule["name"], "version": rule["version"], "tables": tables})
    return jsonify({"ok": True, "rule": rule}), 201


@app.route("/api/dictionary/import", methods=["POST"])
@requires("learning:manage", workspace="advanced")
def api_dictionary_import():
    """Imports the organisation's documentation (column descriptions) for the current connection: JSON {csv: "<text>", table:
    "<name, for a per-table description file>"} or {rows: [{table, column, description}]}. Only objects of the live schema are
    stored; the semantic index is rebuilt so retrieval uses them (core/doc_import.py)."""
    from core import doc_import
    state, p, error = _dictionary_context()
    if error:
        return error
    body = request.get_json(silent=True) or {}
    if body.get("rows"):
        rows = [{"table": str(r.get("table") or ""), "column": str(r.get("column") or ""),
                 "description": " ".join(str(r.get("description") or "").split())[:doc_import.MAX_TEXT]}
                for r in body["rows"][:5000] if isinstance(r, dict)]
    elif body.get("csv"):
        if len(body["csv"]) > 2_000_000:
            return jsonify({"ok": False, "error": "Documentation file too large (2 MB limit)."}), 413
        rows = doc_import.parse_rows(str(body["csv"]), table=str(body.get("table") or "") or None)
    else:
        return jsonify({"ok": False, "error": "Send csv text or rows."}), 400
    mgr = indexer.get_manager()
    res = doc_import.import_rows(mgr.store, _index_uid(state.connection_key), state.connection_key, state.schema, rows)
    mgr.ensure(_index_uid(state.connection_key), state.connection_key, state.engine, state.schema, label=state.connection_label, db_type=state.db_type, force=True)
    audit.record("documentation_import", user_id=p.user_id, tenant_id=p.tenant_id, action="learning:manage", decision="allow",
                 outcome="success", risk="medium", detail={"imported": res["imported"], "rejected": res["rejected_count"]})
    return jsonify({"ok": True, **res})


@app.route("/api/dictionary", methods=["GET"])
@requires("schema:view", workspace="advanced")
def api_dictionary():
    state, p, error = _dictionary_context()
    if error:
        return error
    if _may_build_shared_index(state.connection_key):  # viewing the dictionary of a shared database never starts its indexing
        indexer.get_manager().ensure(_index_uid(state.connection_key), state.connection_key, state.engine, state.schema, label=state.connection_label, db_type=state.db_type)
    out = _dictionary_payload(state, p)
    if request.args.get("needs_review") in ("1", "true"):
        out["tables"] = [t for t in out["tables"] if t["state"] in ("ambiguous", "unknown", "possible")]
    return jsonify({"ok": True, "index": indexer.get_manager().status(_index_uid(state.connection_key), state.connection_key, state.schema.fingerprint), **out})


def _after_proposal(state, item):
    if item["state"] == "approved":
        status = indexer.get_manager().ensure(_index_uid(state.connection_key), state.connection_key, state.engine, state.schema, label=state.connection_label,
                                              db_type=state.db_type)
        return jsonify({"ok": True, "approval": _approval_json(item), "index": status})
    return jsonify({"ok": True, "awaiting_approval": True, "approval": _approval_json(item),
                    "message": "Submitted for independent approval; it takes effect only after an authorised person approves it."}), 202


@app.route("/api/dictionary/confirm", methods=["POST"])
@requires("feedback:submit", workspace="expert")
def api_dictionary_confirm():
    state, p, error = _dictionary_context()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    obj = str(data.get("object") or "")
    try:
        kind, table, column = data_dictionary.parse_object(obj)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    idx = indexer.get_manager().status(_index_uid(state.connection_key), state.connection_key, state.schema.fingerprint)
    row = indexer.get_manager().store.get_index(_index_uid(state.connection_key), state.connection_key) or {}
    if idx.get("state") != "ready" and not row.get("finished_at"):  # nothing reviewable yet (a re-index of a built index is fine)
        return jsonify({"ok": False, "error": "DataPilot is still learning this database; try again when indexing is complete.", "index": idx}), 409
    listing = _dictionary_payload(state, p)
    entry = next((t for t in listing["tables"] if t["table"] == table), None)
    if entry is not None and column:
        entry = next((c for c in entry["columns"] if c["column"] == column), None)
    if entry is None:
        return jsonify({"ok": False, "error": "That table or column does not exist in the connected database."}), 400
    try:
        item = data_dictionary.propose_meaning(p, obj=obj, meaning=str(data.get("meaning") or ""), auto=entry, scope=str(data.get("scope") or "user"),
                                               connection_key=state.connection_key, connection_id=getattr(state, "connection_id", None),
                                               schema=state.schema)
    except approvals.ApprovalError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    audit.record("dictionary_proposal", user_id=_uid(), tenant_id=p.tenant_id, action="feedback:submit", resource=obj, decision="allow",
                 outcome=item["state"], risk="low")
    return _after_proposal(state, item)


@app.route("/api/dictionary/relationship", methods=["POST"])
@requires("feedback:submit", workspace="expert")
def api_dictionary_relationship():
    state, p, error = _dictionary_context()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    try:
        item = data_dictionary.propose_relationship(p, rel=data, decision=str(data.get("decision") or ""), scope=str(data.get("scope") or "user"),
                                                    connection_key=state.connection_key, connection_id=getattr(state, "connection_id", None),
                                                    schema=state.schema)
    except approvals.ApprovalError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    return _after_proposal(state, item)


# ------------------------------------------------------- feedback / learning ---
def _fb_scope():
    state, error = _require_connection()
    if error:
        return None, error
    return state, None


@app.route("/api/feedback", methods=["GET", "POST"])
@requires("feedback:submit")
def api_feedback():
    state, error = _fb_scope()
    if error:
        return error
    store = feedback.get_store()
    if request.method == "GET":
        return jsonify({"ok": True, "feedback": store.list_feedback(_uid(), state.connection_key, request.args.get("status"))})
    data = request.json or {}
    replaces = data.get("replaces")
    if replaces is not None and not isinstance(replaces, int):
        return jsonify({"ok": False, "error": "replaces must be the id of your earlier rating."}), 400
    try:
        record = store.submit(_uid(), state.connection_key, question=data.get("question") or state.last_question or "",
                              sql=data.get("sql") or state.last_sql or "", rating=data.get("rating", ""),
                              comment=data.get("comment", ""), corrected_sql=data.get("corrected_sql", ""),
                              schema=state.schema, category=data.get("category", ""), replaces=replaces)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    audit.log("feedback", _uid(), rating=record["rating"], feedback_id=record["id"], connection=state.connection_label,
              replaces=replaces)
    interpretation = None
    if record["rating"] != "correct" and str(data.get("comment") or "").strip() and not str(data.get("corrected_sql") or "").strip():
        interpretation = _interpret_correction(state, record, str(data.get("comment")))
    return jsonify({"ok": True, "feedback": record, "interpretation": interpretation})


@app.route("/api/feedback/<int:feedback_id>/withdraw", methods=["POST"])
@requires("feedback:submit")
def api_feedback_withdraw(feedback_id):
    """Undo of the user's own rating, possible while nobody has confirmed or rejected it."""
    if not feedback.get_store().withdraw(_uid(), feedback_id):
        return jsonify({"ok": False, "error": "This rating can no longer be undone (it was already reviewed, or it is not yours)."}), 409
    audit.log("feedback_withdrawn", _uid(), feedback_id=feedback_id)
    return jsonify({"ok": True})


def _interpret_correction(state, record: dict, comment: str) -> dict:
    """A correction written in ordinary language becomes a PROPOSED company rule, grounded in the data the employee may see
    (core/feedback_interpret.py). It is applied as a definition only after an authorised person validates it (business rules)."""
    from core import feedback_interpret
    p = current_principal()
    try:
        visible_schema = _protection(state).visible_schema()
        visible = {f"{t}.{c['name']}".lower() for t, info in visible_schema.tables.items() for c in info.get("columns", [])}
        with db_connector.engine_lease(state.engine):
            interp = feedback_interpret.interpret(comment, record.get("question") or "", record.get("sql_text") or "", visible_schema,
                                                  state.engine, visible_columns=visible)
        tenant = p.tenant_id if p.tenant_id is not None else f"user:{p.user_id}"
        rule = feedback_interpret.propose(business_rules.get_store(), tenant, state.connection_key, interp, p.user_id)
    except Exception as exc:  # noqa: BLE001 - the feedback itself is already stored; interpretation is best effort
        app.logger.warning("Correction interpretation failed: %s", type(exc).__name__)
        return {"kind": "unsupported", "reason": "The correction could not be interpreted automatically; it is kept for review."}
    if rule:
        interp["proposed_rule"] = {"name": rule["name"], "version": rule["version"], "validation": rule["validation"]}
        audit.record("correction_interpreted", user_id=p.user_id, tenant_id=p.tenant_id, action="feedback:submit", decision="allow",
                     outcome="proposed", risk="low", detail={"name": rule["name"], "kind": interp.get("kind")})
    return interp


def _approval_json(item: dict) -> dict:
    return {k: v for k, v in item.items() if k not in ("approver_permissions",)}


@app.route("/api/feedback/<int:feedback_id>/confirm", methods=["POST"])
@requires("feedback:approve", workspace="expert")
def api_feedback_confirm(feedback_id):
    state, error = _fb_scope()
    if error:
        return error
    data = request.json or {}
    store = feedback.get_store()
    p = current_principal()
    fb = store.get_feedback(_uid(), feedback_id)
    if not fb:
        return jsonify({"ok": False, "error": "Feedback not found."}), 404
    if fb["status"] != "open":
        return jsonify({"ok": False, "error": f"feedback is already {fb['status']}"}), 400
    kind = data.get("kind") or "verified_sql"
    try:
        if kind == "verified_sql":
            use_sql = (data.get("sql") or fb["corrected_sql"] or (fb["sql_text"] if fb["rating"] == "correct" else "")).strip()
            if not use_sql:
                return jsonify({"ok": False, "error": "a verified SQL example needs corrected SQL (or a 'correct' rating on generated SQL)"}), 400
            payload, subject = {"question": fb["question"], "sql": use_sql}, fb["question"]
        else:
            subject, definition = data.get("subject", ""), str(data.get("definition", "")).strip()
            if not subject or not definition:
                return jsonify({"ok": False, "error": "subject and definition are required"}), 400
            payload = {"text": definition[:1000], **({"fin_type": str(data["fin_type"])[:60]} if data.get("fin_type") else {})}
        if kind == "verified_sql" and not data.get("replace_conflict"):
            try:
                store.add_memory  # noqa: B018
                existing = [m for m in store.list_memory(_uid(), fb["connection_key"], kind="verified_sql") if m["subject"].strip().lower() == subject.strip().lower()
                            and m["payload"] != payload]
                if existing:
                    return jsonify({"ok": False, "conflict": existing[0], "error": "This conflicts with an existing confirmed correction."}), 409
            except Exception:  # noqa: BLE001
                pass
        item = approvals.get_service().propose(
            p, feedback_record=fb, kind=kind, subject=subject, payload=payload, scope=data.get("scope", "user"),
            connection_key=fb["connection_key"], connection_id=getattr(state, "connection_id", None), team=data.get("team", ""), schema=state.schema)
    except approvals.ApprovalError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    if item["state"] == "approved":
        store.mark_feedback(_uid(), feedback_id, "confirmed", item["memory_id"])
        memory = store.get_memory(item["memory_owner"], item["memory_id"])
        audit.log("learning_confirmed", _uid(), memory_id=memory["id"], kind=memory["kind"], version=memory["version"])
        return jsonify({"ok": True, "memory": memory, "approval": _approval_json(item)})
    store.mark_feedback(_uid(), feedback_id, "submitted")
    return jsonify({"ok": True, "awaiting_approval": True, "approval": _approval_json(item),
                    "message": "Submitted for independent approval; it will be used only after an authorised person approves it."}), 202


@app.route("/api/approvals", methods=["GET"])
@requires("feedback:submit", workspace="advanced")
def api_approvals():
    states = [x for x in request.args.get("state", "").split(",") if x]
    return jsonify({"ok": True, "approvals": [_approval_json(i) for i in approvals.get_service().list(current_principal(), states or None)]})


def _decide(approval_id, approve):
    p = current_principal()
    try:
        item = approvals.get_service().decide(p, approval_id, approve, str((request.get_json(silent=True) or {}).get("comment", "")),
                                              schema=getattr(session_store.get(_sid()), "schema", None),
                                              four_eyes=_tenant_settings(p).get("four_eyes", True) is not False)
    except approvals.ApprovalError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    return jsonify({"ok": True, "approval": _approval_json(item)})


@app.route("/api/approvals/<int:approval_id>/approve", methods=["POST"])
@requires("feedback:submit", workspace="expert")
def api_approval_approve(approval_id):
    return _decide(approval_id, True)


@app.route("/api/approvals/<int:approval_id>/reject", methods=["POST"])
@requires("feedback:submit", workspace="expert")
def api_approval_reject(approval_id):
    return _decide(approval_id, False)


@app.route("/api/approvals/<int:approval_id>/revoke", methods=["POST"])
@requires("feedback:submit", workspace="expert")
def api_approval_revoke(approval_id):
    data = request.json or {}
    try:
        item = approvals.get_service().revoke(current_principal(), approval_id, str(data.get("reason", "")), restore_previous=bool(data.get("restore_previous")))
    except approvals.ApprovalError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    return jsonify({"ok": True, "approval": _approval_json(item)})


@app.route("/api/feedback/<int:feedback_id>/reject", methods=["POST"])
@requires("feedback:submit")
def api_feedback_reject(feedback_id):
    ok = feedback.get_store().reject(_uid(), feedback_id)
    return jsonify({"ok": ok}), (200 if ok else 404)


@app.route("/api/learning", methods=["GET"])
@requires("feedback:submit", workspace="advanced")
def api_learning():
    state, error = _fb_scope()
    if error:
        return error
    store = feedback.get_store()
    return jsonify({"ok": True, "memory": store.list_memory(_uid(), state.connection_key, status=request.args.get("status", "active")),
                    "metrics": store.metrics(_uid(), state.connection_key)})


@app.route("/api/learning/<int:memory_id>", methods=["PUT", "DELETE"])
@requires("feedback:approve", workspace="expert")
def api_learning_item(memory_id):
    state, error = _fb_scope()
    if error:
        return error
    store = feedback.get_store()
    if request.method == "DELETE":
        ok = store.reverse(_uid(), memory_id, (request.json or {}).get("reason", "") if request.is_json else "")
        audit.log("learning_reversed", _uid(), memory_id=memory_id, ok=ok)
        return jsonify({"ok": ok}), (200 if ok else 404)
    try:
        return jsonify({"ok": True, "memory": store.update(_uid(), memory_id, payload=(request.json or {}).get("payload") or {},
                                                          schema=state.schema)})
    except LookupError:
        return jsonify({"ok": False, "error": "Not found."}), 404
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/history-knowledge", methods=["GET"])
@requires("feedback:submit")
def api_history_knowledge():
    """The organisation's recorded questions / SQL / outcomes for the connected database (last HISTORY_LOOKBACK_DAYS days)."""
    state, error = _fb_scope()
    if error:
        return error
    from core.rag import history_knowledge
    store = history_knowledge.get_store()
    if store is None:
        return jsonify({"ok": True, "enabled": False, "entries": []})
    try:
        limit = max(1, min(int(request.args.get("limit", 100) or 100), 1000))
    except ValueError:
        return jsonify({"ok": False, "error": "limit must be an integer"}), 400
    return jsonify({"ok": True, "enabled": True, "lookback_days": Config.HISTORY_LOOKBACK_DAYS,
                    "entries": store.list(current_principal().tenant_id, state.connection_key, limit=limit)})


@app.route("/api/history-knowledge/<int:entry_id>", methods=["DELETE", "POST"])
@requires("feedback:approve")
def api_history_knowledge_item(entry_id):
    """DELETE removes a recorded answer; POST {"action": "invalidate", "reason"} keeps it for the record but never retrieves it again."""
    state, error = _fb_scope()
    if error:
        return error
    from core.rag import history_knowledge
    store = history_knowledge.get_store()
    if store is None:
        return jsonify({"ok": False, "error": "History knowledge is disabled."}), 400
    p = current_principal()
    if request.method == "DELETE":
        ok = store.delete(p.tenant_id, state.connection_key, entry_id)
    else:
        body = request.json if request.is_json else {}
        if (body or {}).get("action", "invalidate") != "invalidate":
            return jsonify({"ok": False, "error": "action must be 'invalidate'"}), 400
        ok = store.invalidate(p.tenant_id, state.connection_key, entry_id, str((body or {}).get("reason", ""))[:200])
    audit.record("history_knowledge_" + ("deleted" if request.method == "DELETE" else "invalidated"), user_id=p.user_id, tenant_id=p.tenant_id,
                 action="feedback:approve", resource=f"history:{entry_id}", decision="allow", outcome="success" if ok else "not_found", risk="low")
    return jsonify({"ok": ok}), (200 if ok else 404)


@app.route("/api/company-documents", methods=["GET", "POST"])
@requires("query:run")
def api_company_documents():
    """GET lists the organisation's documents visible for the connected database; POST (multipart `file`, optional
    `scope=connection|tenant`) uploads or replaces one - requires index:manage."""
    state, error = _fb_scope()
    if error:
        return error
    from core.rag import company_docs
    store = company_docs.get_store()
    if store is None:
        return jsonify({"ok": True, "enabled": False, "documents": []})
    p = current_principal()
    if request.method == "GET":
        return jsonify({"ok": True, "enabled": True, "documents": store.list(p.tenant_id, state.connection_key)})
    if not p.has("index:manage"):
        audit.record("authz_denied", user_id=p.user_id, tenant_id=p.tenant_id, action="index:manage", resource="company-documents",
                     decision="deny", outcome="denied", risk="medium")
        return jsonify({"ok": False, "error": "Uploading documents requires the index:manage permission."}), 403
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"ok": False, "error": "Attach a file in the 'file' field."}), 400
    scope_key = None if request.form.get("scope") == "tenant" else state.connection_key
    try:
        res = store.ingest(p.tenant_id, secure_filename(f.filename) or "document.txt", f.read(), connection_key=scope_key, user_id=p.user_id)
    except company_docs.UnsupportedDocument as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    audit.record("company_document_ingested", user_id=p.user_id, tenant_id=p.tenant_id, action="index:manage",
                 resource=f"document:{res['id']}", decision="allow", outcome="success", risk="low")
    return jsonify({"ok": True, "document": res})


@app.route("/api/company-documents/<int:doc_id>", methods=["DELETE"])
@requires("index:manage")
def api_company_document_delete(doc_id):
    from core.rag import company_docs
    store = company_docs.get_store()
    if store is None:
        return jsonify({"ok": False, "error": "Company documents are disabled."}), 400
    p = current_principal()
    ok = store.delete(p.tenant_id, doc_id)
    audit.record("company_document_deleted", user_id=p.user_id, tenant_id=p.tenant_id, action="index:manage", resource=f"document:{doc_id}",
                 decision="allow", outcome="success" if ok else "not_found", risk="low")
    return jsonify({"ok": ok}), (200 if ok else 404)


@app.route("/api/audit", methods=["GET"])
@requires("audit:read")
def api_audit():
    p = current_principal()
    try:
        limit = max(1, min(int(request.args.get("limit", 100) or 100), 1000))
        before = int(request.args["before"]) if request.args.get("before") else None
    except ValueError:
        return jsonify({"ok": False, "error": "limit and before must be integers"}), 400
    audit.record("audit_read", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="audit:read", decision="allow", outcome="success")
    events = audit.read_for_tenant(p.tenant_id, limit, before)
    return jsonify({"ok": True, "events": events, "next_before": events[0]["seq"] if len(events) == limit else None})


@app.route("/api/audit/me", methods=["GET"])
@login_required
def api_audit_me():
    return jsonify({"ok": True, "events": audit.read_for_user(_uid(), min(int(request.args.get("limit", 100) or 100), 500))})


@app.route("/api/audit/verify", methods=["GET"])
@requires("audit:verify")
def api_audit_verify():
    p = current_principal()
    result = audit.verify(p.tenant_id)
    audit.record("audit_verified", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="audit:verify", decision="allow",
                 outcome="intact" if result["ok"] else "TAMPERING DETECTED", risk="low" if result["ok"] else "critical")
    return jsonify({"ok": True, "verification": result, "head": audit.head(p.tenant_id)})


@app.route("/api/audit/export", methods=["GET"])
@requires("audit:verify")
def api_audit_export():
    p = current_principal()
    audit.record("audit_exported", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="audit:verify", decision="allow",
                 outcome="success", risk="medium")
    return jsonify({"ok": True, **audit.export_for_tenant(p.tenant_id)})


@app.route("/api/learning/<int:memory_id>/history", methods=["GET"])
@requires("feedback:submit", workspace="advanced")
def api_learning_history(memory_id):
    return jsonify({"ok": True, "history": feedback.get_store().history(_uid(), memory_id)})


# ------------------------------------------------------------ dashboard ---
@app.route("/api/dashboard", methods=["GET"])
@requires("query:run")
def api_dashboard():
    state = session_store.get(_sid())
    if not state.last_result:
        return jsonify({"ok": False, "error": "Run a query first."}), 400
    columns, rows = state.last_result["columns"], state.last_result["rows"]
    return jsonify({"ok": True, "charts": dashboard.suggest_charts(columns, rows),
                     "kpis": dashboard.kpi_cards(columns, rows)})


@app.route("/api/insights", methods=["GET"])
@requires("query:run")
def api_insights():
    state = session_store.get(_sid())
    if not state.last_result:
        return jsonify({"ok": False, "error": "Run a query first."}), 400
    columns, rows = state.last_result["columns"], state.last_result["rows"]
    stats = dashboard.compute_stats(columns, rows)
    protection = _protection(state)
    if protection.ai_may_see_result(set(state.last_result.get("classifications", []))):
        commentary = llm_engine.generate_insights_commentary(stats)
    else:
        commentary = "Written commentary is disabled for this result under your bank's AI data policy."
    return jsonify({"ok": True, "stats": stats, "commentary": commentary})


@app.route("/api/export/<fmt>", methods=["GET"])
@requires("query:export")
def api_export(fmt):
    state = session_store.get(_sid())
    if not state.last_result:
        return jsonify({"ok": False, "error": "Run a query first."}), 400
    columns, rows = state.last_result["columns"], state.last_result["rows"]
    p = current_principal()
    cap = _tenant_settings(p).get("export_max_classification", "confidential")
    classes = state.last_result.get("classifications", [])
    if any(rbac.CLEARANCE.index(c) > rbac.CLEARANCE.index(cap) for c in classes if c in rbac.CLEARANCE):
        audit.record("export_denied", user_id=p.user_id, tenant_id=p.tenant_id, action="query:export", decision="deny", outcome="denied",
                     reason=f"classification above {cap}", risk="high", format=fmt)
        return jsonify({"ok": False, "error": f"This result contains data above '{cap}' and cannot be exported."}), 403
    audit.record("export", user_id=p.user_id, tenant_id=p.tenant_id, action="query:export", decision="allow", outcome="success", risk="medium",
                 format=fmt, rows=len(rows), classifications=classes)
    if fmt == "csv":
        return send_file(io.BytesIO(export_utils.to_csv_bytes(columns, rows)), mimetype="text/csv",
                          as_attachment=True, download_name="query_results.csv")
    if fmt == "xlsx":
        return send_file(io.BytesIO(export_utils.to_excel_bytes(columns, rows)),
                          mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          as_attachment=True, download_name="query_results.xlsx")
    if fmt == "pdf":
        return send_file(io.BytesIO(export_utils.to_pdf_bytes(columns, rows)), mimetype="application/pdf",
                          as_attachment=True, download_name="query_results.pdf")
    return jsonify({"ok": False, "error": "Unknown export format."}), 400


# -------------------------------------------------------- conversations ---
def _readable_conversation_filter(db, p):
    """A conversation on a saved connection stays readable only while the person may still use that connection: after a revoked
    grant it is hidden from the history (it can still be deleted). Conversations without a saved connection, or whose connection was
    deleted, are the person's own history and stay readable."""
    from sqlalchemy import or_
    usable = [c.id for c, _lvl in db_access.visible_connections(p) if rbac.can_use_connection(p, c).allowed]
    conds = [Conversation.connection_id.is_(None), ~Conversation.connection_id.in_(db.query(SavedConnection.id))]
    if usable:
        conds.append(Conversation.connection_id.in_(usable))
    return or_(*conds)


@app.route("/api/conversations", methods=["GET"])
@requires("query:run")
def list_conversations():
    try:
        limit = max(1, min(int(request.args.get("limit", 50) or 50), 200))
        offset = max(0, int(request.args.get("offset", 0) or 0))
    except ValueError:
        return jsonify({"ok": False, "error": "limit and offset must be integers"}), 400
    db = get_session()
    try:
        convos = (
            db.query(Conversation)
            .filter_by(user_id=_uid())
            .filter(_readable_conversation_filter(db, current_principal()))
            .order_by(Conversation.id.desc())
            .offset(offset)
            .limit(limit + 1)
            .all()
        )
        more = len(convos) > limit
        page = convos[:limit]
        generic = [c.id for c in page if (c.title or "").startswith("Chat about ")]
        titles = {}
        if generic:
            from sqlalchemy import func
            first_questions = (db.query(func.min(Message.id))
                               .filter(Message.conversation_id.in_(generic), Message.role == "user")
                               .group_by(Message.conversation_id))
            titles = {conversation_id: " ".join((content or "").split())[:120]
                      for conversation_id, content in db.query(Message.conversation_id, Message.content)
                      .filter(Message.id.in_(first_questions.statement))}
        return jsonify({"ok": True, "conversations": [
            {"id": c.id, "title": titles.get(c.id) or c.title, "created_at": c.created_at.isoformat()} for c in page
        ], "next_offset": offset + limit if more else None})
    finally:
        db.close()


@app.route("/api/conversations/<int:convo_id>", methods=["GET"])
@requires("query:run")
def get_conversation(convo_id):
    db = get_session()
    try:
        convo = db.query(Conversation).filter_by(id=convo_id, user_id=_uid()).filter(_readable_conversation_filter(db, current_principal())).first()
        if not convo:
            return jsonify({"ok": False, "error": "Conversation not found."}), 404
        messages = [{"role": m.role, "content": m.content, "sql": m.sql_text} for m in convo.messages]
        return jsonify({"ok": True, "conversation_id": convo.id, "title": convo.title,
                         "messages": messages, "connection_id": convo.connection_id})
    finally:
        db.close()


@app.route("/api/conversations/<int:convo_id>", methods=["PATCH"])
@requires("query:run")
def rename_conversation(convo_id):
    title = " ".join(str((request.json or {}).get("title", "")).split())[:120]
    if not title:
        return jsonify({"ok": False, "error": "Enter a name for the conversation."}), 400
    db = get_session()
    try:
        convo = db.query(Conversation).filter_by(id=convo_id, user_id=_uid()).first()
        if not convo:
            return jsonify({"ok": False, "error": "Conversation not found."}), 404
        convo.title = title
        db.commit()
        return jsonify({"ok": True, "id": convo.id, "title": convo.title})
    finally:
        db.close()


def _forget_active_conversation(deleted_ids) -> None:
    state = session_store.get(_sid())
    if getattr(state, "conversation_id", None) in set(deleted_ids):
        state.conversation_id = None


@app.route("/api/conversations/<int:convo_id>", methods=["DELETE"])
@requires("query:run")
def delete_conversation(convo_id):
    db = get_session()
    try:
        convo = db.query(Conversation).filter_by(id=convo_id, user_id=_uid()).first()
        if not convo:
            return jsonify({"ok": False, "error": "Conversation not found."}), 404
        db.delete(convo)            # its messages go with it (cascade)
        db.commit()
    finally:
        db.close()
    _forget_active_conversation([convo_id])
    audit.log("conversation_deleted", _uid(), conversation_id=convo_id)
    return jsonify({"ok": True})


@app.route("/api/conversations", methods=["DELETE"])
@requires("query:run")
def clear_conversations():
    """Deletes all of the signed-in user's own conversations (never anyone else's)."""
    db = get_session()
    try:
        convos = db.query(Conversation).filter_by(user_id=_uid()).all()
        ids = [c.id for c in convos]
        for c in convos:
            db.delete(c)
        db.commit()
    finally:
        db.close()
    _forget_active_conversation(ids)
    audit.log("conversations_cleared", _uid(), conversations=len(ids))
    return jsonify({"ok": True, "deleted": len(ids)})


@app.route("/api/conversations/<int:convo_id>/resume", methods=["POST"])
@requires("query:run")
def resume_conversation(convo_id):
    """Re-establishes a live DB connection for an existing conversation
    (a raw DB connection can't be persisted across requests/restarts) and
    restores it as the active session."""
    state = session_store.get(_sid())
    engine = None
    db = get_session()
    try:
        convo = db.query(Conversation).filter_by(id=convo_id, user_id=_uid()).filter(_readable_conversation_filter(db, current_principal())).first()
        if not convo:
            return jsonify({"ok": False, "error": "Conversation not found."}), 404
        p = current_principal()
        if (not convo.connection_id and state.engine is not None and state.schema is not None
                and state.conversation_id == convo.id):
            # the conversation whose database is still connected in this session (e.g. an uploaded file): reading another
            # conversation and coming back must not lose the connection, so nothing is reconnected
            can_explore = p.can_access_workspace("advanced")
            visible_tables = _protection(state).visible_schema().tables if can_explore else {}
            index_status = (indexer.get_manager().status(_index_uid(state.connection_key), state.connection_key, state.schema.fingerprint)
                            if can_explore and getattr(state, "connection_key", None) else None)
            return jsonify({"ok": True, "dbms": state.schema.dbms,
                            "tables": [{"table": t, "columns": [c["name"] for c in info["columns"]]} for t, info in visible_tables.items()],
                            "table_count": len(visible_tables), "index": index_status,
                            "messages": [{"role": m.role, "content": m.content, "sql": m.sql_text} for m in convo.messages]})
        if not convo.connection_id:
            return jsonify({"ok": False, "error": "This conversation has no saved connection to reconnect to."}), 400
        saved = db.query(SavedConnection).filter_by(id=convo.connection_id, tenant_id=p.tenant_id).first()
        if not saved or not rbac.can_use_connection(p, saved).allowed:
            return jsonify({"ok": False, "error": "The saved connection for this conversation is unavailable."}), 400

        engine = _connect_engine_from_saved(saved)
        schema = db_connector.introspect_schema(engine)
        conn_key, conn_label = _saved_key_and_label(saved)
        last_assistant = next((m for m in reversed(convo.messages) if m.role == "assistant"), None)

        session_store.replace_engine(state, engine)
        state.user_id = _uid()
        state.schema = schema
        state.connection_id = saved.id
        state.conversation_id = convo.id
        state.last_sql = last_assistant.sql_text if last_assistant else ""
        state.last_result = None
        index_status = _start_indexing(state, engine, schema, conn_key, conn_label, saved.db_type)

        can_explore = p.can_access_workspace("advanced")
        visible_tables = _protection(state).visible_schema().tables if can_explore else {}
        table_summary = [{"table": t, "columns": [c["name"] for c in info["columns"]]}
                         for t, info in visible_tables.items()]
        messages = [{"role": m.role, "content": m.content, "sql": m.sql_text} for m in convo.messages]
        return jsonify({"ok": True, "dbms": schema.dbms, "tables": table_summary,
                         "table_count": len(table_summary), "messages": messages,
                         "index": index_status if can_explore else None})
    except DBConnectionError as exc:
        _discard_unused_engine(engine, state)
        return jsonify({"ok": False, "error": redact_secrets(exc)}), 400
    except Exception:
        _discard_unused_engine(engine, state)
        raise
    finally:
        db.close()


# ------------------------------------------------------------------- administration
def _admin_error(exc: AuthorizationError):
    return jsonify({"ok": False, "error": str(exc)}), exc.status


@app.route("/api/admin/tenants", methods=["GET", "POST"])
@requires("platform:manage", workspace="admin")
def api_admin_tenants():
    p = current_principal()
    db = get_session()
    try:
        if request.method == "GET":
            return jsonify({"ok": True, "tenants": [{"id": t.id, "slug": t.slug, "name": t.name, "status": t.status} for t in db.query(Tenant).all()]})
    finally:
        db.close()
    data = request.json or {}
    try:
        tid = rbac.create_tenant(str(data.get("slug", "")).strip().lower()[:60], str(data.get("name", ""))[:200], actor=p)
        user = register_user(data.get("admin_username", ""), data.get("admin_email", ""), data.get("admin_password", ""))
        rbac.add_user_to_tenant(user.id, tid, ["bank_admin"])
    except (AuthorizationError, AuthError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), getattr(exc, "status", 400)
    return jsonify({"ok": True, "tenant_id": tid, "admin_user_id": user.id}), 201


@app.route("/api/admin/tenants/<int:tenant_id>/users", methods=["POST"])
@requires("platform:manage", workspace="admin")
def api_admin_tenant_provision_user(tenant_id):
    """Onboarding path: a platform administrator seeds a bank's first staff with any built-in role. Bank administrators stay unable to grant
    permissions they do not hold; this endpoint exists so a new bank can be staffed at all. Every call is audited as high risk."""
    p = current_principal()
    data = request.json or {}
    roles = [str(r) for r in data.get("roles", [])]
    db = get_session()
    try:
        if not db.get(Tenant, tenant_id):
            return jsonify({"ok": False, "error": "Not found."}), 404
        unknown = [r for r in roles if not db.query(Role).filter_by(tenant_id=tenant_id, name=r).first()]
    finally:
        db.close()
    if not roles or unknown:
        return jsonify({"ok": False, "error": "Choose existing roles of this bank." + (f" Unknown: {', '.join(unknown)}" if unknown else "")}), 400
    try:
        user = register_user(data.get("username", ""), data.get("email", ""), data.get("password", ""))
        rbac.add_user_to_tenant(user.id, tenant_id, roles)
    except (AuthorizationError, AuthError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), getattr(exc, "status", 400)
    audit.record("tenant_user_provisioned", user_id=p.user_id, tenant_id=tenant_id, action="platform:manage", resource=f"user:{user.id}",
                 decision="allow", outcome="success", risk="high", roles=roles)
    return jsonify({"ok": True, "user_id": user.id}), 201


@app.route("/api/health", methods=["GET"])
def api_health():
    checks = {}
    db = get_session()
    try:
        db.execute(__import__("sqlalchemy").text("SELECT 1"))
        checks["app_db"] = "ok"
    except Exception:  # noqa: BLE001
        checks["app_db"] = "error"
    finally:
        db.close()
    try:
        audit.head(None)
        checks["audit_chain"] = "ok"
    except Exception:  # noqa: BLE001
        checks["audit_chain"] = "error"
    try:
        indexer.get_manager().store.get_index(0, "__health__")
        checks["vector_store"] = "ok"
    except Exception:  # noqa: BLE001
        checks["vector_store"] = "error"
    ok = all(v == "ok" for v in checks.values())
    try:
        chain = [p.label for p in llm_engine.provider_chain()]
    except llm_engine.LLMError:
        chain = []
    llm = {"provider": chain[0].split(":", 1)[0] if chain else Config.LLM_PROVIDER, "chain": chain, "configured": llm_engine.llm_configured()}
    return jsonify({"ok": ok, "checks": checks, "llm": llm}), (200 if ok else 503)


@app.before_request
def _bind_inference_tenant():
    # Model calls made while serving this request take this organisation's fair inference slot (core/local_models.py).
    try:
        p = current_principal()
    except Exception:  # noqa: BLE001 - no principal (login page, static files): calls use the shared slot
        p = None
    local_models._tenant.id = p.tenant_id if p is not None else None  # noqa: SLF001 - per-thread binding


@app.teardown_request
def _unbind_inference_tenant(_exc=None):
    local_models._tenant.id = None  # noqa: SLF001


@app.route("/api/admin/metrics", methods=["GET"])
@requires("security:manage", workspace="admin")
def api_admin_metrics():
    return jsonify({"ok": True, "http": security.metrics.snapshot(), "llm": llm_engine.process_totals(),
                    "inference": local_models.concurrency_stats(), "rate_limited": security.metrics.rate_limited})


@app.route("/api/admin/jobs", methods=["GET"])
@requires("security:manage", workspace="admin")
def api_admin_jobs():
    """Background jobs (indexing): scheduler state and recent job records. An organisation's administrator sees only its own
    organisation's jobs; the platform administrator sees all."""
    p = current_principal()
    mgr = indexer.get_manager()
    store = getattr(mgr.scheduler, "store", None)
    tenant = None if p.has("platform:manage") else p.tenant_id
    rows = store.recent(200, tenant=tenant) if store is not None else []
    out = {"ok": True, "jobs": rows}
    if tenant is None:
        out["scheduler"] = mgr.scheduler.snapshot()
    return jsonify(out)


@app.route("/api/admin/jobs/<job_id>/cancel", methods=["POST"])
@requires("platform:manage", workspace="admin")
def api_admin_job_cancel(job_id):
    mgr = indexer.get_manager()
    ok = mgr.scheduler.cancel(job_id)
    if not ok and mgr.job_store is not None:  # a durable job run by the worker process (Phase 5.3)
        ok = mgr.job_store.request_cancel(job_id)
    audit.record("job_cancel", user_id=current_principal().user_id, action="platform:manage", decision="allow",
                 outcome="success" if ok else "not_found", risk="low", detail={"job": job_id})
    return (jsonify({"ok": True, "cancelled": job_id}), 200) if ok else (jsonify({"ok": False, "error": "No running or queued job with that id."}), 404)


@app.route("/api/admin/models", methods=["GET"])
@requires("platform:manage", workspace="admin")
def api_admin_models():
    """Local model management view: installed and loaded models (versions = digests), runtime health and host hardware."""
    out = {"ok": True, "configured": {"runtime": Config.LLM_PROVIDER, "model": Config.LLM_MODEL, "num_ctx": Config.LLM_NUM_CTX},
           "hardware": local_models.hardware()}
    try:
        out.update(installed=local_models.installed_models(), loaded=local_models.loaded_models(), health=local_models.health())
    except llm_engine.LLMError as exc:
        out.update(ok=False, error=str(exc))
    return jsonify(out)


@app.route("/api/admin/models/<action>", methods=["POST"])
@requires("platform:manage", workspace="admin")
def api_admin_models_action(action):
    """load / unload an INSTALLED model. Installing new weights is deliberately not exposed over HTTP (an operator runs
    `ollama pull` on the host), so the application itself never downloads anything."""
    name = (request.get_json(silent=True) or {}).get("model") or Config.LLM_MODEL
    if action not in ("load", "unload"):
        return jsonify({"ok": False, "error": "Unknown action."}), 404
    try:
        if name not in [m["name"] for m in local_models.installed_models()]:
            return jsonify({"ok": False, "error": f"Model {name} is not installed on the local runtime."}), 400
        res = local_models.load(name) if action == "load" else local_models.unload(name)
    except llm_engine.LLMError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503
    audit.record(f"model_{action}", user_id=current_principal().user_id, action="platform:manage", decision="allow", outcome="success",
                 risk="low", detail={"model": name})
    return jsonify({"ok": True, **res})


@app.route("/api/admin/tenants/<int:tenant_id>", methods=["DELETE"])
@requires("platform:manage", workspace="admin")
def api_admin_tenant_delete(tenant_id):
    p = current_principal()
    try:
        out = data_lifecycle.delete_tenant(tenant_id, actor_id=p.user_id)
    except LookupError:
        return jsonify({"ok": False, "error": "Not found."}), 404
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    return jsonify({"ok": True, "removed": out})


@app.route("/api/admin/maintenance/sweep", methods=["POST"])
@requires("platform:manage", workspace="admin")
def api_admin_maintenance_sweep():
    hours = (request.json or {}).get("upload_max_age_hours", 24)
    if not isinstance(hours, (int, float)) or hours < 1:
        return jsonify({"ok": False, "error": "upload_max_age_hours must be >= 1"}), 400
    out = {"temp_uploads_removed": data_lifecycle.purge_temp_uploads(hours), "orphan_indexes_removed": data_lifecycle.sweep_orphan_indexes()}
    audit.record("maintenance_sweep", user_id=current_principal().user_id, action="platform:manage", decision="allow", outcome="success", risk="medium", **out)
    return jsonify({"ok": True, **out})


@app.route("/api/admin/tenants/<int:tenant_id>/status", methods=["POST"])
@requires("platform:manage", workspace="admin")
def api_admin_tenant_status(tenant_id):
    status = (request.json or {}).get("status")
    if status not in ("active", "suspended"):
        return jsonify({"ok": False, "error": "status must be active or suspended"}), 400
    db = get_session()
    try:
        t = db.get(Tenant, tenant_id)
        if not t:
            return jsonify({"ok": False, "error": "Not found."}), 404
        t.status = status
        db.commit()
    finally:
        db.close()
    p = current_principal()
    audit.record("tenant_status_changed", user_id=p.user_id, tenant_id=None, action="platform:manage", resource=f"tenant:{tenant_id}",
                 decision="allow", outcome=status, risk="high")
    return jsonify({"ok": True})


@app.route("/api/admin/users", methods=["GET", "POST"])
@requires("user:manage", workspace="admin")
def api_admin_users():
    p = current_principal()
    db = get_session()
    try:
        if request.method == "GET":
            out = []
            for u in db.query(AppUser).filter_by(tenant_id=p.tenant_id).all():
                names = [r.name for r in db.query(Role).join(UserRole, UserRole.role_id == Role.id).filter(UserRole.user_id == u.id).all()]
                from core import avatars
                out.append({"id": u.id, "username": u.username, "email": u.email, "active": u.is_active is not False, "roles": names,
                            "avatar_version": avatars.version(u.id)})
            return jsonify({"ok": True, "users": out})
    finally:
        db.close()
    data = request.json or {}
    roles = [str(r) for r in data.get("roles", [])]
    try:
        db = get_session()
        try:
            rbac._check_assignment(db, p, AppUser(id=-1, tenant_id=None), p.tenant_id, roles)
        finally:
            db.close()
        user = register_user(data.get("username", ""), data.get("email", ""), data.get("password", ""))
        rbac.add_user_to_tenant(user.id, p.tenant_id, roles, actor=p)
    except AuthorizationError as exc:
        return _admin_error(exc)
    except AuthError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    audit.record("user_created", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="user:manage", resource=f"user:{user.id}",
                 decision="allow", outcome="success", risk="high", assigned=roles)
    return jsonify({"ok": True, "user_id": user.id}), 201


@app.route("/api/admin/users/<int:user_id>/active", methods=["POST"])
@requires("user:manage", workspace="admin")
def api_admin_user_active(user_id):
    p = current_principal()
    active = bool((request.json or {}).get("active"))
    if user_id == p.user_id:
        return jsonify({"ok": False, "error": "You cannot change your own status."}), 403
    db = get_session()
    try:
        u = db.query(AppUser).filter_by(id=user_id, tenant_id=p.tenant_id).first()
        if not u:
            return jsonify({"ok": False, "error": "Not found."}), 404
        u.is_active = active
        u.session_epoch = (u.session_epoch or 0) + 1
        db.commit()
    finally:
        db.close()
    audit.record("user_status_changed", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="user:manage", resource=f"user:{user_id}",
                 decision="allow", outcome="active" if active else "deactivated", risk="high")
    return jsonify({"ok": True})


# Access level (what the Admin page offers) -> the standard roles behind it. A change swaps only these roles; others stay.
ACCESS_LEVEL_ROLES = {"user": ["business_user"], "expert": ["data_engineer", "data_analyst"], "admin": ["bank_admin"]}
ACCESS_LEVEL_MANAGED = {"business_user", "data_engineer", "data_analyst", "data_steward", "bank_admin"}


@app.route("/api/admin/users/<int:user_id>/level", methods=["POST"])
@requires("role:assign", workspace="admin")
def api_admin_user_level(user_id):
    """Changes a person's access level. Only while the account is deactivated: the administrator deactivates it first (which
    also ends its sessions), changes the level, then activates it again, so nobody keeps working with half-changed access."""
    p = current_principal()
    level = str((request.json or {}).get("level", ""))
    if level not in ACCESS_LEVEL_ROLES:
        return jsonify({"ok": False, "error": "Choose Normal User, SQL Expert or Admin."}), 400
    if user_id == p.user_id:
        return jsonify({"ok": False, "error": "You cannot change your own access level."}), 403
    db = get_session()
    try:
        target = db.query(AppUser).filter_by(id=user_id, tenant_id=p.tenant_id).first()
        if target is None:
            return jsonify({"ok": False, "error": "User not found."}), 404
        if target.is_active is not False:
            return jsonify({"ok": False, "error": "Deactivate the account first, then change its access level and activate it again."}), 409
        have = {r.name for r in db.query(Role).join(UserRole, UserRole.role_id == Role.id).filter(UserRole.user_id == user_id).all()}
    finally:
        db.close()
    want = ACCESS_LEVEL_ROLES[level]
    try:
        add = [n for n in want if n not in have]
        if add:
            rbac.add_user_to_tenant(user_id, p.tenant_id, add, actor=p)
        for name in sorted(have & ACCESS_LEVEL_MANAGED - set(want)):
            rbac.revoke_role(user_id, name, actor=p)
    except AuthorizationError as exc:
        return _admin_error(exc)
    audit.record("access_level_changed", user_id=p.user_id, tenant_id=p.tenant_id, action="role:assign", resource=f"user:{user_id}",
                 decision="allow", outcome="success", risk="high", level=level)
    return jsonify({"ok": True, "level": level})


@app.route("/api/admin/users/<int:user_id>/avatar", methods=["GET"])
@requires("user:manage", workspace="admin")
def api_admin_user_avatar(user_id):
    """The profile picture of a member of the administrator's own organisation (404 for anyone else)."""
    from core import avatars
    p = current_principal()
    db = get_session()
    try:
        member = db.query(AppUser.id).filter_by(id=user_id, tenant_id=p.tenant_id).first()
    finally:
        db.close()
    try:
        if member is None:
            raise FileNotFoundError
        with open(avatars.path_for(user_id), "rb") as fh:
            resp = app.response_class(fh.read(), mimetype="image/png")
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "No profile picture."}), 404
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/api/admin/users/<int:user_id>/password-reset", methods=["POST"])
@requires("user:manage", workspace="admin")
def api_admin_user_password_reset(user_id):
    """Sends the member a password reset email at the address registered on their account (the administrator sees no link)."""
    from core import password_reset
    p = current_principal()
    try:
        outcome = password_reset.admin_send_reset(user_id, p.tenant_id, p.user_id, password_reset.base_url_for(request.host_url))
    except LookupError:
        return jsonify({"ok": False, "error": "User not found."}), 404
    except password_reset.ResetError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    messages = {
        "sent": "A password reset email was sent to the address registered on this account.",
        "cooldown": "A reset email was sent to this account less than a minute ago. Wait a moment before sending another.",
        "not_configured": "No email was sent: PUBLIC_BASE_URL is not configured on the server.",
        "delivery_failed": "The email could not be sent. Check the mail server settings (SMTP_* in .env).",
    }
    return jsonify({"ok": outcome == "sent", "outcome": outcome, "message": messages[outcome], "error": None if outcome == "sent" else messages[outcome]}), \
        200 if outcome == "sent" else (429 if outcome == "cooldown" else 502)


@app.route("/api/admin/users/<int:user_id>/roles", methods=["POST"])
@requires("role:assign", workspace="admin")
def api_admin_user_roles(user_id):
    p = current_principal()
    data = request.json or {}
    try:
        if data.get("add"):
            rbac.add_user_to_tenant(user_id, p.tenant_id, [str(r) for r in data["add"]], actor=p)
        for name in data.get("remove", []):
            rbac.revoke_role(user_id, str(name), actor=p)
    except AuthorizationError as exc:
        return _admin_error(exc)
    return jsonify({"ok": True})


@app.route("/api/admin/roles", methods=["GET", "POST"])
@requires("role:manage", workspace="admin")
def api_admin_roles():
    import json as _json
    p = current_principal()
    if request.method == "POST":
        d = request.json or {}
        try:
            rid = rbac.create_custom_role(str(d.get("name", ""))[:80], [str(x) for x in d.get("permissions", [])], str(d.get("clearance", "internal")), actor=p)
        except AuthorizationError as exc:
            return _admin_error(exc)
        return jsonify({"ok": True, "role_id": rid}), 201
    db = get_session()
    try:
        return jsonify({"ok": True, "permissions": rbac.PERMISSIONS, "roles": [
            {"id": r.id, "name": r.name, "clearance": r.clearance, "builtin": bool(r.builtin), "permissions": _json.loads(r.permissions_json or "[]")}
            for r in db.query(Role).filter_by(tenant_id=p.tenant_id).all()]})
    finally:
        db.close()


@app.route("/api/admin/policies", methods=["GET", "POST"])
@requires("policy:manage", workspace="admin")
def api_admin_policies():
    import sqlglot
    p = current_principal()
    db = get_session()
    try:
        if request.method == "GET":
            return jsonify({"ok": True, "policies": [
                {"id": x.id, "connection_id": x.connection_id, "table": x.table_name, "column": x.column_name, "role_id": x.role_id,
                 "classification": x.classification, "action": x.action, "row_filter": x.row_filter}
                for x in db.query(DataPolicy).filter_by(tenant_id=p.tenant_id).all()]})
        d = request.json or {}
        if d.get("classification") and d["classification"] not in rbac.CLEARANCE or d.get("action") not in (None, "allow", "mask", "aggregate_only", "deny"):
            return jsonify({"ok": False, "error": "invalid classification or action"}), 400
        if d.get("row_filter"):
            try:
                sqlglot.parse_one(str(d["row_filter"]), into=sqlglot.exp.Condition)
            except Exception:  # noqa: BLE001
                return jsonify({"ok": False, "error": "row_filter is not a valid condition"}), 400
        if d.get("role_id") and not db.query(Role).filter_by(id=d["role_id"], tenant_id=p.tenant_id).first():
            return jsonify({"ok": False, "error": "unknown role"}), 400
        if d.get("connection_id") and not db.query(SavedConnection).filter_by(id=d["connection_id"], tenant_id=p.tenant_id).first():
            return jsonify({"ok": False, "error": "unknown connection"}), 400
        pol = DataPolicy(tenant_id=p.tenant_id, connection_id=d.get("connection_id"), table_name=str(d.get("table", ""))[:200],
                         column_name=(str(d["column"])[:200] if d.get("column") else None), role_id=d.get("role_id"),
                         classification=d.get("classification"), action=d.get("action"), row_filter=d.get("row_filter"), created_by=p.user_id)
        db.add(pol)
        db.commit()
        audit.record("policy_changed", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="policy:manage", resource=f"policy:{pol.id}",
                     decision="allow", outcome="created", risk="high", table=pol.table_name, column=pol.column_name, policy_action=pol.action)
        return jsonify({"ok": True, "policy_id": pol.id}), 201
    finally:
        db.close()


@app.route("/api/admin/policies/<int:policy_id>", methods=["DELETE"])
@requires("policy:manage", workspace="admin")
def api_admin_policy_delete(policy_id):
    p = current_principal()
    db = get_session()
    try:
        n = db.query(DataPolicy).filter_by(id=policy_id, tenant_id=p.tenant_id).delete()
        db.commit()
    finally:
        db.close()
    audit.record("policy_changed", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="policy:manage", resource=f"policy:{policy_id}",
                 decision="allow" if n else "deny", outcome="deleted" if n else "not found", risk="high")
    return jsonify({"ok": bool(n)}), (200 if n else 404)


@app.route("/api/admin/connections/<int:conn_id>/grants", methods=["POST"])
@requires("connection:manage", workspace="advanced")
def api_admin_connection_grant(conn_id):
    """Gives a person or a role access to a connection: {user_id | role_id, access: view | query} (core/db_access.py). Granting again
    to the same person or role changes the level."""
    d = request.json or {}
    try:
        out = db_access.grant(current_principal(), conn_id, user_id=d.get("user_id"), role_id=d.get("role_id"), access=d.get("access") or "view")
    except AuthorizationError as exc:
        return _admin_error(exc)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Specify a role or user of your bank."}), 400
    return jsonify({"ok": True, "grant": out})


@app.route("/api/admin/connections", methods=["GET"])
@requires("connection:manage", workspace="advanced")
def api_admin_connections():
    """Saved connections the caller manages, with their grants. Never returns hosts' credentials."""
    p = current_principal()
    out = []
    for c, level in db_access.visible_connections(p):
        if level != "query":           # only connections the caller manages
            continue
        info = db_access.describe(p, c)
        out.append({"id": c.id, "name": c.name, "db_type": c.db_type, "database": c.database if c.db_type != "sqlite" else "",
                    "owner": info["owner"], "visibility": c.visibility, "grants": info["grants"], "people": info["people"],
                    "created_at": c.created_at.isoformat() if c.created_at else None})
    return jsonify({"ok": True, "connections": out, "levels": db_access.LEVEL_LABEL})


@app.route("/api/admin/connections/<int:conn_id>/access", methods=["GET"])
@requires("connection:manage", workspace="advanced")
def api_admin_connection_access(conn_id):
    """Who can see, ask questions about and manage one connection, and why (grants with who granted them and when)."""
    p = current_principal()
    conn = db_access.load_connection(p, conn_id)
    if conn is None or not db_access.can_manage(p, conn):
        return jsonify({"ok": False, "error": "Not found."}), 404
    return jsonify({"ok": True, "connection": db_access.describe(p, conn), "levels": db_access.LEVEL_LABEL})


@app.route("/api/admin/connections/<int:conn_id>/grants/<int:grant_id>", methods=["DELETE"])
@requires("connection:manage", workspace="advanced")
def api_admin_connection_revoke(conn_id, grant_id):
    try:
        db_access.revoke(current_principal(), conn_id, grant_id)
    except AuthorizationError as exc:
        return _admin_error(exc)
    return jsonify({"ok": True})


# ------------------------------------------------------------------------- database access: waiting screen, tickets, overview
def _access_payload(p) -> dict:
    dbs = [{"id": c.id, "name": c.name, "db_type": c.db_type, "access": lvl, "access_label": db_access.SHORT_LABEL[lvl],
            "can_ask": db_access.can_ask(p, c)} for c, lvl in db_access.visible_connections(p)]
    can_connect = p.has("connection:manage")
    # The waiting screen is for Normal Users. SQL Experts without connection rights (e.g. a data steward who approves corrections)
    # keep their workspace: their pages need no database of their own, and every data API still refuses without one.
    return {"can_connect": can_connect, "databases": dbs, "waiting": p.workspace_role == "user" and not can_connect and not dbs}


def _signed_in():
    p = current_principal()
    return p, (None if p is not None else (jsonify({"ok": False, "error": "Please log in."}), 401))


@app.route("/api/access/status", methods=["GET"])
@login_required
def api_access_status():
    """What the signed-in person may do with databases. With no database shared and no right to connect one, the app shows the
    waiting screen. Lists only databases the person may at least view."""
    p, err = _signed_in()
    if err:
        return err
    return jsonify({"ok": True, **_access_payload(p), "tickets": access_tickets.mine(p)})


def _ticket_error(exc):
    return jsonify({"ok": False, "error": str(exc)}), exc.status


@app.route("/api/tickets", methods=["POST"])
@login_required
def api_ticket_open():
    """Opens an access request: a unique ticket number and a pre-filled email draft to review. Sends nothing."""
    p, err = _signed_in()
    if err:
        return err
    try:
        return jsonify({"ok": True, "ticket": access_tickets.open_ticket(p, (request.json or {}).get("message", ""))}), 201
    except access_tickets.TicketError as exc:
        return _ticket_error(exc)


@app.route("/api/tickets/<int:ticket_id>", methods=["GET"])
@login_required
def api_ticket_get(ticket_id):
    p, err = _signed_in()
    if err:
        return err
    try:
        return jsonify({"ok": True, "ticket": access_tickets.get_draft(p, ticket_id)})
    except access_tickets.TicketError as exc:
        return _ticket_error(exc)


@app.route("/api/tickets/<int:ticket_id>/send", methods=["POST"])
@login_required
def api_ticket_send(ticket_id):
    """The requester pressed Send (via=app: DataPilot delivers the draft; via=mail_app: sent from the requester's own mail app)."""
    p, err = _signed_in()
    if err:
        return err
    try:
        return jsonify({"ok": True, "ticket": access_tickets.send(p, ticket_id, via=str((request.json or {}).get("via") or "app"))})
    except access_tickets.TicketError as exc:
        return _ticket_error(exc)
    except (OSError, smtplib.SMTPException):
        app.logger.exception("Access request delivery failed")
        return jsonify({"ok": False, "error": "The email could not be sent. Try again, or use 'Open in my email app'."}), 502


@app.route("/api/admin/access-requests", methods=["GET"])
@requires("connection:manage", workspace="advanced")
def api_access_requests():
    try:
        return jsonify({"ok": True, "tickets": access_tickets.for_managers(current_principal(), request.args.get("status", "open"))})
    except access_tickets.TicketError as exc:
        return _ticket_error(exc)


@app.route("/api/admin/access-requests/<int:ticket_id>/resolve", methods=["POST"])
@requires("connection:manage", workspace="advanced")
def api_access_request_resolve(ticket_id):
    try:
        return jsonify({"ok": True, "ticket": access_tickets.resolve(current_principal(), ticket_id)})
    except access_tickets.TicketError as exc:
        return _ticket_error(exc)


_OVERVIEW_SCHEMAS: dict = {}
OVERVIEW_SCHEMA_TTL = 300


def _overview_schema(conn):
    """The connection's schema: from this session when it is the open connection, else read (and cached for a few minutes)."""
    sid = session.get("sid")
    state = session_store.peek(sid) if sid else None
    if state is not None and state.schema is not None and getattr(state, "connection_id", None) == conn.id:
        return state.schema
    hit = _OVERVIEW_SCHEMAS.get(conn.id)
    if hit and time.time() - hit[0] < OVERVIEW_SCHEMA_TTL:
        return hit[1]
    engine = _connect_engine_from_saved(conn)
    try:
        schema = db_connector.introspect_schema(engine)
    finally:
        db_connector.dispose_engine(engine)
    _OVERVIEW_SCHEMAS[conn.id] = (time.time(), schema)
    return schema


def _current_adhoc(p):
    """This session's open database when it is not a saved connection (an upload connected without saving). Only people who may
    connect databases can have one (the request hook closes it otherwise)."""
    sid = session.get("sid")
    state = session_store.peek(sid) if sid else None
    if (p is None or state is None or state.engine is None or state.schema is None or getattr(state, "connection_id", None)
            or not state.connection_key or not p.has("connection:manage")):
        return None
    return state


def _current_json(state) -> dict:
    name = (state.connection_label or "").split(":", 1)[-1].lstrip("/") or "Current database"
    return {"id": "current", "name": f"{name} (not saved)", "db_type": state.db_type, "access": "query", "saved": False,
            "can_save": bool(state.db_type == "sqlite" and state.sqlite_path and _allowed_sqlite_path(state.sqlite_path)), "access_label": "Open in this session only, not saved",
            "can_ask": True}


@app.route("/api/overview/databases", methods=["GET"])
@login_required
def api_overview_databases():
    p, err = _signed_in()
    if err:
        return err
    out = _access_payload(p)
    cur = _current_adhoc(p)
    if cur is not None:
        out["databases"] = [_current_json(cur)] + out["databases"]
    # The overview follows the database open in THIS session (2026-11-26): nothing is shown for a database the person did not
    # connect, and no other database (an earlier test database, the first saved one) stands in for it. Only a database that is
    # still listed for this person (access re-checked on every request) can be the active one.
    sid = session.get("sid")
    state = session_store.peek(sid) if sid else None
    active = None
    if state is not None and state.engine is not None and state.schema is not None:
        active = state.connection_id if getattr(state, "connection_id", None) else ("current" if cur is not None else None)
    listed = {str(d["id"]) for d in out["databases"]}
    out["active"] = active if active is not None and str(active) in listed else None
    out["can_switch"] = p.can_access_workspace("advanced")      # Admin / SQL Expert: switch freely and connect new databases
    return jsonify({"ok": True, **out})


def _analysis_progress(status: dict) -> dict:
    """Which step of the analysis runs, how far it is and when it last moved (shown on the Database Overview while it runs). Only
    the indexer's own phase, fraction, short status message and timestamp: no error text, table names or data."""
    return {"phase": status.get("phase") or "", "progress": status.get("progress") or 0, "message": status.get("message") or "",
            "updated_at": status.get("updated_at")}


@app.route("/api/overview/current", methods=["GET"])
@login_required
def api_overview_current():
    """The overview of the database open in this session that is not saved (only its connector can see it)."""
    p, err = _signed_in()
    if err:
        return err
    state = _current_adhoc(p)
    if state is None:
        return jsonify({"ok": False, "error": "No unsaved database is open in this session."}), 404
    visible = _protection(state).visible_schema()
    store = indexer.get_manager().store
    idx = store.get_index(p.user_id, state.connection_key)
    listing = {"tables": [], "relationships": []}
    if idx is not None:
        scopes = approvals.visible_scopes(p, state.connection_key, None)
        listing = data_dictionary.listing(store, p.user_id, state.connection_key, visible, data_dictionary.confirmations(scopes, visible), [],
                                          data_dictionary.relationship_decisions(scopes, visible))
    info = _current_json(state)
    st = indexer.get_manager().status(p.user_id, state.connection_key, state.schema.fingerprint) if idx else {}
    live = st.get("state") if idx else None
    out = db_overview.build(listing, visible, database_name=info["name"], index_state=live, db_type=state.db_type)
    out["analysis"] = _analysis_progress(st) if out.get("analysing") else None
    out.update({"your_access": "query", "can_ask": True, "saved": False, "can_save": info["can_save"]})
    return jsonify({"ok": True, "overview": out})


@app.route("/api/connections/current/save", methods=["POST"])
@requires("connection:manage", workspace="advanced")
def api_save_current_connection():
    """Saves the SQLite database open in this session (connected without saving) so it can be shared and reopened. The file stays
    in the upload folder; DataPilot then analyses it under the saved connection."""
    p = current_principal()
    state = _current_adhoc(p)
    if state is None:
        return jsonify({"ok": False, "error": "No unsaved database is open in this session."}), 404
    if state.db_type != "sqlite" or not state.sqlite_path or not _allowed_sqlite_path(state.sqlite_path):
        return jsonify({"ok": False, "error": "Only an uploaded SQLite file can be saved this way; reconnect a server database with "
                                              "'Save this connection' ticked."}), 400
    name = " ".join(str((request.json or {}).get("name") or "").split())[:120]
    if not name:
        return jsonify({"ok": False, "error": "Give the connection a name."}), 400
    db = get_session()
    try:
        rec = SavedConnection(user_id=p.user_id, tenant_id=p.tenant_id, name=name, db_type="sqlite", sqlite_path=state.sqlite_path,
                              encrypted_password=crypto_utils.encrypt("", tenant_id=p.tenant_id))
        db.add(rec)
        db.commit()
        cid = rec.id
        saved = db.get(SavedConnection, cid)
        db.expunge(saved)
    finally:
        db.close()
    state.connection_id, state.sqlite_path = cid, ""
    key, label = _saved_key_and_label(saved)
    index_status = _start_indexing(state, state.engine, state.schema, key, label, "sqlite")
    db = get_session()
    try:
        db.query(Conversation).filter_by(id=state.conversation_id, user_id=p.user_id).update({Conversation.connection_id: cid})
        db.commit()
    finally:
        db.close()
    audit.record("connection_created", user_id=p.user_id, tenant_id=p.tenant_id, action="connection:create", resource=f"connection:{cid}",
                 decision="allow", outcome="success", risk="medium", db_type="sqlite", source="saved_from_session")
    return jsonify({"ok": True, "id": cid, "name": name, "index": index_status})


@app.route("/api/overview/<int:conn_id>", methods=["GET"])
@login_required
def api_overview(conn_id):
    """The Database Overview of one connection, for anyone who may at least view it (core/db_overview.py). An id of a connection the
    caller may not view - of this or another organisation - answers 404 and reveals nothing about it."""
    p, err = _signed_in()
    if err:
        return err
    conn = db_access.load_connection(p, conn_id)
    if conn is None or not db_access.can_view(p, conn):
        audit.record("authz_denied", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="overview:view",
                     resource=f"connection:{conn_id}", decision="deny", outcome="denied", risk="medium")
        return jsonify({"ok": False, "error": "Not found."}), 404
    try:
        schema = _overview_schema(conn)
    except DBConnectionError as exc:
        return jsonify({"ok": False, "error": f"The database could not be read: {redact_secrets(exc)}"}), 502
    db = get_session()
    try:
        from sqlalchemy import or_
        rows = db.query(DataPolicy).filter(DataPolicy.tenant_id == p.tenant_id,
                                           or_(DataPolicy.connection_id.is_(None), DataPolicy.connection_id == conn.id)).all()
        db.expunge_all()
    finally:
        db.close()
    visible = data_protection.ProtectionContext(p, rows, schema, _tenant_settings(p)).visible_schema()
    key = indexer.make_connection_key(p.user_id, conn.db_type, saved_id=conn.id)
    store = indexer.get_manager().store
    index_user = next((u for u in (indexer.get_manager().index_owner(p.user_id, key), p.user_id) if store.get_index(u, key)), None)  # the shared index first
    idx = store.get_index(index_user, key) if index_user is not None else None
    listing = {"tables": [], "relationships": []}
    if idx is not None:
        scopes = approvals.visible_scopes(p, key, conn.id)
        listing = data_dictionary.listing(store, index_user, key, visible, data_dictionary.confirmations(scopes, visible), [],
                                          data_dictionary.relationship_decisions(scopes, visible))
    st = indexer.get_manager().status(index_user, key, schema.fingerprint) if idx else {}
    live = st.get("state") if idx else None
    out = db_overview.build(listing, visible, database_name=conn.name, index_state=live, db_type=conn.db_type)
    out["analysis"] = _analysis_progress(st) if out.get("analysing") else None
    out["your_access"] = db_access.effective_access(p, conn)
    out["can_ask"] = db_access.can_ask(p, conn)
    audit.record("overview_viewed", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="overview:view",
                 resource=f"connection:{conn.id}", decision="allow", outcome="success", risk="low")
    return jsonify({"ok": True, "overview": out})


@app.before_request
def _enforce_live_connection_access():
    """A database opened in this session stays usable only while the person may still use it: a revoked grant, a removed role or a
    deactivated account closes it on the very next request, whatever page or API call that request is."""
    sid = session.get("sid")
    if not sid or not request.path.startswith("/api/"):
        return None
    state = session_store.peek(sid)
    if state is None or state.engine is None:
        return None
    p = current_principal()
    if p is None:
        session_store.reset(sid)
        return None
    if getattr(state, "connection_id", None):
        conn = db_access.load_connection(p, state.connection_id)
        allowed = conn is not None and rbac.can_use_connection(p, conn).allowed
    else:
        allowed = p.has("connection:manage")      # ad-hoc connections: only people who may enter connection details
    if not allowed:
        session_store.reset(sid)
        audit.record("connection_closed_access_lost", user_id=p.user_id, tenant_id=p.tenant_id, action="connection:use",
                     resource=f"connection:{getattr(state, 'connection_id', None)}", decision="deny", outcome="closed", risk="medium")
    return None


@app.route("/api/me", methods=["GET"])
@login_required
def api_me():
    p = current_principal()
    if p is None:
        return jsonify({"ok": False, "error": "Please log in."}), 401
    db = get_session()
    try:
        u = db.query(AppUser).filter_by(id=p.user_id).first()
        tenant = db.query(Tenant).filter_by(id=p.tenant_id).first() if p.tenant_id else None
        from core import avatars
        return jsonify({"ok": True, "user": {"id": p.user_id, "username": u.username if u else p.username, "email": u.email if u else "",
                                             "mfa_enabled": bool(u and u.mfa_enabled), "avatar_version": avatars.version(p.user_id)},
                        "tenant": {"id": tenant.id, "name": tenant.name} if tenant else None,
                        "roles": list(p.roles), "permissions": sorted(p.permissions), "workspace_role": p.workspace_role})
    finally:
        db.close()


@app.route("/api/me/avatar", methods=["GET"])
@login_required
def api_avatar_get():
    """The signed-in user's own profile picture (a PNG this app wrote itself)."""
    from core import avatars
    p = current_principal()
    try:
        if p is None:
            raise FileNotFoundError
        with open(avatars.path_for(p.user_id), "rb") as fh:  # small (256x256); read at once so no file handle stays open
            resp = app.response_class(fh.read(), mimetype="image/png")
    except FileNotFoundError:
        return jsonify({"ok": False, "error": "No profile picture."}), 404
    resp.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route("/api/me/avatar", methods=["POST", "DELETE"])
@login_required
def api_avatar_set():
    from core import avatars
    p = current_principal()
    if p is None:
        return jsonify({"ok": False, "error": "Please log in."}), 401
    if request.method == "DELETE":
        avatars.delete(p.user_id)
        audit.record("avatar_removed", user_id=p.user_id, tenant_id=p.tenant_id, action="account:update", decision="allow",
                     outcome="success", risk="low")
        return jsonify({"ok": True, "avatar_version": None})
    f = request.files.get("avatar")
    if f is None:
        return jsonify({"ok": False, "error": "Choose an image file."}), 400
    data = f.stream.read(Config.AVATAR_MAX_BYTES + 1)
    try:
        avatars.save(p.user_id, data)
    except avatars.AvatarError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    audit.record("avatar_changed", user_id=p.user_id, tenant_id=p.tenant_id, action="account:update", decision="allow",
                 outcome="success", risk="low")
    return jsonify({"ok": True, "avatar_version": avatars.version(p.user_id)})


@app.route("/api/admin/retention/purge", methods=["POST"])
@requires("tenant:manage", workspace="admin")
def api_admin_retention_purge():
    from core import retention
    p = current_principal()
    return jsonify({"ok": True, **retention.purge_conversations(p.tenant_id, actor_id=p.user_id)})


@app.route("/api/admin/settings", methods=["GET", "POST"])
@requires("tenant:manage", workspace="admin")
def api_admin_settings():
    import json as _json
    p = current_principal()
    ALLOWED = {"ai_send_results": bool, "ai_max_classification": str, "export_max_classification": str, "four_eyes": bool, "retention_days": int, "mfa_required": bool}
    db = get_session()
    try:
        t = db.get(Tenant, p.tenant_id)
        cur = _json.loads(t.settings_json or "{}")
        if request.method == "POST":
            for k, v in (request.json or {}).items():
                if k not in ALLOWED or not isinstance(v, ALLOWED[k]):
                    return jsonify({"ok": False, "error": f"invalid setting {k}"}), 400
                if k.endswith("classification") and v not in rbac.CLEARANCE:
                    return jsonify({"ok": False, "error": f"invalid classification for {k}"}), 400
                if k == "four_eyes" and v is False:
                    return jsonify({"ok": False, "error": "four-eyes approval cannot be switched off."}), 400
                cur[k] = v
            t.settings_json = _json.dumps(cur)
            db.commit()
            audit.record("tenant_settings_changed", user_id=p.user_id, tenant_id=p.tenant_id, roles=list(p.roles), action="tenant:manage",
                         decision="allow", outcome="updated", risk="high", keys=sorted(request.json or {}))
        return jsonify({"ok": True, "settings": cur})
    finally:
        db.close()


def _is_loopback(host: str) -> bool:
    import ipaddress
    h = (host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def dev_server_settings(host: str, production: bool) -> dict:
    """Settings for `python app.py` (the Flask development server). Debug mode (interactive debugger, auto-reload) is on in
    development, but it is never served beyond this machine: the debugger can run code, so a development server bound to a
    network address (0.0.0.0, a LAN IP) is refused. Serving other machines goes through `python serve.py` (waitress)."""
    debug = not production
    if debug and not _is_loopback(host):
        raise SystemExit(f"Refusing to start the development server with debug mode on {host!r}: it would expose the Flask "
                         "debugger to the network. Use `python serve.py` (DATAPILOT_ENV=production) to serve other machines, "
                         "or bind to 127.0.0.1.")
    return {"debug": debug, "host": host}


if __name__ == "__main__":
    app.run(**dev_server_settings(os.getenv("DATAPILOT_HOST", "127.0.0.1"), Config.PRODUCTION), port=int(os.getenv("PORT", "5003")))
