"""Value-format recognition and identifier normalisation used by profiling and relationship discovery.
Everything here works on observed values only; nothing is specific to a database."""
from __future__ import annotations

import re
from datetime import date

_ISO_DT = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DMY = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
_YMD_SLASH = re.compile(r"^(\d{4})/(\d{2})/(\d{2})")
_AMOUNT = re.compile(r"^\s*[$€£]?\s*(?:[A-Za-z]{2,3}\s)?-?\d{1,3}(?:,\d{3})*(?:\.\d+)?\s*$|^\s*[$€£]?\s*(?:[A-Za-z]{2,3}\s)?-?\d+(?:\.\d+)?\s*$")
_ID_TEXT = re.compile(r"^(?:[A-Za-z]{1,3}[-_ ])?\d+$")
_BLANKISH = {"", "n/a", "na", "null", "none", "-", "0000-00-00"}
FLAG_TRUE = {"1", "y", "t", "true", "yes"}
FLAG_FALSE = {"0", "n", "f", "false", "no", ""}
MIN_YEAR, MAX_YEAR = 1990, 2035


def parse_date_any(value) -> date | None:
    if value is None:
        return None
    s = str(value).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T].*)?$", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = _DMY.match(s)
        if m:
            d, mo, y = map(int, m.groups())
        else:
            m = _YMD_SLASH.match(s)
            if not m:
                return None
            y, mo, d = map(int, m.groups())
    try:
        out = date(y, mo, d)
    except ValueError:
        return None
    return out if MIN_YEAR <= y <= MAX_YEAR else None


def parse_amount_text(value) -> float | None:
    cleaned = re.sub(r"[^0-9.\-]", "", str(value))
    try:
        return float(cleaned)
    except ValueError:
        return None


def _dateish(s: str) -> bool:
    return bool(_ISO_DT.match(s) or _ISO.match(s) or _DMY.match(s) or _YMD_SLASH.match(s))


def classify_text(strs: list[str]) -> dict:
    """Returns {"kind": ..., "stats": {...}} for a list of non-null strings."""
    distinct = {s.strip().lower() for s in strs}
    if 2 <= len(distinct) <= 10 and distinct <= (FLAG_TRUE | FLAG_FALSE) and (distinct & FLAG_TRUE) and (distinct & FLAG_FALSE):
        return {"kind": "flag", "stats": {}}
    sample = [s for s in strs[:400] if s.strip().lower() not in _BLANKISH or _dateish(s)]
    n = len(sample)
    if n >= 3:
        dates = sum(1 for s in sample if _dateish(s.strip()))
        if dates / n >= 0.9:
            parsed = [d for d in (parse_date_any(s) for s in strs) if d]
            stats = {"formats": sorted({("iso_dt" if _ISO_DT.match(s.strip()) else "iso" if _ISO.match(s.strip()) else "dmy" if _DMY.match(s.strip())
                                          else "ymd_slash") for s in sample if _dateish(s.strip())})}
            if parsed:
                stats["min"], stats["max"] = min(parsed).isoformat(), max(parsed).isoformat()
            with_time = sum(1 for s in sample if _ISO_DT.match(s.strip()))
            return {"kind": "datetime_text" if with_time / n >= 0.3 else "date_text", "stats": stats}
        amounts = [s for s in sample if _AMOUNT.match(s)]
        if len(amounts) / n >= 0.9:
            decorated = sum(1 for s in amounts if re.search(r"[.,$€£A-Za-z]", s))
            nums = [x for x in (parse_amount_text(s) for s in amounts) if x is not None]
            if decorated / len(amounts) >= 0.3 and nums:
                return {"kind": "amount_text", "stats": {"min": min(nums), "max": max(nums), "avg": round(sum(nums) / len(nums), 4)}}
            ids = [s for s in amounts if _ID_TEXT.match(s)]
            if len(ids) / n >= 0.9:
                prefixed = sum(1 for s in ids if re.search(r"[A-Za-z]", s) or re.match(r"^\s*0\d", s))
                return {"kind": "id_text" if prefixed / len(ids) >= 0.1 else "numeric_text", "stats": {}}
        ids = [s for s in sample if _ID_TEXT.match(s.strip())]
        if len(ids) / n >= 0.9:
            return {"kind": "id_text", "stats": {}}
    return {"kind": "text", "stats": {}}


def norm_key(value) -> str | None:
    """Canonical form used to compare identifiers stored in different formats ('C-000123', '000123', 123, ' 123 ')."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    s = str(value).strip().casefold()
    if not s:
        return None
    m = re.fullmatch(r"(?:[a-z]{1,3}[-_ ])?0*(\d+)", s)
    if m:
        return m.group(1)
    return re.sub(r"\s+", " ", s)


def key_digest(value) -> str | None:
    """Keyed digest of the normalised key, so that relationships can be inferred on sensitive identifiers (phone numbers, IMSI,
    national ids) without storing their values. HMAC with the application secret: not reversible by dictionary attack without it."""
    import hashlib
    import hmac
    k = norm_key(value)
    if k is None:
        return None
    from config import Config
    secret = (Config.SECRET_KEY + ":key-digest").encode()
    return hmac.new(secret, k.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
