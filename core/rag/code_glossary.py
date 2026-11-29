"""OPT-5 (2026-11-27): a reading of the stored codes of coded columns, made once while indexing.

A status or type column stores short codes (DCL / WDN / APR, ACTV / FRZN / CHGOFF, T / L / A). The SQL prompt shows the codes, but
while writing a query among a dozen tables the 7B model often picks the wrong one ('WDN' for "declined", 'L' for "left the bank").
Asked separately, with only the column, its table and the whole code list in view, the same model reads such codes far more
reliably. The reading is shown beside each code in the context ("DCL (declined)") and is marked as a reading, not a fact; the
stored code is always what the SQL uses.

Generic: the columns are chosen from their value profiles (short code lists that are not flags, numbers, currencies or plain words),
never from names of a particular database."""
from __future__ import annotations

import logging
import re

from core import llm_engine

log = logging.getLogger(__name__)

MAX_VALUES_PER_PROMPT = 60
MAX_CODES = 12


def _codes(profile_col: dict | None) -> list:
    tv = [str(v[0]) for v in ((profile_col or {}).get("top_values") or []) if v and v[0] is not None]
    return tv


def is_coded(values: list, column_sem: dict | None = None) -> bool:
    """A short list of short codes worth reading: not a yes/no flag, not numbers, not a currency, not already plain words."""
    from core.rag import abbrev
    if not (2 <= len(values) <= MAX_CODES) or any(len(v) > 12 for v in values):
        return False
    if all(re.fullmatch(r"[-+]?\d+(\.\d+)?", v) for v in values):
        return False
    if {v.upper() for v in values} <= {"Y", "N", "0", "1", "T", "F", "YES", "NO", "TRUE", "FALSE"}:
        return False
    if str((column_sem or {}).get("fin_type", "")).startswith("currency"):
        return False
    if all(_plain(v, abbrev) for v in values):
        return False
    return True


def _plain(v: str, abbrev) -> bool:
    """Written-out text ('ANNUAL FEE', 'Travel', 'Migrated_record'), not a code."""
    if re.search(r"[\s_]", v.strip()) and len(v) > 5:
        return True
    if len(v) >= 4 and v[0].isupper() and v[1:].islower():
        return True
    return len(v) > 3 and abbrev.is_known_word(v.lower())


def candidates(schema, profiles: dict, merged: dict, tables: list) -> dict:
    out: dict = {}
    for t in tables:
        prof = ((profiles.get(t) or {}).get("columns") or {})
        cols = (merged.get(t) or {}).get("columns", {})
        for c in schema.tables[t]["columns"]:
            p = prof.get(c["name"]) or {}
            if p.get("sensitive"):
                continue
            vals = _codes(p)
            if is_coded(vals, cols.get(c["name"])):
                out.setdefault(t, []).append((c["name"], vals))
    return out


PROMPT = """Below are coded columns of tables in one database (mostly about: {domain}). For each stored code give its likely meaning
in 1-3 words, judging from the column's meaning, the table's meaning and the other codes in the same list. Write "?" for a code
you cannot read.

Respond with ONLY JSON: {{"<TABLE>.<COLUMN>": {{"<code>": "<meaning>", ...}}, ...}}

{columns}
"""


def _strip(m: str) -> str:
    return re.sub(r"(?i)^possibly\s+", "", str(m or "")).strip()


def prompts(schema, profiles: dict, merged: dict, tables: list, domain: str) -> list:
    cands = candidates(schema, profiles, merged, tables)
    batches, cur, n = [], [], 0
    for t in tables:
        if t not in cands:
            continue
        tm = _strip((merged.get(t) or {}).get("table", {}).get("meaning")) or t
        cols = (merged.get(t) or {}).get("columns", {})
        lines = [f"TABLE {t} ({tm}):"]
        size = 0
        for c, vals in cands[t]:
            cm = str((cols.get(c) or {}).get("meaning") or "")[:40]
            lines.append(f"  {t}.{c}" + (f" ({cm})" if cm else "") + ": " + ", ".join(vals))
            size += len(vals)
        if cur and n + size > MAX_VALUES_PER_PROMPT:
            batches.append(cur)
            cur, n = [], 0
        cur.append((t, "\n".join(lines), {c: vals for c, vals in cands[t]}))
        n += size
    if cur:
        batches.append(cur)
    return [(b, PROMPT.format(domain=domain or "(not known)", columns="\n".join(x[1] for x in b))) for b in batches]


def read_codes(schema, profiles: dict, merged: dict, tables: list, domain: str, progress=None) -> dict:
    """{table: {column: {code: meaning}}} for the coded columns of `tables`."""
    work = prompts(schema, profiles, merged, tables, domain)
    out: dict = {}
    for i, (batch, prompt) in enumerate(work):
        try:
            data = llm_engine.generate_json(prompt, max_tokens=900)
        except Exception as exc:  # noqa: BLE001 - the codes are shown without a reading
            log.warning("Code reading %d/%d failed: %s", i + 1, len(work), type(exc).__name__)
            data = {}
        allowed = {f"{t}.{c}".lower(): (t, c, set(vals)) for t, _txt, cols in batch for c, vals in cols.items()}
        for key, m in (data.items() if isinstance(data, dict) else []):
            hit = allowed.get(str(key).lower())
            if hit is None or not isinstance(m, dict):
                continue
            t, c, vals = hit
            good = {}
            for code, meaning in m.items():
                meaning = str(meaning or "").strip()
                if str(code) in vals and meaning and meaning != "?" and len(meaning.split()) <= 4 and meaning.lower() != str(code).lower():
                    good[str(code)] = meaning[:30]
            if good:
                out.setdefault(t, {})[c] = good
        if progress:
            progress(i + 1, len(work))
    return out
