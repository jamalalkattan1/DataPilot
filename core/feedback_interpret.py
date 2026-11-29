"""Interpretation of a correction written in ordinary language, into a PROPOSED company rule with evidence.

Example: "This is incorrect. You included cancelled shipments. Only delivered shipments with status DELIVERED should be counted."
-> values named in the correction are looked up in the company's own database (read-only, core/rag/value_linking.py):
   'DELIVERED' and 'CANCELLED' are values of SHP_HDR.ST_CD -> proposed term: "delivered shipments" = SHP_HDR.ST_CD = 'DELIVERED',
   excluding 'CANCELLED', with that evidence.
Example: "In our database, column ST_CD means Shipment Status Code, not State Code."
-> a column named in the correction exists (SHP_HDR.ST_CD) -> proposed column meaning, with the previous reading it replaces.

Nothing here is treated as true: the result is a proposal (validation 'proposed', source 'user') that an authorised person confirms
or rejects (business rules registry / data dictionary). Values or columns that do not exist in the database are reported as
unsupported - a correction that contradicts the data is flagged, not stored as a fact. Scoped to the tenant and connection."""
from __future__ import annotations

import re

_EXCLUDE = re.compile(r"(?i)\b(exclud\w*|not|without|except|remov\w*|included|shouldn't|never)\b")
# a cue AFTER a value only counts when it is about that value ("X must be excluded"), not a bare "not" that introduces another value
_EXCLUDE_AFTER = re.compile(r"(?i)\b(exclud\w*|remov\w*|(?:should|must|do|does|is|are)(?:\s*n't|\s+not)\s+(?:be\s+)?(?:count\w*|includ\w*)"
                            r"|(?:is|are|was|were)(?:\s*n't|\s+not))\b")   # "PAID installments are not overdue"
_ONLY = re.compile(r"(?i)\b(only|just|exclusively)\b")
_STOP = {"this", "that", "these", "those", "incorrect", "correct", "wrong", "should", "would", "could", "counted", "count", "included",
         "include", "exclude", "excluded", "only", "with", "without", "status", "rows", "records", "from", "into", "have", "were",
         "they", "them", "their", "there", "here", "what", "which", "when", "where", "also", "must", "need", "needs", "please", "answer",
         "result", "results", "query", "number", "total", "column", "field", "means", "mean", "database", "table", "value", "values",
         "using", "used", "instead", "rather", "than", "every", "each", "some", "more", "less", "about", "because"}
_COLUMN_MEANS = re.compile(r"(?i)\b(?:column|field)\s+([A-Za-z_][\w]*)\s+(?:means|is|represents|stands for|holds)\s+(?:the\s+)?([^,.;]+?)"
                           r"(?:,?\s+not\s+(?:the\s+)?([^,.;]+))?(?:[.;]|$)")


def _sentence_verdict(sentence: str, value: str) -> str | None:
    """'keep' / 'drop' / None for one sentence: the nearest cue before the value decides ("only X" keeps, "not X" / "you included
    X" / "exclude X" drops); without one, a cue after it ("X must be excluded", "X are not overdue")."""
    i = sentence.lower().find(value.lower())
    if i < 0:
        return None
    before = [(m.start(), "drop") for m in _EXCLUDE.finditer(sentence[:i])] + [(m.start(), "keep") for m in _ONLY.finditer(sentence[:i])]
    if before:
        if re.search(r"(?i)\b(?:is|are|was|were)\s+not\s*$", sentence[:i]):
            return None   # "CANCELLED shipments are not DELIVERED": the value after the copula is the concept, not what is excluded
        return max(before)[1]
    after = sentence[i + len(value):]
    return "drop" if _EXCLUDE_AFTER.search(after) and not _ONLY.search(after) else None


def _excluded(text: str, value: str) -> bool:
    """Whether the correction says rows with this value must NOT count, judged over EVERY sentence that mentions it
    ("Paid installments are not overdue. Exclude installments that are PAID." -> drop): an explicit "only X" wins, otherwise any
    exclusion cue drops it."""
    verdicts = [v for s in re.split(r"(?<=[.;!?])\s+", text) for v in [_sentence_verdict(s, value)] if v]
    if "keep" in verdicts and any(_ONLY.search(s) and value.lower() in s.lower() for s in re.split(r"(?<=[.;!?])\s+", text)):
        return False
    return "drop" in verdicts


def _sql_tables(sql: str) -> set:
    try:
        import sqlglot
        from sqlglot import exp
        return {t.name.lower() for t in sqlglot.parse_one(sql or "SELECT 1").find_all(exp.Table)}
    except Exception:  # noqa: BLE001 - no SQL / unparsable: no table preference
        return set()


def _owner_order(owners: list, words: list, sql_tables: set) -> list:
    """Tables that have the named column, best first: a table the answer's SQL used, then the table whose name matches the
    words of the stated meaning ('the transaction status' -> txn_mst / tx_t rather than acct_mst), abbreviation-aware."""
    from core.rag import abbrev, lexicon
    listed = abbrev.listed()
    ws = {lexicon.singularize(w) for w in words}

    def affinity(table):
        score = 0.0
        for tok in abbrev.name_tokens(table):
            for w in ws:
                if tok == w or w in (listed.get(tok) or {}):
                    score += 1.0
                elif len(tok) >= 3 and abbrev.ortho(tok, w) >= 0.6:
                    score += 0.6
        return score
    return sorted(owners, key=lambda t: (t.lower() not in sql_tables, -affinity(t), owners.index(t)))


def interpret(comment: str, question: str, sql: str, schema, engine, visible_columns: set | None = None) -> dict:
    """{'kind': 'term' | 'column_meaning' | 'unsupported', 'name', 'definition', 'tables', 'evidence': [...], 'confidence', ...}"""
    from core.rag import value_linking
    text = " ".join((comment or "").split())
    if not text:
        return {"kind": "unsupported", "reason": "empty correction"}
    m = _COLUMN_MEANS.search(text)
    if m:
        col, meaning, not_meaning = m.group(1), m.group(2).strip(), (m.group(3) or "").strip()
        owners = [t for t, info in schema.tables.items() for c in info.get("columns", []) if c["name"].lower() == col.lower()]
        if not owners:
            return {"kind": "unsupported", "reason": f"column {col} does not exist in this database", "evidence": []}
        owners = _owner_order(owners, re.findall(r"[a-z]{3,}", meaning.lower()), _sql_tables(sql))
        return {"kind": "column_meaning", "name": f"{owners[0]}.{col}", "definition": meaning, "replaces": not_meaning or None,
                "tables": owners[:3], "confidence": 0.9 if len(owners) == 1 else 0.6,
                "evidence": [f"column {col} exists in {', '.join(owners[:3])}"] +
                            ([f"{owners[0]} matches the stated meaning best"] if len(owners) > 1 else [])}
    # values named in the correction (status codes, categories): find where they live in the company's data
    upper_tokens = [w for w in re.findall(r"\b[A-Z][A-Z_]{1,}\b", text) if w not in {"SQL", "AND", "OR", "NOT", "NO", "OK", "ID"}]
    quoted = re.findall(r"'([^']{2,40})'|\"([^\"]{2,40})\"", text)
    content = [w for w in re.findall(r"\b[a-z][a-z_]{3,}\b", text.lower()) if w not in _STOP]
    probes: list[str] = []
    for w in [a or b for a, b in quoted] + upper_tokens + content:
        if w.lower() not in {p.lower() for p in probes}:
            probes.append(w)
    hits = []
    for i in range(0, len(probes[:24]), 8):  # value_linking takes up to 8 candidates per call
        chunk = " ".join(f"'{w}'" for w in probes[i:i + 8])
        hits += value_linking.link_values(engine, schema, chunk, budget_s=1.0, visible_columns=visible_columns)
    sql_tables = _sql_tables(sql)
    relevant = [h for h in hits if h["table"].lower() in sql_tables] or hits
    if not relevant:
        return {"kind": "unsupported", "reason": "the correction names no value or column found in this database; please state the "
                "business rule (for example which status counts)", "evidence": []}
    keep, drop = [], []
    for h in relevant:
        (drop if _excluded(text, h["value"]) else keep).append(h)
    col = (keep or drop)[0]
    same_col = [h for h in keep + drop if h["table"] == col["table"] and h["column"] == col["column"]]
    inc = sorted({h["value"].upper() for h in same_col if h in keep})
    exc = sorted({h["value"].upper() for h in same_col if h in drop})
    parts = []
    if inc:
        parts.append(f"{col['table']}.{col['column']} IN ({', '.join(repr(v) for v in inc)})")
    if exc:
        parts.append(f"{col['table']}.{col['column']} NOT IN ({', '.join(repr(v) for v in exc)})")
    subject = (question or "").strip().rstrip("?")[:120]
    return {"kind": "term", "name": f"correction: {subject}" if subject else "correction", "tables": [col["table"]],
            "definition": f"{text} -> rows count only when " + " AND ".join(parts),
            "include_values": inc, "exclude_values": exc, "column": f"{col['table']}.{col['column']}",
            "confidence": 0.85 if inc else 0.6,
            "evidence": [f"'{h['value']}' is a value of {h['table']}.{h['column']}" for h in same_col]}


def propose(rules, tenant, connection_key: str, interpretation: dict, user_id: int | None) -> dict | None:
    """Stores an interpreted correction as a PROPOSED rule (never validated here)."""
    if interpretation.get("kind") not in ("term", "column_meaning"):
        return None
    definition = interpretation["definition"] + (f" (not: {interpretation['replaces']})" if interpretation.get("replaces") else "")
    return rules.upsert(tenant, connection_key, interpretation["name"], definition, interpretation.get("tables") or [], user_id,
                        kind="term", source="user", validation="proposed", confidence=float(interpretation.get("confidence") or 0.5),
                        evidence="; ".join(interpretation.get("evidence") or []))
