import base64

from core import kms, mfa
from core import crypto_utils


def test_totp_rfc6238_vectors():
    secret = base64.b32encode(b"12345678901234567890").decode()
    for t, expected in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")):
        assert mfa.code(secret, t) == expected
    assert mfa.verify(secret, "287082", at=59) and not mfa.verify(secret, "000000", at=59)
    assert not mfa.verify(secret, "287082", at=59 + 120)


def test_custom_key_provider_is_used_and_rotation_works(monkeypatch):
    class P:
        name = "fake"
        keys = ["k-new", "k-old"]
        def master_keys(self):
            return list(self.keys)
    monkeypatch.setattr(kms, "_provider", P())
    token = crypto_utils.encrypt("secret", tenant_id=7)
    P.keys = ["k-newer", "k-new"]
    assert crypto_utils.decrypt(token, tenant_id=7) == "secret"
    assert crypto_utils.needs_rotation(token)
