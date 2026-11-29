"""Encryption of saved database credentials.

Key hierarchy: a master key (DATAPILOT_MASTER_KEY, or FLASK_SECRET_KEY as a development fallback) is expanded with HKDF
into one data key per tenant, so a ciphertext written for one bank cannot be decrypted with another bank's key.
Ciphertexts are versioned ("v2:<key id>:<token>"); several master keys can be configured
(DATAPILOT_MASTER_KEY_PREVIOUS, comma separated) so that old values stay readable while `rotate()` re-encrypts them.
Legacy values (no prefix) written by earlier versions are still readable.

The master key must live in a secret manager / KMS or the process environment - never in source control. Encryption of
the application database file itself is a deployment responsibility (volume or database-level encryption)."""
from __future__ import annotations

import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from config import Config
from core import kms


def _masters() -> list[tuple[str, bytes]]:
    return [(hashlib.sha256(k.encode()).hexdigest()[:8], k.encode()) for k in kms.provider(Config.SECRET_KEY).master_keys()]


def _tenant_fernet(master: bytes, tenant_id) -> Fernet:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"datapilot-tenant-key", info=f"tenant:{tenant_id}".encode()).derive(master)
    return Fernet(base64.urlsafe_b64encode(key))


def _legacy() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(Config.SECRET_KEY.encode("utf-8")).digest()))


def encrypt(plaintext: str, tenant_id=None) -> str:
    if not plaintext:
        return ""
    kid, master = _masters()[0]
    return f"v2:{kid}:" + _tenant_fernet(master, tenant_id).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt(ciphertext: str, tenant_id=None) -> str:
    if not ciphertext:
        return ""
    if not ciphertext.startswith("v2:"):
        return _legacy().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    _v, kid, token = ciphertext.split(":", 2)
    for k, master in _masters():
        if k == kid:
            return _tenant_fernet(master, tenant_id).decrypt(token.encode("utf-8")).decode("utf-8")
    raise InvalidToken("unknown key id")


def needs_rotation(ciphertext: str) -> bool:
    return bool(ciphertext) and (not ciphertext.startswith("v2:") or ciphertext.split(":", 2)[1] != _masters()[0][0])


def rotate(ciphertext: str, tenant_id=None) -> str:
    return encrypt(decrypt(ciphertext, tenant_id), tenant_id) if needs_rotation(ciphertext) else ciphertext
