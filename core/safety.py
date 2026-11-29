"""Shared privacy helpers: secret redaction for anything that leaves the server
(error messages, logs, LLM prompts) and detection of sensitive columns/values so
raw data is never sampled into embeddings or prompts unnecessarily."""
from __future__ import annotations

import re

_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://)([^/\s:@]*):([^@\s/]*)@")
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s'\"]+")
_PASSWORD_KV_RE = re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)\b\s*[=:]\s*\S+")
_PATH_RE = re.compile(r"(?:[A-Za-z]:\\\\?|/)(?:[\w .\-]+[\\/])+[\w .\-]*\.(?:db|sqlite3?|py|env|log)\b")


def redact_secrets(text: str, extra_secrets: list[str] | None = None, max_len: int = 400) -> str:
    text = str(text or "")
    text = _URL_CRED_RE.sub(r"\1***:***@", text)
    text = _PASSWORD_KV_RE.sub(lambda m: f"{m.group(1)}=***", text)
    text = _PATH_RE.sub("<path>", text)
    for secret in extra_secrets or []:
        if secret and len(secret) >= 3:
            text = text.replace(secret, "***")
    text = " ".join(text.split())
    return text if len(text) <= max_len else text[: max_len - 3] + "..."


def safe_error_for_llm(text: str) -> str:
    text = _URL_RE.sub("<url>", redact_secrets(text, max_len=300))
    return text


_CREDENTIAL_TOKENS = {
    "password", "passwd", "pwd", "pass", "secret", "token", "apikey", "salt", "hash", "otp", "pin",
    "cvv", "cvc", "credential", "credentials", "passphrase", "privatekey",
}
_PII_TOKENS = {
    "email", "mail", "phone", "mobile", "tel", "telephone", "fax", "address", "addr", "street",
    "zip", "zipcode", "postal", "postcode", "ssn", "sin", "passport", "licence", "license",
    "dob", "birth", "birthdate", "birthday", "iban", "swift", "card", "creditcard", "ccnum",
    "latitude", "longitude", "lat", "lng", "lon", "ip", "ipaddress",
}
_REFERENCE_SUFFIXES = {"id", "no", "num", "number", "key", "ref", "fk", "idx"}
# A trailing categorical descriptor makes a PII-looking name a category ABOUT the item, not the item: card_type (CREDIT/DEBIT),
# phone_type, address_status, email_verified_flag. Withholding their values hid the filter a question needs ("active credit cards").
# Such columns are still checked by value (value_looks_sensitive), so a card_type column that really holds card numbers is caught.
_CATEGORY_SUFFIXES = {"type", "typ", "tp", "status", "sts", "stat", "flag", "flg", "ind", "indicator", "category", "cat", "class",
                      "kind", "brand", "network", "scheme", "tier", "level", "lvl", "verified", "valid", "count", "cnt"}
_PERSON_NAME_PREFIX = {"first", "last", "middle", "full", "given", "family", "sur", "maiden", "nick", "contact"}
_PERSON_TABLE_TOKENS = {
    "customer", "client", "user", "employee", "staff", "person", "patient", "member", "student",
    "actor", "contact", "cst", "emp", "usr", "cust", "people", "worker", "author",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?[\d\s().\-]{7,20}$")
_SSN_RE = re.compile(r"^\d{3}-\d{2}-\d{4}$")
_CARD_RE = re.compile(r"^\d{13,19}$")
_IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def split_identifier(name: str) -> list[str]:
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name or "")
    return [t for t in re.split(r"[^A-Za-z0-9]+", name.lower()) if t]


def column_sensitivity_from_name(column: str, table: str = "") -> str | None:
    tokens = split_identifier(column)
    joined = "".join(tokens)
    token_set = set(tokens) | {joined}
    if token_set & _CREDENTIAL_TOKENS:
        return "credential"
    is_reference = bool(tokens) and tokens[-1] in _REFERENCE_SUFFIXES and len(tokens) > 1
    is_category = len(tokens) > 1 and tokens[-1] in _CATEGORY_SUFFIXES and tokens[-1] not in _PII_TOKENS
    if token_set & _PII_TOKENS and not is_reference and not is_category:
        return "pii"
    if "name" in tokens and (set(tokens) & _PERSON_NAME_PREFIX):
        return "pii"
    table_tokens = {t[:-1] if len(t) > 3 and t.endswith("s") else t for t in split_identifier(table)}
    if tokens == ["name"] and (table_tokens & _PERSON_TABLE_TOKENS):
        return "pii"
    return None


def value_looks_sensitive(value) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v:
        return False
    return bool(_EMAIL_RE.match(v) or _SSN_RE.match(v) or _IP_RE.match(v) or
                (_CARD_RE.match(v) and _luhn(v)) or (_PHONE_RE.match(v) and sum(c.isdigit() for c in v) >= 9))


def _luhn(number: str) -> bool:
    total, alt = 0, False
    for ch in reversed(number):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0
