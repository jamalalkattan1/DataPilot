"""Self-service password reset.

Flow: request (username or email) -> an email with a one-time link -> the link opens the reset page -> a new password.
Security properties:
  * no account enumeration: a request always gets the same answer, whether or not the account exists, is disabled or was throttled
    by the per-account cooldown; only the abuse limit (per identifier and per client address) answers differently, and it applies to
    any identifier alike;
  * the token is 256 bits from `secrets`, sent only in the email; the database keeps its SHA-256 digest, so a copy of the table
    cannot reset a password; lookup by digest, no timing-sensitive comparison of secrets;
  * a token expires (PASSWORD_RESET_TTL_MINUTES), works once, and a new request or a successful reset voids the account's other
    tokens;
  * a reset ends every existing session of the account (session_epoch) and leaves two-factor sign-in enabled: the next sign-in still
    needs the second factor;
  * nothing secret is logged: the audit trail records the event and the user id, never the token, the link or the password.
Delivery: "smtp" (SMTP_* settings) or "outbox" (one file per email, for local development and demonstrations)."""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import smtplib
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage

from config import Config

log = logging.getLogger(__name__)

GENERIC_REQUEST_MESSAGE = ("If an account matches what you entered, we have sent a link to reset its password. "
                           "The link is valid for {minutes} minutes and can be used once.")
MIN_PASSWORD, MAX_PASSWORD = 8, 128


class ResetError(Exception):
    pass


class DeliveryError(Exception):
    pass


def _digest(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


class _Window:
    """Sliding-window counter per key (per process), used to limit reset requests."""

    def __init__(self, clock=time.time):
        self.clock, self._hits, self._lock = clock, {}, threading.Lock()

    def hit(self, key, limit: int, window: int) -> bool:
        """Records a request; False when the key is over its limit in the window (the request is then refused)."""
        with self._lock:
            now = self.clock()
            kept = [t for t in self._hits.get(key, []) if now - t < window]
            if len(kept) >= limit:
                self._hits[key] = kept
                return False
            kept.append(now)
            self._hits[key] = kept
            return True

    def clear(self):
        with self._lock:
            self._hits.clear()


limiter = _Window()


def validate_new_password(password: str, user) -> None:
    password = password or ""
    if len(password) < MIN_PASSWORD:
        raise ResetError(f"Password must be at least {MIN_PASSWORD} characters.")
    if len(password) > MAX_PASSWORD:
        raise ResetError(f"Password must be at most {MAX_PASSWORD} characters.")
    low = password.lower()
    if user is not None and low in {(user.username or "").lower(), (user.email or "").lower()}:
        raise ResetError("Choose a password that is different from your username and email.")
    if len(set(password)) < 3:
        raise ResetError("Choose a password that is harder to guess.")


def _link(base_url: str, token: str) -> str:
    return f"{base_url.rstrip('/')}/reset-password?token={token}"


def _deliver(to_addr: str, username: str, link: str) -> None:
    minutes = Config.PASSWORD_RESET_TTL_MINUTES
    msg = EmailMessage()
    msg["Subject"] = f"{Config.APP_NAME}: reset your password"
    msg["From"] = Config.SMTP_FROM or f"no-reply@{(Config.APP_NAME or 'datapilot').lower()}.local"
    msg["To"] = to_addr
    msg.set_content(
        f"Hello {username},\n\nSomeone (hopefully you) asked to reset the password of your {Config.APP_NAME} account.\n\n"
        f"Open this link to choose a new password (valid for {minutes} minutes, usable once):\n{link}\n\n"
        "If you did not ask for this, you can ignore this email; your password stays unchanged.\n")
    mode = Config.PASSWORD_RESET_DELIVERY
    if mode == "outbox":
        if Config.PRODUCTION:
            raise DeliveryError("The outbox delivery is for development only; configure SMTP for production.")
        os.makedirs(Config.PASSWORD_RESET_OUTBOX_DIR, exist_ok=True)
        name = f"{datetime.utcnow().strftime('%Y%m%dT%H%M%S%f')}-{secrets.token_hex(4)}.eml"   # sorts in sending order
        path = os.path.join(Config.PASSWORD_RESET_OUTBOX_DIR, name)
        with open(path, "wb") as fh:
            fh.write(bytes(msg))
        log.info("Password reset email written to the local outbox (%s)", name)
        return
    if mode == "smtp":
        if not Config.SMTP_HOST:
            raise DeliveryError("SMTP_HOST is not configured.")
        with smtplib.SMTP(Config.SMTP_HOST, Config.SMTP_PORT, timeout=15) as s:
            if Config.SMTP_STARTTLS:
                s.starttls()
            if Config.SMTP_USER:
                s.login(Config.SMTP_USER, Config.SMTP_PASSWORD)
            s.send_message(msg)
        return
    raise DeliveryError(f"Unknown PASSWORD_RESET_DELIVERY {mode!r}.")


def base_url_for(request_host_url: str | None) -> str | None:
    """The address used in the emailed link. In production only the configured PUBLIC_BASE_URL is used (a link built from the
    request's Host header could point a victim at an attacker's site); in development the request's own address is acceptable."""
    if Config.PUBLIC_BASE_URL:
        return Config.PUBLIC_BASE_URL
    if Config.PRODUCTION:
        return None
    return (request_host_url or "").rstrip("/") or None


def request_reset(identifier: str, client_addr: str, base_url: str | None) -> dict:
    """Handles a reset request. Returns {'ok': True, 'message': <generic text>} or {'ok': False, 'throttled': True} (abuse limit).
    The answer never says whether an account exists."""
    from core import audit
    from models import AppUser, PasswordResetToken, get_session
    ident = (identifier or "").strip()[:200]
    message = GENERIC_REQUEST_MESSAGE.format(minutes=Config.PASSWORD_RESET_TTL_MINUTES)
    limit, window = Config.PASSWORD_RESET_MAX_REQUESTS, Config.PASSWORD_RESET_WINDOW_SECONDS
    if not limiter.hit(("id", ident.lower(), client_addr), limit, window) or not limiter.hit(("addr", client_addr), limit * 4, window):
        audit.record("password_reset_throttled", decision="deny", outcome="throttled", risk="medium")
        return {"ok": False, "throttled": True}
    if not ident:
        return {"ok": True, "message": message}
    db = get_session()
    try:
        user = (db.query(AppUser).filter((AppUser.username == ident) | (AppUser.email == ident.lower())).first())
        if user is None or user.is_active is False:
            audit.record("password_reset_requested", decision="allow", outcome="no_account_or_inactive", risk="low")
            return {"ok": True, "message": message}
        now = datetime.utcnow()
        recent = (db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None),
                                                       PasswordResetToken.created_at > now - timedelta(seconds=Config.PASSWORD_RESET_COOLDOWN_SECONDS))
                  .first())
        if recent is not None:
            audit.record("password_reset_requested", user_id=user.id, tenant_id=user.tenant_id, decision="allow", outcome="cooldown",
                         risk="low")
            return {"ok": True, "message": message}
        outcome = _issue_and_send(db, user, base_url, now)
        audit.record("password_reset_requested", user_id=user.id, tenant_id=user.tenant_id, decision="allow", outcome=outcome,
                     risk="medium" if outcome == "not_configured" else "low")
        return {"ok": True, "message": message}
    finally:
        db.close()


def _issue_and_send(db, user, base_url: str | None, now: datetime) -> str:
    """Creates a new one-time token for the user (voiding earlier unused ones) and emails the link to the registered address.
    Returns 'sent' | 'delivery_failed' | 'not_configured'."""
    from models import PasswordResetToken
    if not base_url:
        log.warning("Password reset requested but PUBLIC_BASE_URL is not configured (required in production); no email sent")
        return "not_configured"
    # a new request voids the account's earlier unused tokens: only the newest link works
    db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)) \
        .update({PasswordResetToken.used_at: now}, synchronize_session=False)
    token = secrets.token_urlsafe(32)
    db.add(PasswordResetToken(user_id=user.id, token_hash=_digest(token), created_at=now,
                              expires_at=now + timedelta(minutes=Config.PASSWORD_RESET_TTL_MINUTES)))
    db.commit()
    try:
        _deliver(user.email, user.username, _link(base_url, token))
        return "sent"
    except Exception as exc:  # noqa: BLE001 - the caller reports the outcome; the error type is logged, never the link
        log.error("Password reset email could not be delivered: %s", type(exc).__name__)
        return "delivery_failed"


def admin_send_reset(user_id: int, tenant_id: int, actor_id: int, base_url: str | None) -> str:
    """An administrator sends a reset link to a member of their own organisation, to the email address registered on the account.
    The administrator never sees the link or a password. Returns 'sent' | 'delivery_failed' | 'not_configured' | 'cooldown';
    raises LookupError (no such member) or ResetError (deactivated account)."""
    from core import audit
    from models import AppUser, PasswordResetToken, get_session
    db = get_session()
    try:
        user = db.query(AppUser).filter_by(id=user_id, tenant_id=tenant_id).first()
        if user is None:
            raise LookupError(user_id)
        if user.is_active is False:
            raise ResetError("This account is deactivated. Activate it before sending a password reset.")
        now = datetime.utcnow()
        recent = (db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None),
                                                       PasswordResetToken.created_at > now - timedelta(seconds=Config.PASSWORD_RESET_COOLDOWN_SECONDS))
                  .first())
        outcome = "cooldown" if recent is not None else _issue_and_send(db, user, base_url, now)
        audit.record("password_reset_sent_by_admin", user_id=actor_id, tenant_id=tenant_id, action="user:manage",
                     resource=f"user:{user.id}", decision="allow", outcome=outcome, risk="medium")
        return outcome
    finally:
        db.close()


def token_state(token: str) -> str:
    """'valid' | 'invalid' | 'expired' | 'used' for the reset page (nothing about the account is revealed)."""
    from models import PasswordResetToken, get_session
    if not token or len(token) > 200:
        return "invalid"
    db = get_session()
    try:
        row = db.query(PasswordResetToken).filter_by(token_hash=_digest(token)).first()
        if row is None:
            return "invalid"
        if row.used_at is not None:
            return "used"
        if row.expires_at <= datetime.utcnow():
            return "expired"
        return "valid"
    finally:
        db.close()


STATE_MESSAGES = {
    "invalid": "This reset link is not valid. Request a new one.",
    "expired": "This reset link has expired. Request a new one.",
    "used": "This reset link has already been used. Request a new one if you still need to reset your password.",
}


def reset_password(token: str, new_password: str) -> None:
    """Sets the new password if the token is valid; raises ResetError otherwise. Atomic: the token is marked used in the same
    transaction that changes the password, so a link cannot be used twice even by concurrent requests."""
    from werkzeug.security import generate_password_hash

    from core import audit
    from models import AppUser, PasswordResetToken, get_session
    state = token_state(token)
    if state != "valid":
        raise ResetError(STATE_MESSAGES[state])
    db = get_session()
    try:
        now = datetime.utcnow()
        row = db.query(PasswordResetToken).filter_by(token_hash=_digest(token)).first()
        user = db.get(AppUser, row.user_id) if row else None
        if user is None or user.is_active is False:
            raise ResetError(STATE_MESSAGES["invalid"])
        validate_new_password(new_password, user)
        claimed = (db.query(PasswordResetToken)
                   .filter(PasswordResetToken.id == row.id, PasswordResetToken.used_at.is_(None), PasswordResetToken.expires_at > now)
                   .update({PasswordResetToken.used_at: now}, synchronize_session=False))
        if claimed != 1:
            db.rollback()
            raise ResetError(STATE_MESSAGES["used"])
        db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)) \
            .update({PasswordResetToken.used_at: now}, synchronize_session=False)
        user.password_hash = generate_password_hash(new_password)
        user.session_epoch = (user.session_epoch or 0) + 1        # every existing session of the account ends
        db.commit()
        audit.record("password_reset_completed", user_id=user.id, tenant_id=user.tenant_id, action="auth:password_reset",
                     decision="allow", outcome="success", risk="medium")
    finally:
        db.close()


def change_password(user_id: int, current_password: str, new_password: str) -> int:
    """A signed-in user changes their own password: the current password must be right, the new one meets the same rules as a
    reset. Every OTHER session of the account ends (session_epoch); returns the new epoch so the caller keeps this session."""
    from werkzeug.security import check_password_hash, generate_password_hash

    from core import audit
    from models import AppUser, get_session
    db = get_session()
    try:
        user = db.get(AppUser, user_id)
        if user is None or user.is_active is False:
            raise ResetError("This account is not available.")
        if not check_password_hash(user.password_hash, current_password or ""):
            raise ResetError("The current password is not correct.")
        if current_password == new_password:
            raise ResetError("Choose a new password that is different from the current one.")
        validate_new_password(new_password, user)
        user.password_hash = generate_password_hash(new_password)
        user.session_epoch = (user.session_epoch or 0) + 1
        db.commit()
        audit.record("password_changed", user_id=user.id, tenant_id=user.tenant_id, action="auth:password_change", decision="allow",
                     outcome="success", risk="medium")
        return user.session_epoch
    finally:
        db.close()
