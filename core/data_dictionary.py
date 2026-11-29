"""Data dictionary: the reviewable view of what DataPilot inferred about a connected database, and the path by which people correct
and confirm it.

* Every table and column is listed with its automatic interpretation, a review state (confirmed / confident / possible / ambiguous /
  unknown), the confidence, the evidence and the alternatives considered. Manual metadata is optional: nothing has to be entered for
  the database to work.
* Confirming or correcting a meaning, or confirming / rejecting a discovered relationship, is a proposal handled by the approval
  service (core/approvals.py): it gets a real approval state, a scope, the proposer, the approver, timestamps and the automatic reading
  it replaced. Personal, normal-impact items are approved at once; shared or financially relevant items wait for an independent
  approver (maker-checker).
* Approved meanings are stored in the learning memory (persistent, versioned) and are applied to the semantic index as user-confirmed
  semantics, so they survive restarts and re-indexing and influence retrieval. Each is checked against the live schema before use:
  a confirmation for a table or column that no longer exists is ignored and reported as stale."""
from __future__ import annotations

import hashlib
import json

from core import approvals, feedback

NOTE_KINDS = ("table_note", "column_note")
REL_KINDS = ("relationship_confirm", "relationship_reject")
CONFIRMED_CONFIDENCE = 1.0
REVIEW_STATES = ("confirmed", "confident", "possible", "ambiguous", "unknown")


def object_key(table: str, column: str | None = None) -> str:
    return f"column:{table}.{column}" if column else f"table:{table}"


def parse_object(key: str) -> tuple[str, str, str | None]:
    kind, _, name = (key or "").partition(":")
    if kind == "table":
        return kind, name, None
    if kind == "column":
        table, _, column = name.rpartition(".")
        return kind, table, column
    raise ValueError("object must be 'table:<name>' or 'column:<table>.<column>'")


def exists_in_schema(key: str, schema) -> bool:
    try:
        kind, table, column = parse_object(key)
    except ValueError:
        return False
    info = schema.tables.get(table) if schema is not None else None
    if info is None:
        return False
    return kind == "table" or column in {c["name"] for c in info["columns"]}


def relationship_in_schema(p: dict, schema) -> bool:
    if schema is None:
        return False
    for t, c in ((p.get("child_table"), p.get("child_column")), (p.get("parent_table"), p.get("parent_column"))):
        info = schema.tables.get(t or "")
        if info is None or c not in {x["name"] for x in info["columns"]}:
            return False
    return True


def confirmations(scopes: list, schema=None) -> dict:
    """Approved meanings visible to a user, by object key; narrower scopes win (the user's own over team/database/tenant/platform).
    Each value: {text, scope, memory_id, version, approval_id, maker, approver, confirmed_at, confidence, action, auto_meaning, stale}."""
    store = feedback.get_store()
    out: dict = {}
    for owner, key, label in scopes:
        if not key:
            continue
        for kind in NOTE_KINDS:
            for m in store.list_memory(owner, key, kind=kind):
                obj = m["subject"]
                p = m["payload"] or {}
                if not p.get("dictionary") or obj in out:
                    continue
                prov = m.get("provenance") or {}
                out[obj] = {"text": p.get("text", ""), "scope": prov.get("scope", label), "memory_id": m["id"], "version": m["version"],
                            "approval_id": prov.get("approval_id"), "maker": prov.get("maker"), "approver": prov.get("approver"),
                            "confirmed_at": m.get("updated_at") or m.get("created_at"), "confidence": CONFIRMED_CONFIDENCE,
                            "action": p.get("action"), "auto_meaning": p.get("auto_meaning"),
                            "stale": schema is not None and not exists_in_schema(obj, schema)}
    return out


def fingerprint(conf: dict) -> str:
    live = sorted((k, v["text"], v["version"]) for k, v in conf.items() if not v.get("stale"))
    return hashlib.sha256(json.dumps(live).encode()).hexdigest()[:16] if live else ""


def apply_to_states(states: dict, conf: dict, schema) -> int:
    """Overrides the inferred semantics with approved meanings (in place); returns how many were applied."""
    n = 0
    for obj, c in conf.items():
        if c.get("stale") or not exists_in_schema(obj, schema) or not c.get("text"):
            continue
        kind, table, column = parse_object(obj)
        st = states.get(table)
        if not st:
            continue
        sem = st["semantics"]
        provenance = f"confirmed by a user ({c['scope']} scope, approval {c.get('approval_id')}, {c.get('confirmed_at')})"
        if kind == "table":
            old = sem["table"]
            sem["table"] = {**old, "meaning": c["text"], "description": c["text"], "confidence": CONFIRMED_CONFIDENCE, "uncertain": False,
                            "source": "user_confirmed", "state": "confirmed", "auto_meaning": old.get("meaning"),
                            "evidence": [provenance] + list(old.get("evidence") or [])[:3]}
        else:
            old = sem["columns"].get(column, {"role": "unknown", "evidence": []})
            sem["columns"][column] = {**old, "meaning": c["text"], "confidence": CONFIRMED_CONFIDENCE, "uncertain": False,
                                      "source": "user_confirmed", "auto_meaning": old.get("meaning"),
                                      "evidence": [provenance] + list(old.get("evidence") or [])[:2]}
        n += 1
    return n


def review_state(sem: dict) -> str:
    if sem.get("source") in ("user_confirmed", "verified"):
        return "confirmed"
    meaning = (sem.get("meaning") or "").lower()
    if not meaning or meaning.startswith("unclear") and "could be" not in meaning:
        return "unknown"
    if meaning.startswith("unclear") or sem.get("conflict"):
        return "ambiguous"
    if sem.get("uncertain") or meaning.startswith("possibly") or float(sem.get("confidence") or 0) < 0.5:
        return "possible"
    return "confident"


def relationship_decisions(scopes: list, schema) -> dict:
    """Approved relationship confirmations / rejections visible to the user, keyed by (child_table, child_column, parent_table,
    parent_column); only those whose columns still exist."""
    store = feedback.get_store()
    out: dict = {}
    for owner, key, label in scopes:
        if not key:
            continue
        for m in store.list_memory(owner, key):
            if m["kind"] not in REL_KINDS or not relationship_in_schema(m["payload"] or {}, schema):
                continue
            k = _rel_key(m["payload"])
            if k not in out:
                prov = m.get("provenance") or {}
                out[k] = {"decision": "confirmed" if m["kind"] == "relationship_confirm" else "rejected", "scope": prov.get("scope", label),
                          "approval_id": prov.get("approval_id"), "confirmed_at": m.get("updated_at") or m.get("created_at"), "memory_id": m["id"]}
    return out


def _with_own_confirmation(sem: dict, c: dict | None) -> dict:
    """An approved meaning visible to this person that the index does not carry: on a saved connection the index is shared, so only
    meanings everyone shares are built into it (2026-11-29); a personal or team confirmation is shown to the people it belongs to on
    top of the shared index, the same way apply_to_states would have built it into a personal index. Display only."""
    if not sem or not c or c.get("stale") or not c.get("text"):
        return sem
    if sem.get("source") == "user_confirmed" and sem.get("meaning") == c["text"]:
        return sem
    return {**sem, "meaning": c["text"], "description": c["text"], "confidence": CONFIRMED_CONFIDENCE, "uncertain": False,
            "source": "user_confirmed", "auto_meaning": sem.get("auto_meaning") or sem.get("meaning")}


def listing(store, user_id: int, connection_key: str, schema, conf: dict, pending: list[dict], rel_decisions: dict | None = None) -> dict:
    """The dictionary for one connection, from the semantic index (which already carries applied confirmations), with the
    confirmations visible to the viewer that a shared index does not carry shown on top (_with_own_confirmation)."""
    idx = store.get_index(user_id, connection_key)
    if not idx:
        return {"tables": [], "relationships": [], "stale_confirmations": []}
    tdocs = {d["table_name"]: d["payload"] for d in store.get_docs(user_id, idx["id"], doc_type="table")}
    cdocs: dict = {}
    for d in store.get_docs(user_id, idx["id"], doc_type="column"):
        cdocs.setdefault(d["table_name"], {})[d["column_name"]] = d["payload"]
    pend = {p["subject"]: p for p in pending if p["kind"] in NOTE_KINDS}
    pend_rel = {_rel_key(p["proposed"]): p for p in pending if p["kind"] in REL_KINDS}
    tables = []
    for t, info in schema.tables.items():
        tp = tdocs.get(t, {})
        cols = []
        for c in info["columns"]:
            ok = object_key(t, c["name"])
            cp = _with_own_confirmation(cdocs.get(t, {}).get(c["name"], {}), conf.get(ok))
            cols.append({"column": c["name"], "type": str(c.get("type")), "meaning": cp.get("meaning") or "", "role": cp.get("role"),
                         "confidence": cp.get("confidence"), "state": review_state(cp) if cp else "unknown",
                         "confirmed": conf.get(ok), "pending": _pending_json(pend.get(ok))})
        ok = object_key(t)
        tp = _with_own_confirmation(tp, conf.get(ok))
        tables.append({"table": t, "meaning": tp.get("meaning") or "", "state": review_state(tp) if tp else "unknown",
                       "confidence": tp.get("confidence"), "source": tp.get("source"), "evidence": (tp.get("evidence") or [])[:6],
                       "alternatives": tp.get("alternatives_hint") or tp.get("alternatives") or [], "kind": tp.get("kind"),
                       "row_count": tp.get("row_count"), "confirmed": conf.get(ok), "pending": _pending_json(pend.get(ok)), "columns": cols})
    rels, seen = [], set()
    decisions = rel_decisions or {}
    for d in store.get_docs(user_id, idx["id"], doc_type="relationship") + store.get_docs(user_id, idx["id"], doc_type="audit_reference"):
        r = d["payload"]
        k = _rel_key(r)
        seen.add(k)
        dec = decisions.get(k)
        rels.append({"child_table": r["child_table"], "child_column": r["child_column"], "parent_table": r["parent_table"],
                     "parent_column": r["parent_column"], "kind": r.get("kind"), "tier": r.get("tier"), "confidence": r.get("confidence"),
                     "cardinality": r.get("cardinality"), "evidence": (r.get("evidence") or [])[:8],
                     "data_quality": (r.get("data_quality") or [])[:6], "risks": (r.get("risks") or [])[:6],
                     "approval_status": r.get("approval_status"), "financial_use_allowed": r.get("financial_use_allowed"),
                     "status": dec["decision"] if dec else ("declared" if r.get("kind") == "verified" else "inferred"),
                     "decision": dec, "pending": _pending_json(pend_rel.get(k))})
    for k, dec in decisions.items():
        if k not in seen and dec["decision"] == "confirmed":
            rels.append({"child_table": k[0], "child_column": k[1], "parent_table": k[2], "parent_column": k[3], "kind": "human_confirmed",
                         "tier": "human_confirmed", "confidence": CONFIRMED_CONFIDENCE, "status": "confirmed", "decision": dec,
                         "pending": _pending_json(pend_rel.get(k))})
    order = {s: i for i, s in enumerate(("ambiguous", "unknown", "possible", "confident", "confirmed"))}
    tables.sort(key=lambda x: (order.get(x["state"], 9), x["table"]))
    return {"tables": tables, "relationships": rels,
            "stale_confirmations": sorted(k for k, v in conf.items() if v.get("stale")),
            "counts": {s: sum(1 for x in tables if x["state"] == s) for s in REVIEW_STATES}}


def _rel_key(p: dict) -> tuple:
    return tuple((p or {}).get(k) for k in ("child_table", "child_column", "parent_table", "parent_column"))


def _pending_json(p: dict | None) -> dict | None:
    if not p:
        return None
    return {"approval_id": p["id"], "state": p["state"], "scope": p["scope"], "impact": p["impact"], "proposed": p["proposed"],
            "maker_id": p["maker_id"], "created_at": p["created_at"]}


def propose_meaning(principal, *, obj: str, meaning: str, auto: dict, scope: str, connection_key: str, connection_id, schema) -> dict:
    if not exists_in_schema(obj, schema):
        raise approvals.ApprovalError("That table or column does not exist in the connected database.", 400)
    text = " ".join(str(meaning or "").split())[:500]
    accepted = not text or text == (auto.get("meaning") or "")
    if accepted:
        text = auto.get("meaning") or ""
        if not text or text.lower().startswith("unclear"):
            raise approvals.ApprovalError("There is no automatic meaning to accept; enter the correct meaning.", 400)
        if text.lower().startswith("possibly "):
            text = text[len("possibly "):].replace(" (unconfirmed)", "").strip()
    kind = "table_note" if obj.startswith("table:") else "column_note"
    payload = {"text": text, "dictionary": True, "action": "accepted" if accepted else "corrected",
               "auto_meaning": auto.get("meaning"), "auto_confidence": auto.get("confidence"), "object": obj}
    return approvals.get_service().propose(principal, feedback_record=None, kind=kind, subject=obj, payload=payload, scope=scope,
                                           connection_key=connection_key, connection_id=connection_id, schema=schema)


def propose_relationship(principal, *, rel: dict, decision: str, scope: str, connection_key: str, connection_id, schema) -> dict:
    if decision not in ("confirm", "reject"):
        raise approvals.ApprovalError("decision must be 'confirm' or 'reject'", 400)
    p = {k: str(rel.get(k) or "") for k in ("child_table", "child_column", "parent_table", "parent_column")}
    if not relationship_in_schema(p, schema):
        raise approvals.ApprovalError("Both columns of the relationship must exist in the connected database.", 400)
    subject = f"{p['child_table']}.{p['child_column']} -> {p['parent_table']}.{p['parent_column']}"
    return approvals.get_service().propose(principal, feedback_record=None, kind=f"relationship_{decision}", subject=subject,
                                           payload={**p, "dictionary": True}, scope=scope, connection_key=connection_key,
                                           connection_id=connection_id, schema=schema)
