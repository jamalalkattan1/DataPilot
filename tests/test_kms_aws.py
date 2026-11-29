"""AWS KMS envelope provider exercised with the real boto3 client against a local AWS-KMS-compatible emulator (moto server).
This proves the integration code and failure handling; it is not a test against AWS itself."""
import json
import os
import socket

import pytest

boto3 = pytest.importorskip("boto3")
moto_server = pytest.importorskip("moto.server")

from core import crypto_utils, kms  # noqa: E402


@pytest.fixture(scope="module")
def endpoint():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    srv = moto_server.ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    srv.start()
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    yield f"http://127.0.0.1:{port}"
    srv.stop()


def _owner_only(path) -> bool:
    """POSIX: mode 0600. Windows (no mode bits): the ACL has exactly one entry, the current user, with no inherited entries."""
    if os.name != "nt":
        return oct(os.stat(path).st_mode & 0o777) == "0o600"
    import getpass
    import subprocess
    out = subprocess.run(["icacls", path], capture_output=True, text=True).stdout
    entries = [ln.replace(path, "").strip() for ln in out.splitlines() if ":" in ln.replace(path, "") and "Successfully" not in ln]
    return len(entries) == 1 and getpass.getuser().lower() in entries[0].lower() and "(I)" not in entries[0] and "(F)" in entries[0]


def _client(endpoint):
    return boto3.client("kms", region_name="us-east-1", endpoint_url=endpoint, aws_access_key_id="testing", aws_secret_access_key="testing")


def test_envelope_encryption_rotation_and_no_plaintext_on_disk(endpoint, tmp_path, monkeypatch):
    c = _client(endpoint)
    key_id = c.create_key(Description="datapilot-test")["KeyMetadata"]["KeyId"]
    ring = str(tmp_path / "keyring.json")
    p = kms.AwsKmsProvider(key_id, ring, client=c, cache_seconds=0)
    monkeypatch.setattr(kms, "_provider", p)
    token = crypto_utils.encrypt("db-password-1", tenant_id=3)
    assert crypto_utils.decrypt(token, tenant_id=3) == "db-password-1"
    plain = p.master_keys()[0]
    assert plain not in open(ring).read() and _owner_only(ring)
    assert p.rotate() == 2
    assert crypto_utils.needs_rotation(token) and crypto_utils.decrypt(token, tenant_id=3) == "db-password-1"
    rotated = crypto_utils.rotate(token, tenant_id=3)
    assert not crypto_utils.needs_rotation(rotated) and crypto_utils.decrypt(rotated, tenant_id=3) == "db-password-1"


def test_kms_outage_is_loud_and_never_falls_back(endpoint, tmp_path, monkeypatch):
    c = _client(endpoint)
    key_id = c.create_key(Description="datapilot-test-2")["KeyMetadata"]["KeyId"]
    ring = str(tmp_path / "ring.json")
    p = kms.AwsKmsProvider(key_id, ring, client=c, cache_seconds=0)
    monkeypatch.setattr(kms, "_provider", p)
    token = crypto_utils.encrypt("x", tenant_id=1)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); dead = s.getsockname()[1]; s.close()
    from botocore.config import Config as BotoConfig
    down = boto3.client("kms", region_name="us-east-1", endpoint_url=f"http://127.0.0.1:{dead}", aws_access_key_id="t", aws_secret_access_key="t",
                        config=BotoConfig(connect_timeout=1, read_timeout=1, retries={"max_attempts": 1}))
    monkeypatch.setattr(kms, "_provider", kms.AwsKmsProvider(key_id, ring, client=down, cache_seconds=0))
    monkeypatch.setenv("DATAPILOT_MASTER_KEY", "an-env-key-that-must-not-be-used")
    with pytest.raises(kms.KMSUnavailable):
        crypto_utils.decrypt(token, tenant_id=1)
    with pytest.raises(kms.KMSUnavailable):
        crypto_utils.encrypt("y", tenant_id=1)


def test_wrong_encryption_context_or_key_cannot_unwrap(endpoint, tmp_path):
    c = _client(endpoint)
    k1 = c.create_key()["KeyMetadata"]["KeyId"]
    k2 = c.create_key()["KeyMetadata"]["KeyId"]
    ring = str(tmp_path / "r.json")
    kms.AwsKmsProvider(k1, ring, client=c).rotate()
    with pytest.raises(kms.KMSUnavailable):
        kms.AwsKmsProvider(k2, ring, client=c, cache_seconds=0).master_keys()


def test_env_configuration_validation(monkeypatch):
    monkeypatch.setenv("DATAPILOT_KMS_PROVIDER", "aws")
    monkeypatch.delenv("DATAPILOT_KMS_KEY_ID", raising=False)
    with pytest.raises(kms.KMSUnavailable):
        kms.configure_from_env()
    monkeypatch.setenv("DATAPILOT_KMS_PROVIDER", "vault9000")
    with pytest.raises(kms.KMSUnavailable):
        kms.configure_from_env()
