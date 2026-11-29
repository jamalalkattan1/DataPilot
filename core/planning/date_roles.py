"""Date-role evidence from the data (DATAPILOT-own; research: internal research notes (not published)).

Which date column records the event a question names ("delivered", "paid", "created", "updated" ...) is decided from the
DATABASE, with column names as one signal only:

1. Event classes (domain-neutral): a question word, a column-name token and a status VALUE are each mapped to an event
   class (creation, modification, payment, shipment, delivery, cancellation, resolution, closure, due, activation, expiry,
   approval, refund). No company-specific mapping; only general English event vocabulary.
2. Status links (strongest evidence): a date column that is filled for (almost) exactly the rows whose status-like column has
   certain values is linked to those values - "delivered_on is set iff status = DELIVERED". Status values are data, not names.
   A question's event selects the linked column whose value set contains a value of that event and is the most specific
   (smallest) such set: shipped -> {SHIPPED, DELIVERED}, delivered -> {DELIVERED}.
3. Temporal order: a column that is always present and never later than the table's other date columns is the creation
   event; always present and never earlier is the last modification. Read with one bounded, read-only query.
Everything is read with bounded read-only queries and cached per table and schema fingerprint.
"""
from __future__ import annotations

import re
import threading

EVENT_CLASSES = {
    "creation": {"create", "created", "creation", "place", "placed", "register", "registered", "registration", "opened",
                 "opening", "issue", "issued", "submit", "submitted", "enter", "entered", "booked", "signup", "signed",
                 "joined", "raised", "logged"},
    "modification": {"update", "updated", "modify", "modified", "modification", "change", "changed", "edit", "edited"},
    "payment": {"pay", "paid", "payment", "settle", "settled", "settlement"},
    "shipment": {"ship", "shipped", "shipping", "shipment", "dispatch", "dispatched", "sent"},
    "delivery": {"deliver", "delivered", "delivery", "arrive", "arrived", "received"},
    "cancellation": {"cancel", "cancelled", "canceled", "cancellation", "void", "voided", "aborted"},
    "resolution": {"resolve", "resolved", "resolution", "fixed", "solved"},
    "closure": {"close", "closed", "closure", "complete", "completed", "finished"},
    "due": {"due", "deadline"},
    "activation": {"activate", "activated", "activation", "active"},
    "expiry": {"expire", "expired", "expiry", "expiration", "lapse", "lapsed", "terminated", "termination"},
    "approval": {"approve", "approved", "approval", "accepted", "rejected"},
    "refund": {"refund", "refunded"},
}
# question words that name a STATE, not an event (open tickets, active members): never a cue from the question itself
_STATE_ONLY_IN_QUESTION = {"active", "complete", "close", "open"}
_WORD = re.compile(r"[a-z]+")
_lock = threading.Lock()
_cache: dict = {}


def _word_class(word: str) -> str | None:
    w = word.lower()
    for cls, words in EVENT_CLASSES.items():
        if w in words:
            return cls
    for cls, words in EVENT_CLASSES.items():     # prefix forms for longer words: "registrations", "shipments", "deliveries"
        if len(w) >= 5 and any(len(x) >= 5 and (w.startswith(x) or x.startswith(w)) for x in words):
            return cls
    return None


_IRREGULAR_EVENT_FORMS = {"paid", "sent", "due"}


def question_classes(question: str) -> list[str]:
    """Event classes the question names as an EVENT: past forms ("delivered", "were placed"), irregular forms (paid, sent,
    due) and "<word> date" phrases. Plain nouns ("shipments", "payments", "orders") name entities, not the event date."""
    q = (question or "").lower()
    words = _WORD.findall(q)
    cues = [w for w in words if w not in _STATE_ONLY_IN_QUESTION and (w.endswith("ed") or w in _IRREGULAR_EVENT_FORMS)
            and w in set().union(*EVENT_CLASSES.values())]
    cues += [x for x in re.findall(r"\b([a-z]+)\s+(?:date|day|time)\b", q)]
    out = []
    for w in cues:
        c = _word_class(w)
        if c and c not in out:
            out.append(c)
    return out


def name_classes(column: str) -> set[str]:
    from core.planning import date_scope
    exp = date_scope._lexicon_expansions()
    out = set()
    for tok in date_scope._name_words(column, exp):
        if len(tok) >= 3:
            c = _word_class(tok)
            if c:
                out.add(c)
    return out


def value_classes(value) -> set[str]:
    out = set()
    for w in _WORD.findall(str(value or "").lower()):
        c = _word_class(w)
        if c:
            out.add(c)
    return out


def _status_columns(info: dict, profiles: dict, exclude: set) -> list[str]:
    out = []
    for c in info.get("columns", []):
        p = (profiles or {}).get(c["name"]) or {}
        if c["name"].lower() in exclude or p.get("family") != "text":
            continue
        if 2 <= (p.get("distinct") or 0) <= 20 and (p.get("null_fraction") or 0) < 0.5:
            out.append(c["name"])
    return out


def table_evidence(engine, schema, table: str, candidates: list[str], profiles: dict, comparable: set) -> dict:
    """{column: {"status_col", "values" (frozenset), "always", "earliest", "latest"}} for the candidate date columns."""
    key = (id(engine), table, getattr(schema, "table_fingerprints", {}).get(table, ""), tuple(candidates))
    with _lock:
        if key in _cache:
            return _cache[key]
    from sqlalchemy import text
    from core import db_connector
    info = schema.tables.get(table) or next((v for k, v in schema.tables.items() if k.lower() == table.lower()), {})
    real = {c["name"].lower(): c["name"] for c in info.get("columns", [])}
    tprof = (profiles or {}).get(table) or (profiles or {}).get(real.get(table.lower(), table)) or {}
    cands = [real.get(c.lower(), c) for c in candidates if c.lower() in real]
    q = lambda n: db_connector.quote_ident(engine, n)  # noqa: E731
    tq = q(next((k for k in schema.tables if k.lower() == table.lower()), table))
    out = {c.lower(): {"status_col": None, "values": frozenset(), "always": (tprof.get(c) or {}).get("null_fraction", 1) <= 0.02,
                       "earliest": False, "latest": False, "outcome": False, "intermediate": False, "scheduled": False}
           for c in cands}
    try:
        with db_connector.read_only_connection(engine, 8) as conn:
            for sc in _status_columns(info, tprof, {c.lower() for c in cands}):
                rows = conn.execute(text(f"SELECT {q(sc)}, COUNT(*), " + ", ".join(f"COUNT({q(c)})" for c in cands)
                                         + f" FROM {tq} GROUP BY {q(sc)}")).fetchall()
                total = sum(r[1] for r in rows)
                for i, c in enumerate(cands):
                    filled = {r[0]: r[2 + i] / r[1] for r in rows if r[1] and r[0] is not None}
                    linked = frozenset(str(v) for v, f in filled.items() if f >= 0.9)
                    rest_ok = all(f <= 0.1 for v, f in filled.items() if str(v) not in linked)
                    if linked and rest_ok and len(linked) < len(filled) and total >= 20:
                        prev = out[c.lower()]
                        if prev["status_col"] is None or len(linked) < len(prev["values"]):
                            prev["status_col"], prev["values"] = sc, linked
            comp = [c for c in cands if c.lower() in comparable]
            if len(comp) >= 2:
                parts = []
                for a in comp:
                    for b in comp:
                        if a != b:
                            parts.append(f"SUM(CASE WHEN {q(a)} IS NOT NULL AND {q(b)} IS NOT NULL THEN 1 ELSE 0 END)")
                            parts.append(f"SUM(CASE WHEN {q(a)} <= {q(b)} THEN 1 ELSE 0 END)")
                vals = conn.execute(text(f"SELECT {', '.join(parts)} FROM {tq}")).fetchone()
                i, before = 0, {}
                for a in comp:
                    for b in comp:
                        if a != b:
                            both, le = int(vals[i] or 0), int(vals[i + 1] or 0)
                            before[(a, b)] = (le / both) if both else None
                            i += 2
                for a in comp:
                    others = [b for b in comp if b != a]
                    ratios = [before[(a, b)] for b in others if before[(a, b)] is not None]
                    if out[a.lower()]["always"] and ratios and len(ratios) == len(others):
                        out[a.lower()]["earliest"] = all(r >= 0.98 for r in ratios)
                        out[a.lower()]["latest"] = all((before[(b, a)] or 0) >= 0.98 for b in others)
                _lifecycle(conn, q, tq, comp, before, out)
    except Exception:  # noqa: BLE001 - no data evidence; the caller falls back to the other evidence
        pass
    with _lock:
        _cache[key] = out
    return out


# Lifecycle order (messy2, 2026-11-14): name-free evidence from how the dates of one row relate to each other.
#   outcome      filled only for some rows; where filled, never earlier than every always-present date (delivered, closed,
#                terminated, resolved ...: the event has not happened yet for the empty rows)
#   intermediate always present, neither first nor last: between creation and an outcome (shipped between created and
#                delivered)
#   scheduled    always present, after the creation date at a FIXED offset from it (a due date: issue + 30 days)
OUTCOME_CLASSES = {"delivery", "closure", "expiry", "resolution", "cancellation", "refund", "approval"}


def _lifecycle(conn, q, tq, comp: list, before: dict, out: dict) -> None:
    from sqlalchemy import text
    always = [c for c in comp if out[c.lower()]["always"]]
    optional = [c for c in comp if not out[c.lower()]["always"]]
    for a in optional:
        if always and all((before.get((b, a)) or 0) >= 0.98 for b in always):
            out[a.lower()]["outcome"] = True
    if optional and any(out[c.lower()]["outcome"] for c in optional):
        for a in always:
            e = out[a.lower()]
            later_than_some = any((before.get((b, a)) or 0) >= 0.98 for b in always if b != a)
            if not e["earliest"] and later_than_some:
                e["intermediate"] = True
    first = [c for c in always if out[c.lower()]["earliest"]]
    if len(first) == 1:
        for b in always:
            if b == first[0] or (before.get((first[0], b)) or 0) < 0.98:
                continue
            try:  # SQLite date arithmetic; other engines simply get no scheduled evidence here
                lo, hi = conn.execute(text(f"SELECT MIN(julianday({q(b)}) - julianday({q(first[0])})), "
                                           f"MAX(julianday({q(b)}) - julianday({q(first[0])})) FROM {tq}")).fetchone()
            except Exception:  # noqa: BLE001
                return
            if lo is not None and hi is not None and hi - lo < 0.01 and lo > 0:
                out[b.lower()]["scheduled"] = True


def data_role(cls: str, ev: dict) -> tuple[str | None, str]:
    """(column, reason) the data establishes for an event class, or (None, why not)."""
    linked = [(c, e) for c, e in ev.items() if e["values"] and any(cls in value_classes(v) for v in e["values"])]
    if linked:
        best = min(len(e["values"]) for _c, e in linked)
        top = [(c, e) for c, e in linked if len(e["values"]) == best]
        if len(top) == 1:
            c, e = top[0]
            return c, (f"data evidence: {c} is filled exactly for rows with {e['status_col']} in "
                       f"{sorted(e['values'])}")
        return None, "several date columns are linked to this event in the data"
    if cls == "creation":
        top = [c for c, e in ev.items() if e["earliest"]]
        if len(top) == 1:
            return top[0], f"data evidence: {top[0]} is always present and never later than the other dates"
    if cls == "modification":
        top = [c for c, e in ev.items() if e["latest"] and not e.get("scheduled")]
        if len(top) == 1:
            return top[0], f"data evidence: {top[0]} is always present and never earlier than the other dates"
    if cls in OUTCOME_CLASSES:
        top = [c for c, e in ev.items() if e.get("outcome")]
        if len(top) == 1:
            return top[0], (f"data evidence: {top[0]} is filled only for some rows and never earlier than the other dates "
                            "(an outcome that has not happened yet for the empty rows)")
    if cls == "shipment":
        top = [c for c, e in ev.items() if e.get("intermediate")]
        if len(top) == 1:
            return top[0], f"data evidence: {top[0]} lies between the creation date and the outcome date in every row"
    if cls == "due":
        top = [c for c, e in ev.items() if e.get("scheduled")]
        if len(top) == 1:
            return top[0], f"data evidence: {top[0]} is always a fixed number of days after the creation date (a scheduled date)"
    return None, "no data evidence"


def observed_class(e: dict) -> str | None:
    """The event class the data shows for one column (to distrust a column name that says otherwise)."""
    vc = set().union(*(value_classes(v) for v in e["values"])) if e["values"] else set()
    if e["values"] and len(vc) >= 1:
        return "status:" + ",".join(sorted(vc))
    if e.get("scheduled"):
        return "scheduled"
    if e["earliest"]:
        return "creation"
    if e["latest"]:
        return "modification"
    return None


def clear_cache() -> None:
    with _lock:
        _cache.clear()
