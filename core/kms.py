"""Master-key provider abstraction. The default reads the process environment; a cloud/HSM-backed provider implements
`master_keys()` and is selected with `register()`. `AwsKmsProvider` implements envelope
encryption against the AWS KMS API; select it with DATAPILOT_KMS_PROVIDER=aws."""
from __future__ import annotations

import os
from typing import Protocol


class KeyProvider(Protocol):
    name: str

    def master_keys(self) -> list[str]:
        """Current key first, then previous keys still needed to decrypt."""


class EnvKeyProvider:
    name = "env"

    def __init__(self, fallback: str = ""):
        self.fallback = fallback

    def master_keys(self) -> list[str]:
        current = os.getenv("DATAPILOT_MASTER_KEY") or self.fallback
        return [k for k in [current, *(os.getenv("DATAPILOT_MASTER_KEY_PREVIOUS") or "").split(",")] if k]


_provider: KeyProvider | None = None


def register(provider: KeyProvider) -> None:
    global _provider
    _provider = provider


def provider(fallback: str = "") -> KeyProvider:
    global _provider
    if _provider is None and (os.getenv("DATAPILOT_KMS_PROVIDER") or "env").strip().lower() != "env":
        configure_from_env()
    return _provider or EnvKeyProvider(fallback)


class KMSUnavailable(RuntimeError):
    pass


def restrict_to_owner(path: str) -> None:
    """Owner-only access. POSIX: mode 0600 (set at creation). Windows ignores mode bits, so the ACL (often SYSTEM,
    Administrators and the user) is replaced by one entry granting the current user full control.

    Windows: a new file can carry explicit (non-inherited) entries as well as inherited ones, for example when created by a
    fully elevated administrator (UAC off, as on GitHub's Windows Server runners). `/inheritance:r` removes only inherited
    entries, so `/reset` first drops every explicit entry. The result is then read back and must be exactly one entry, the
    current user with full control and nothing inherited; anything else raises OSError (fail closed)."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    import getpass
    import subprocess
    user = os.environ.get("USERDOMAIN", "") + "\\" + getpass.getuser() if os.environ.get("USERDOMAIN") else getpass.getuser()
    name = os.path.basename(path)
    for args in (["/reset"], ["/inheritance:r", "/grant:r", f"{user}:F"]):
        res = subprocess.run(["icacls", path, *args], capture_output=True, text=True)
        if res.returncode != 0:
            raise OSError(f"could not restrict access to {name} (icacls {args[0]} exit {res.returncode})")
    entries = _acl_entries(path)
    ok = (len(entries) == 1 and entries[0][0].lower() in (user.lower(), getpass.getuser().lower())
          and "(F)" in entries[0][1] and "(I)" not in entries[0][1])
    if not ok:
        raise OSError(f"could not restrict access to {name}: ACL is {entries}, expected only {user}:(F)")


def _acl_entries(path: str) -> list[tuple[str, str]]:
    """(principal, permissions) pairs of a file's ACL as printed by `icacls <path>`, e.g. ("HOST\\user", "(F)")."""
    import re
    import subprocess
    res = subprocess.run(["icacls", path], capture_output=True, text=True)
    if res.returncode != 0:
        raise OSError(f"could not read access rights of {os.path.basename(path)} (icacls exit {res.returncode})")
    out = []
    for line in res.stdout.splitlines():
        line = line[len(path):] if line.startswith(path) else line
        m = re.match(r"^\s*(.+?):((?:\([A-Z,]+\))+)\s*$", line)
        if m:
            out.append((m.group(1).strip(), m.group(2)))
    return out


class AwsKmsProvider:
    """Envelope encryption with AWS KMS (or any endpoint speaking the AWS KMS API). The keyring file holds only KMS-wrapped data keys
    (useless without kms:Decrypt on the configured key); plaintext data keys live in process memory for `cache_seconds`. Newest key
    first. There is deliberately no fallback to environment keys when KMS fails."""
    name = "aws-kms"
    CONTEXT = {"application": "datapilot", "purpose": "master-key"}

    def __init__(self, key_id: str, keyring_path: str, region: str | None = None, endpoint_url: str | None = None, cache_seconds: int = 300,
                 client=None):
        import boto3
        self.key_id, self.path, self.cache_seconds = key_id, keyring_path, cache_seconds
        self.client = client or boto3.client("kms", region_name=region or os.getenv("AWS_REGION") or "us-east-1", endpoint_url=endpoint_url)
        self._cache: tuple[float, list[str]] | None = None

    def _ring(self) -> list[str]:
        import json
        if not os.path.exists(self.path):
            return []
        with open(self.path) as fh:
            return json.load(fh).get("wrapped_keys", [])

    def _save(self, ring: list[str]) -> None:
        import json
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"key_id": self.key_id, "wrapped_keys": ring}, fh)
        restrict_to_owner(tmp)
        os.replace(tmp, self.path)

    def _call(self, fn, **kw):
        try:
            return getattr(self.client, fn)(**kw)
        except Exception as exc:  # noqa: BLE001
            raise KMSUnavailable(f"KMS {fn} failed: {type(exc).__name__}") from exc

    def rotate(self) -> int:
        import base64
        out = self._call("generate_data_key", KeyId=self.key_id, KeySpec="AES_256", EncryptionContext=self.CONTEXT)
        ring = [base64.b64encode(out["CiphertextBlob"]).decode(), *self._ring()]
        self._save(ring)
        self._cache = None
        return len(ring)

    def master_keys(self) -> list[str]:
        import base64
        import time as _t
        if self._cache and self._cache[0] > _t.time():
            return self._cache[1]
        ring = self._ring()
        if not ring:
            self.rotate()
            ring = self._ring()
        keys = []
        for blob in ring:
            out = self._call("decrypt", CiphertextBlob=base64.b64decode(blob), EncryptionContext=self.CONTEXT, KeyId=self.key_id)
            keys.append(base64.b64encode(out["Plaintext"]).decode())
        self._cache = (_t.time() + self.cache_seconds, keys)
        return keys


def configure_from_env() -> KeyProvider | None:
    kind = (os.getenv("DATAPILOT_KMS_PROVIDER") or "env").strip().lower()
    if kind == "aws":
        key_id, ring = os.getenv("DATAPILOT_KMS_KEY_ID"), os.getenv("DATAPILOT_KMS_KEYRING_PATH")
        if not key_id or not ring:
            raise KMSUnavailable("DATAPILOT_KMS_PROVIDER=aws needs DATAPILOT_KMS_KEY_ID and DATAPILOT_KMS_KEYRING_PATH")
        p = AwsKmsProvider(key_id, ring, os.getenv("AWS_REGION"), os.getenv("DATAPILOT_KMS_ENDPOINT") or None)
        register(p)
        return p
    if kind != "env":
        raise KMSUnavailable(f"unknown DATAPILOT_KMS_PROVIDER {kind!r}")
    return None
