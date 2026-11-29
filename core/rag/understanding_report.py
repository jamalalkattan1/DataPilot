"""Understanding report: what DATAPILOT concluded about a database, with the evidence and an explicit evidence tier for every item.

Read-only, built from a stored index (vector store table states + relationship documents); nothing is re-inferred here.
Tiers (requirement: distinguish observed facts, strong inferences, weak hypotheses, ambiguous cases and unknowns):
  observed    declared in the schema / documented, or a direct profile fact (a declared key, a date-typed column)
  strong      inferred from data with confidence >= 0.7 and no competing reading
  supported   inferred, confidence 0.5-0.7
  weak        inferred, confidence below 0.5, or explicitly marked a weak hypothesis
  ambiguous   competing readings remain (alternatives listed); the item must not be used as a fact
  unknown     no classification (role 'unknown', unresolved)
"""
from __future__ import annotations

TIERS = ("observed", "strong", "supported", "weak", "ambiguous", "unknown")


def tier(confidence: float | None, *, observed: bool = False, ambiguous: bool = False, weak: bool = False,
         unknown: bool = False) -> str:
    if unknown:
        return "unknown"
    if observed:
        return "observed"
    if ambiguous:
        return "ambiguous"
    c = float(confidence or 0)
    if weak or c < 0.5:
        return "weak"
    return "strong" if c >= 0.7 else "supported"


def build(store, user_id: int, connection_key: str) -> dict:
    row = store.get_index(user_id, connection_key)
    if row is None:
        return {"error": "no index for this connection"}
    states = store.load_table_states(user_id, row["id"])
    rels = [d["payload"] for dt in ("relationship", "audit_reference") for d in store.get_docs(user_id, row["id"], doc_type=dt)]
    out = {"relationships": [], "tables": {}, "tier_counts": {}}
    for r in rels:
        t = tier(r.get("confidence"), observed=r.get("kind") == "verified", ambiguous=bool(r.get("ambiguous")),
                 weak=r.get("strength") == "weak")
        out["relationships"].append({"child": f"{r.get('child_table')}.{r.get('child_column')}",
                                     "parent": f"{r.get('parent_table')}.{r.get('parent_column')}", "tier": t,
                                     "confidence": r.get("confidence"), "condition": r.get("condition"),
                                     "alternatives": r.get("alternatives") or [],
                                     "evidence": list(r.get("evidence") or [])
                                     or (["declared foreign key in the database schema"] if r.get("kind") == "verified" else [])})
    for tname, st in states.items():
        sem = st.get("semantics") or {}
        tab = sem.get("table") or {}
        prof = (st.get("profile") or {}).get("columns") or {}
        cols = {}
        for c, e in (sem.get("columns") or {}).items():
            e = e or {}
            p = prof.get(c) or {}
            role = e.get("role") or "unknown"
            cols[c] = {"role": role, "meaning": e.get("meaning"),
                       "tier": tier(e.get("confidence"), observed=e.get("source") == "verified", ambiguous=bool(e.get("uncertain")),
                                    unknown=role == "unknown"),
                       "confidence": e.get("confidence"), "evidence": list(e.get("evidence") or []),
                       "observed_facts": {k: p.get(k) for k in ("value_kind", "null_fraction", "distinct", "uniqueness", "min", "max",
                                                                "formats", "domain_exact") if p.get(k) is not None}}
        out["tables"][tname] = {"kind": tab.get("kind"), "meaning": tab.get("meaning"),
                                "tier": tier(tab.get("confidence"), observed=tab.get("source") == "verified",
                                             ambiguous=bool(tab.get("uncertain")), unknown=not tab.get("kind")),
                                "evidence": list(tab.get("evidence") or []), "columns": cols}
    counts = {}
    for r in out["relationships"]:
        counts.setdefault("relationships", {}).setdefault(r["tier"], 0)
        counts["relationships"][r["tier"]] += 1
    for t in out["tables"].values():
        counts.setdefault("tables", {}).setdefault(t["tier"], 0)
        counts["tables"][t["tier"]] += 1
        for c in t["columns"].values():
            counts.setdefault("columns", {}).setdefault(c["tier"], 0)
            counts["columns"][c["tier"]] += 1
    out["tier_counts"] = counts
    return out
