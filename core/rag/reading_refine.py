"""OPT-2 (2026-11-27): a contrastive second reading for tables whose first reading is generic or shared with another table.

The first pass reads each table on its own, so a 7B model names many of them with one generic word ("possibly Account" for a credit
card account AND a deposit account, "possibly Transaction Log" for two different logs, "possibly Action"). A question then cannot tell
those tables apart and the SQL picks the wrong one. This pass shows the model the tables that collide (or one generic table) side by
side with the evidence that separates them: the columns only that table has, the stored codes, what references it and what it
references, and the words this database itself uses in its other readings. It asks for a specific 2-6 word reading per table.

Nothing here depends on a particular database: the selection is computed from the readings themselves, the evidence from the
schema, the profiles and the discovered relationships."""
from __future__ import annotations

import logging
import re
from collections import Counter

from core import llm_engine

log = logging.getLogger(__name__)

# Words that name a shape of record rather than a business entity: a reading made only of these says what kind of row it is,
# not what it is about.
GENERIC = {"account", "accounts", "transaction", "transactions", "record", "records", "log", "logs", "detail", "details", "entry",
           "entries", "header", "headers", "summary", "action", "actions", "location", "information", "info", "data", "item",
           "items", "document", "documents", "case", "cases", "history", "request", "requests", "event", "events", "batch", "file",
           "reference", "code", "codes", "type", "types", "status", "master", "table", "list", "register", "journal", "ledger",
           "line", "lines", "movement", "activity", "entity", "object", "value", "values", "setting", "settings",
           "configuration", "parameter", "parameters", "message", "messages", "transfer", "operation", "operations", "result",
           "results", "application", "applications", "provision", "registration", "invoice", "order", "orders", "user"}
_FILLER = {"possibly", "of", "the", "a", "an", "and", "or", "for", "to", "in", "on", "by", "with", "per", "each", "unclear", "maybe"}

MAX_GROUP = 4
MAX_COLUMNS = 26


def _words(meaning: str) -> list:
    return [w for w in re.findall(r"[a-z]+", str(meaning or "").lower()) if w not in _FILLER]


def _sing(w: str) -> str:
    return w[:-1] if w.endswith("s") and len(w) > 3 and not w.endswith("ss") else w


def _head(meaning: str) -> str | None:
    ws = _words(meaning)
    return _sing(ws[-1]) if ws else None


def is_generic(meaning: str) -> bool:
    """Only shape words ("Transaction Summary", "Action", "Accounting Record"); a single entity word ("Customer") is not generic."""
    ws = _words(meaning)
    return not ws or all(w in GENERIC for w in ws)


def select(readings: dict, every: bool = False) -> list:
    """Groups of tables to read again: short readings that share a head word (each group in one prompt, so the model contrasts
    them), then single tables whose reading is generic. `readings` = {table: meaning}."""
    by_head: dict = {}
    for t, m in readings.items():
        h = _head(m)
        if h:
            by_head.setdefault(h, []).append(t)
    groups, taken = [], set()
    for _h, ts in sorted(by_head.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        # 'Fee Transaction' and 'credit card transaction' share a head word but are already distinct; two short or generic
        # readings with the same head word are not
        ts = sorted(t for t in ts if t not in taken and (len(_words(readings[t])) <= 2 or is_generic(readings[t])))
        if len(ts) < 2:
            continue
        for i in range(0, len(ts), MAX_GROUP):
            chunk = ts[i:i + MAX_GROUP]
            if len(chunk) == 1:
                groups[-1].append(chunk[0])
            else:
                groups.append(chunk)
        taken.update(ts)
    for t in sorted(readings):
        if t not in taken and is_generic(readings[t]):
            groups.append([t])
            taken.add(t)
    if every:
        # every other table is checked too, beside the tables that share its name prefix (CM_*, dsp_*): an abbreviation read in
        # the wrong domain ('MDR' as a medical device registration in a card database) is not generic, only wrong
        rest: dict = {}
        for t in sorted(readings):
            if t not in taken:
                rest.setdefault(re.split(r"[_\W]|(?<=[a-z])(?=[A-Z])", t)[0].lower(), []).append(t)
        loose = []
        for _p, ts in sorted(rest.items()):
            for i in range(0, len(ts), MAX_GROUP):
                chunk = ts[i:i + MAX_GROUP]
                (groups.append(chunk) if len(chunk) > 1 else loose.extend(chunk))
        for i in range(0, len(loose), MAX_GROUP):
            groups.append(loose[i:i + MAX_GROUP])
    return groups


def domain_words(readings: dict, top: int = 14) -> list:
    """The words this database's own readings use most (card, merchant, dispute ...): the domain an abbreviation is read in."""
    c = Counter(_sing(w) for m in readings.values() for w in set(_words(m)) if w not in GENERIC and len(w) > 2)
    return [w for w, n in c.most_common(top) if n >= 2]


def _short(meaning: str) -> str:
    return re.sub(r"(?i)^possibly\s+", "", str(meaning or "")).strip()[:40]


def _evidence(table: str, info: dict, profile: dict | None, columns_sem: dict, reading: dict, refs_out: dict, refs_in: list,
              readings: dict, group_cols: set, name_parts: str) -> str:
    prof_cols = (profile or {}).get("columns", {})
    lines = [f"TABLE {table} (~{info.get('row_count', '?')} rows). First reading: {_short(reading.get('meaning')) or 'none'}"
             + (f". Description: {reading['description']}" if reading.get("description") else "")]
    if name_parts:
        lines.append(f"  name parts (candidate readings only): {name_parts}")
    if refs_in:
        by_col: dict = {}
        for child, col in refs_in:
            by_col.setdefault(col, set()).add(child)
        lines.append("  referenced by: " + "; ".join(
            f"{len(ts)} table(s) through {c} (" + ", ".join(sorted({_short(readings.get(x, '')) for x in ts} - {''})[:4]) + ")"
            for c, ts in sorted(by_col.items(), key=lambda kv: -len(kv[1]))[:4]))
    if refs_out:
        lines.append("  references: " + "; ".join(f"{c} -> {p} ({_short(readings.get(p, ''))})" for c, p in list(refs_out.items())[:6]))
    cols = info["columns"]
    # the columns this table has and the others in its group do not come first: they are what tells the tables apart
    shown = ([c for c in cols if c["name"] not in group_cols] + [c for c in cols if c["name"] in group_cols])[:MAX_COLUMNS]
    bits = []
    for c in shown:
        sem = columns_sem.get(c["name"], {})
        p = prof_cols.get(c["name"], {})
        b = c["name"]
        if sem.get("meaning"):
            b += f" ({str(sem['meaning'])[:40]})"
        tv = p.get("top_values") or []
        if not p.get("sensitive") and tv and len(tv) <= 8 and all(v and len(str(v[0])) <= 16 for v in tv):
            b += " = " + "/".join(str(v[0]) for v in tv[:6])
        bits.append(b)
    lines.append("  columns: " + "; ".join(bits) + (f"; ... {len(cols) - len(shown)} more" if len(cols) > len(shown) else ""))
    return "\n".join(lines)


PROMPT = """You are naming the tables of one relational database. The first reading of each table below may be too generic, the
same as another table's reading (so a user's question cannot tell them apart), or wrong (an abbreviation read in the wrong sense).
Check each reading against its evidence: keep it when the evidence supports it and it is specific; otherwise correct it.

This database's other tables are mostly about: {domain}. Read abbreviations in that sense.

For EACH table give a precise meaning of 2-6 words naming the business entity or event that ONE ROW records, with the qualifier that
distinguishes it from the other tables (the product, party, channel or process it belongs to), using only the evidence shown:
the columns it has, its stored codes, which tables reference it and which tables it references. Tables that record different things
must get different meanings. Do not use generic words alone ("account", "transaction", "record", "details", "log").

Respond with ONLY JSON: {{"tables": [{{"table": "<exact name>", "meaning": "<2-6 words>", "confidence": <0..1>}}]}}

{tables}
"""


def references(schema, relationships: list | None) -> tuple[dict, dict]:
    refs_out: dict = {}
    refs_in: dict = {}
    for t, info in schema.tables.items():
        for fk in info.get("foreign_keys", []):
            refs_out.setdefault(t, {})[fk["column"]] = fk["ref_table"]
            refs_in.setdefault(fk["ref_table"], set()).add((t, fk["column"]))
    for r in relationships or []:
        if not isinstance(r, dict) or r.get("condition") or r.get("category") == "audit":
            continue
        if (r.get("kind") == "verified" or r.get("confidence", 0) >= 0.6) and r["child_column"] not in refs_out.get(r["child_table"], {}):
            refs_out.setdefault(r["child_table"], {})[r["child_column"]] = r["parent_table"]
            refs_in.setdefault(r["parent_table"], set()).add((r["child_table"], r["child_column"]))
    return refs_out, refs_in


def prompts(schema, profiles: dict, merged: dict, relationships: list | None, name_parts=None, every: bool = False) -> list:
    """[(group, prompt)] for the selected tables."""
    readings = {t: (s.get("table") or {}).get("meaning") or "" for t, s in merged.items()}
    groups = select(readings, every)
    refs_out, refs_in = references(schema, relationships)
    domain = ", ".join(domain_words(readings)) or "(not known)"
    out = []
    for g in groups:
        col_sets = [{c["name"] for c in schema.tables[t]["columns"]} for t in g]
        texts = []
        for t, own in zip(g, col_sets):
            others = set().union(*[s for s in col_sets if s is not own]) if len(g) > 1 else set()
            texts.append(_evidence(t, schema.tables[t], profiles.get(t), merged[t].get("columns", {}), merged[t]["table"],
                                   refs_out.get(t, {}), sorted(refs_in.get(t, set())), readings, others,
                                   name_parts(t) if name_parts else ""))
        out.append((g, PROMPT.format(domain=domain, tables="\n\n".join(texts))))
    return out


def refine(schema, profiles: dict, merged: dict, relationships: list | None, *, name_parts=None, progress=None,
           max_completion: int = 400, every: bool = False) -> dict:
    """Second reading for the selected tables; returns {table: new meaning} (the caller adopts it)."""
    work = prompts(schema, profiles, merged, relationships, name_parts, every)
    out: dict = {}
    for i, (g, prompt) in enumerate(work):
        try:
            data = llm_engine.generate_json(prompt, max_tokens=max_completion)
        except Exception as exc:  # noqa: BLE001 - the first reading stays
            log.warning("Reading refinement %d/%d failed: %s", i + 1, len(work), type(exc).__name__)
            data = {}
        for row in (data.get("tables") or []) if isinstance(data, dict) else []:
            if not isinstance(row, dict):
                continue
            t, m = row.get("table"), str(row.get("meaning") or "").strip()
            if t in g and m and 1 <= len(m.split()) <= 8:
                out[t] = m[:80]
        if progress:
            progress(i + 1, len(work))
    return out
