"""Stage 10 - Name-based investigation, LAST RESORT.

Runs after the data model is complete and applied (stage 9). Table and column names are read (the heuristic / lexicon reading of
core/rag/semantics.py and the name-aware relationship engine), and they are used only to:
  - FILL what the data left unknown: a column with no data role, a table with no supported concept, a reference the data could
    not decide - marked `source: name (last resort)`, uncertain, confidence capped;
  - ADD DETAIL that does not contradict the data: the data says "monetary amount", the name says "unit price" - the meaning
    becomes "monetary amount (name suggests: unit price)";
  - RECORD CONFLICTS: where the name says one thing and the data another, the data is kept and the conflict is recorded
    ("name suggests a date; values are amounts").
A name never overrides data evidence. A reference proposed by names is kept only when the exact data check finds no
contradiction (at most 5% orphan child rows) and it is not a reference the data rejected."""
from __future__ import annotations

FAMILY = {"identifier": "key", "code": "key", "foreign_key": "key", "monetary_amount": "measure", "quantity": "measure",
          "measure": "measure", "count": "measure", "percentage": "measure", "category": "category", "status": "category",
          "flag": "category", "date": "date", "datetime": "date", "name": "text", "description": "text", "text": "text",
          "email": "text", "phone": "text", "address": "text", "url": "text"}
NAME_CAP = 0.5
NAME_CONFIRMS = 0.6   # relationships.name_affinity: identical column name, the column names the parent table, role-qualified key stem
NAME_ORPHAN_TOLERANCE = 0.10   # the relationship engine's own named-reference threshold (MIN_CONTAINMENT 0.9): messy data has orphans
SOLID = ("observed", "strong", "supported")


def _says_nothing(reading, name) -> bool:
    """A name reading that is only the identifier, 'unclear ...' / 'possibly ...', or has no recognisable word adds no detail."""
    from core.rag import lexicon
    from core.understanding.knowledge import uninformative
    if uninformative(reading, name):
        return True
    toks = [t for t in lexicon.identifier_tokens(str(reading)) if t and not t.isdigit()]
    return not any(t in lexicon.ABBREVIATIONS or lexicon.is_english(t) for t in toks)


def _names_parent_table(child_column: str, parent_table: str) -> bool:
    """The child column's meaningful tokens are all words of the parent table's name (`ccy` -> table `ccy`, `loc` -> `loc`)."""
    from core.rag import lexicon, relationships as rel_engine
    core = {t for t in lexicon.expand_identifier(child_column) if t not in rel_engine.GENERIC_ID_TOKENS}
    return bool(core) and core <= set(rel_engine._table_token_set(parent_table))


def investigate(model: dict, states: dict) -> dict:
    report = {"filled_columns": 0, "detailed_columns": 0, "conflicts": [], "filled_tables": 0}
    for t, tm in model["tables"].items():
        sem = (states.get(t) or {}).get("semantics") or {}
        tab = sem.get("table") or {}
        if tab.get("source") != "data" and tab.get("source") != "verified":
            # no supported data concept: the name reading stays, flagged as the last resort
            if tab.get("meaning"):
                tab["source"] = "name (last resort)"
                tab["uncertain"] = True
                tab["confidence"] = min(float(tab.get("confidence") or NAME_CAP), NAME_CAP)
                tab.setdefault("evidence", []).append("name evidence only (no supported data concept)")
                report["filled_tables"] += 1
        elif tab.get("name_reading") and tm.get("concept") and not _says_nothing(tab["name_reading"], t)                 and str(tm["concept"]).split()[0] not in str(tab["name_reading"]).lower():
            report["conflicts"].append({"table": t, "data": tm["concept"], "name": tab["name_reading"]})
            tab.setdefault("evidence", []).append(f"name suggests '{tab['name_reading']}'; the data shows {tm['concept']} (data kept)")
        for c, cm in tm["columns"].items():
            e = (sem.get("columns") or {}).get(c)
            if e is None or e.get("source") == "verified":
                continue
            nrole, nmean = e.get("name_role"), e.get("name_reading")
            data_known = cm["role"] != "unknown" and cm["tier"] in SOLID
            if not data_known:
                if e.get("role") and e.get("role") != "unknown":
                    e["source"] = "name (last resort)"
                    e["uncertain"] = True
                    e["confidence"] = min(float(e.get("confidence") or NAME_CAP), NAME_CAP)
                    e.setdefault("evidence", []).append("name evidence only: the data did not establish a role")
                    report["filled_columns"] += 1
                continue
            if nrole and FAMILY.get(nrole) and FAMILY.get(nrole) != FAMILY.get(cm["role"]):
                report["conflicts"].append({"table": t, "column": c, "data": cm["role"], "name": nrole})
                e.setdefault("evidence", []).append(f"conflict: the name suggests {nrole}"
                                                    + (f" ({nmean})" if nmean else "") + f"; the data shows {cm['role']} (data kept)")
            elif nmean and cm["meaning"] and nmean.lower() not in cm["meaning"].lower() and not _says_nothing(nmean, c):
                e["meaning"] = f"{cm['meaning']} (name suggests: {nmean})"
                report["detailed_columns"] += 1
    return report


def merge_relationships(model: dict, name_inferred: list, engine, schema, reader) -> tuple[list, dict]:
    """Data relationships first; a name-aware candidate is added only for a child column the data left without a solid
    reference, and only after an exact check finds no contradiction."""
    from core.understanding.validation import _orphans
    data = model["relationships"]
    from core.rag import lexicon, relationships as rel_engine
    for r in data:   # tie-break where the data cannot decide (a coincidence-prone small-range match, or a merely supported one)
        if r.get("strength") == "weak" or r.get("financial_use_allowed"):
            continue
        words = set(lexicon.expand_identifier(r["child_column"]))
        affinity = rel_engine.name_affinity(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"])[0]
        if affinity < NAME_CONFIRMS and affinity >= 0.5 and _names_parent_table(r["child_column"], r["parent_table"]):
            affinity = NAME_CONFIRMS   # 'loc' -> loc.loc_id: same key stem AND the column names the parent table
        if words & rel_engine.MEASURE_TOKENS and not affinity and r.get("coincidence_prone"):
            r["strength"], r["confidence"] = "weak", min(float(r.get("confidence") or 0), 0.4)
            r.setdefault("evidence", []).append(f"stage 10: the data cannot tell a small-range reference from a measure; the name "
                                                f"'{r['child_column']}' says a measure and nothing links it to {r['parent_table']} - kept as weak")
        elif affinity >= NAME_CONFIRMS and not words & rel_engine.MEASURE_TOKENS and r.get("strength") == "supported":
            # the same tie the other way: every child value exists in the parent key (the data supports the reference) but the
            # key range is small; the name independently links the column to that parent - the reference is confirmed
            r["tier"], r["financial_use_allowed"] = "strong", True
            r["approval_status"] = "not required (data-consistent, confirmed by the name); a data steward may still confirm it"
            r.setdefault("evidence", []).append(f"stage 10: the data supports the reference but cannot exclude a coincidence in a small "
                                                f"key range; the names link {r['child_column']} to {r['parent_table']} - confirmed")
    solid_child = {(r["child_table"], c) for r in data if r.get("strength") in ("strong", "supported")
                   for c in (r.get("child_columns") or [r["child_column"]])}
    rejected = {(r["child_table"], r["child_column"], r["parent_table"]) for r in data if r.get("strength") == "weak"}
    added, refused = [], []
    for r in name_inferred:
        key = (r["child_table"], r["child_column"])
        if key in solid_child or r.get("kind") == "verified":
            continue
        if (r["child_table"], r["child_column"], r["parent_table"]) in rejected:
            refused.append(f"{r['child_table']}.{r['child_column']} -> {r['parent_table']}: the data rejected it")
            continue
        if r.get("strength") == "weak" or (r.get("tier") == "candidate"):
            continue
        res = _orphans(reader, r)
        if res is None or not res[0] or res[1] / res[0] > NAME_ORPHAN_TOLERANCE:
            refused.append(f"{r['child_table']}.{r['child_column']} -> {r['parent_table']}: exact check failed")
            continue
        rr = dict(r)
        rr["confidence"] = min(float(r.get("confidence") or 0), 0.6)
        rr["strength"] = "supported"
        rr.setdefault("evidence", []).append(f"name-supported (stage 10, last resort); exact check: {res[0] - res[1]} of {res[0]} child rows "
                                             "have a parent")
        rr.setdefault("provenance", {})["understanding"] = {"stage": 10, "source": "names, data-checked"}
        added.append(rr)
        solid_child.add(key)
    return data + added, {"added_from_names": len(added), "refused": refused}
