"""RFC 6238 TOTP (SHA-1, 6 digits, 30 s), enrolment with QR provisioning, hashed single-use recovery codes, replay protection."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def code(secret: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", int((time.time() if at is None else at) // step)), hashlib.sha1).digest()
    o = mac[-1] & 15
    return str((struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


def verify(secret: str, supplied: str, at: float | None = None, window: int = 1) -> bool:
    now = time.time() if at is None else at
    return any(hmac.compare_digest(code(secret, now + d * 30), str(supplied)) for d in range(-window, window + 1))


# ------------------------------------------------------------------ enrolment / verification service (used by the login flow)
import io  # noqa: E402
import json  # noqa: E402
from urllib.parse import quote  # noqa: E402

from werkzeug.security import check_password_hash, generate_password_hash  # noqa: E402

RECOVERY_CODES = 10
ISSUER = "DataPilot"


class MFAError(Exception):
    pass


def provisioning_uri(secret: str, account: str, issuer: str = ISSUER) -> str:
    return f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def qr_svg(uri: str) -> str:
    import segno
    buf = io.BytesIO()
    segno.make(uri, error="m").save(buf, kind="svg", scale=4)
    return buf.getvalue().decode("utf-8")


def _step(at: float | None = None) -> int:
    return int((time.time() if at is None else at) // 30)


def _matching_step(secret: str, supplied: str, at: float | None = None, window: int = 1) -> int | None:
    now = time.time() if at is None else at
    for d in range(-window, window + 1):
        if hmac.compare_digest(code(secret, now + d * 30), str(supplied).strip()):
            return _step(now + d * 30)
    return None


def start_enrollment(user, tenant_id) -> dict:
    from core import crypto_utils
    secret = new_secret()
    user.mfa_pending_secret = crypto_utils.encrypt(secret, tenant_id=tenant_id)
    uri = provisioning_uri(secret, user.email or user.username)
    return {"secret": secret, "otpauth_uri": uri, "qr_svg": qr_svg(uri)}


def confirm_enrollment(user, tenant_id, supplied: str) -> list:
    from core import crypto_utils
    if not user.mfa_pending_secret:
        raise MFAError("Start enrolment first.")
    secret = crypto_utils.decrypt(user.mfa_pending_secret, tenant_id=tenant_id)
    step = _matching_step(secret, supplied)
    if step is None:
        raise MFAError("The code is not valid.")
    codes = [secrets.token_hex(5) for _ in range(RECOVERY_CODES)]
    user.mfa_secret, user.mfa_pending_secret, user.mfa_enabled = user.mfa_pending_secret, None, True
    user.mfa_recovery = json.dumps([generate_password_hash(c) for c in codes])
    user.mfa_last_step = step
    return codes


def verify_login(user, tenant_id, supplied: str) -> str:
    """Returns 'totp' or 'recovery' on success; raises MFAError. A TOTP step can be used once (replay protection); a recovery
    code is consumed."""
    from core import crypto_utils
    if not user.mfa_enabled or not user.mfa_secret:
        raise MFAError("MFA is not enabled for this account.")
    supplied = str(supplied or "").strip()
    secret = crypto_utils.decrypt(user.mfa_secret, tenant_id=tenant_id)
    if supplied.isdigit() and len(supplied) == 6:
        step = _matching_step(secret, supplied)
        if step is None:
            raise MFAError("The code is not valid.")
        if user.mfa_last_step is not None and step <= user.mfa_last_step:
            raise MFAError("This code was already used; wait for the next one.")
        user.mfa_last_step = step
        return "totp"
    hashes = json.loads(user.mfa_recovery or "[]")
    for i, h in enumerate(hashes):
        if check_password_hash(h, supplied):
            del hashes[i]
            user.mfa_recovery = json.dumps(hashes)
            return "recovery"
    raise MFAError("The code is not valid.")


def reset(user) -> None:
    user.mfa_enabled, user.mfa_secret, user.mfa_pending_secret, user.mfa_recovery, user.mfa_last_step = False, None, None, None, None
