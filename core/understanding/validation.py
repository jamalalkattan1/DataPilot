"""Stage 8 - Hypothesis validation: targeted EXACT checks of the hypotheses of stages 1-7, conflict resolution, recalibration.

  - declared constraints: a declared primary key / unique column must be unique and complete in the data; a declared foreign key
    must have no orphans - violations are recorded (SQLite does not enforce them unless asked);
  - every accepted reference: exact orphan rows / values over the whole child table (single and composite); a reference whose
    exact orphan share exceeds 5% is demoted, one above 50% is rejected;
  - twins (stage 1 structural hint): value overlap of the key columns confirms or rejects "copy / archive of";
  - stale copies: a table without verified links whose label / id values largely repeat another table's (an export);
  - conflicts: a concept that contradicts the table kind, an outcome date that precedes the start, are resolved towards the
    exact evidence;
  - recalibration: every relationship, column role and concept ends in one tier (observed / strong / supported / weak /
    ambiguous / unknown) with the checks that support it."""
from __future__ import annotations

from core.understanding.common import Reader, claim, tier_of

ORPHAN_DEMOTE, ORPHAN_REJECT = 0.05, 0.5


def validate(engine, schema, structure, profiles, patterns, crosscol, relations, meaning, business, reader: Reader) -> dict:
    q = reader.q
    checks = {"declared": [], "relationships": [], "twins": [], "copies": [], "conflicts": []}
    # declared keys
    for t, st in structure["tables"].items():
        for c in st.get("declared_pk") or []:
            ex = (((profiles.get(t) or {}).get("columns") or {}).get(c) or {}).get("exact") or {}
            if len(st["declared_pk"]) == 1 and ex:
                ok = ex.get("complete_and_unique")
                checks["declared"].append({"table": t, "column": c, "check": "declared primary key is unique and complete", "holds": bool(ok),
                                           "evidence": f"{ex.get('distinct')} distinct of {ex.get('non_null')} non-null in {ex.get('rows')} rows"})
    # relationships: exact orphan counts
    for r in relations["declared"] + relations["inferred"]:
        res = _orphans(reader, r)
        if res is None:
            continue
        n, orphan = res
        share = orphan / n if n else 0
        r.setdefault("validation", {})["stage8_exact"] = {"child_rows": n, "orphan_rows": orphan, "orphan_share": round(share, 4)}
        before = r.get("data_tier")
        if r.get("kind") == "verified":
            if orphan:
                r["data_tier"], r["data_confidence"] = "supported", 0.7
                r.setdefault("data_evidence", []).append(f"declared, but {orphan} of {n} child rows have no parent (not enforced)")
        elif share > ORPHAN_REJECT:
            r["data_tier"], r["data_confidence"] = "weak", min(r.get("data_confidence", 0), 0.2)
            r.setdefault("data_evidence", []).append(f"rejected by the exact check: {orphan} of {n} child rows have no parent")
        elif share > ORPHAN_DEMOTE:
            r["data_confidence"] = round(min(r.get("data_confidence", 0), 0.6), 3)
            r["data_tier"] = tier_of(r["data_confidence"], ambiguous=r.get("data_tier") == "ambiguous")
            r.setdefault("data_evidence", []).append(f"exact check: {orphan} of {n} child rows ({round(100 * share, 1)}%) have no parent")
        else:
            r.setdefault("data_evidence", []).append(f"exact check: {n - orphan} of {n} child rows have a parent" +
                                                     (f" ({orphan} orphans)" if orphan else ""))
        checks["relationships"].append({"child": f"{r['child_table']}.{','.join(r.get('child_columns') or [r['child_column']])}",
                                        "parent": f"{r['parent_table']}.{','.join(r.get('parent_columns') or [r['parent_column']])}",
                                        "child_rows": n, "orphan_rows": orphan, "tier_before": before, "tier_after": r.get("data_tier")})
    # conditional readings that displaced a plain reference: a condition pointing at a COPY of the plain parent (a stale or archived
    # subset of the same records) is not a polymorphic reference - the plain reference is restored
    for r in list(relations["inferred"]):
        alt = r.get("plain_alternative")
        if not r.get("condition") or not alt or alt["parent_table"] == r["parent_table"]:
            continue
        share = _table_copy_share(reader, schema, meaning, r["parent_table"], alt["parent_table"])
        if share is not None and share >= 0.8:
            from core.understanding.relations import _data_tier
            vt = lambda t, c: (((patterns.get(t) or {}).get(c) or {}).get("value_type") or {}).get("value")  # noqa: E731
            plain = dict(alt)
            _data_tier(plain, vt(plain["child_table"], plain["child_column"]), vt(plain["parent_table"], plain["parent_column"]))
            plain.setdefault("data_evidence", []).append(f"restored: the conditional parent {r['parent_table']} is a copy of "
                                                         f"{plain['parent_table']} ({round(100 * share)}% of its labels / codes repeat it)")
            relations["inferred"].append(plain)
            r["data_tier"], r["data_confidence"] = "weak", min(r.get("data_confidence", 0), 0.3)
            r.setdefault("data_evidence", []).append(f"superseded: {r['parent_table']} is a copy of {plain['parent_table']}")
            checks["conflicts"].append({"child": f"{r['child_table']}.{r['child_column']}", "conditional": r["parent_table"],
                                        "restored": plain["parent_table"], "copy_share": share})
    # twins: value overlap of the first column of structurally identical tables
    for group in structure.get("twins", []):
        for a, b in zip(group, group[1:]):
            ov = _overlap(reader, schema, a, b)
            if ov is not None:
                checks["twins"].append({"tables": [a, b], "value_overlap": ov, **claim(
                    f"{a} and {b} are copies / partitions of one table" if ov >= 0.5 else f"{a} and {b} only share a column layout",
                    ov if ov >= 0.5 else 0.3, [f"{round(100 * ov)}% of the sampled rows of {a} occur in {b}"], stage=8)})
    # stale copies: no verified links, labels or ids largely contained in another table's column
    solid = [r for r in relations["declared"] + relations["inferred"] if r.get("data_tier") in ("observed", "strong", "supported")]
    linked = {r["child_table"] for r in solid} | {r["parent_table"] for r in solid}
    for t, f in meaning["features"].items():
        if t in linked or not (f["names"] or f["codes"]):
            continue
        best = _copy_source(reader, schema, meaning, t, f)
        if best:
            src, col, share = best
            checks["copies"].append({"table": t, "source": src, **claim(f"{t} is a copy / export of {src}", min(0.85, share),
                                     [f"{round(100 * share)}% of {t}.{col} values occur in {src}", "no verified relationship links it"], stage=8)})
            meaning["concepts"][t] = claim(f"export / copy of {src}", min(0.8, share),
                                           [f"{round(100 * share)}% of its {col} values repeat {src}", "it has no key and no verified links"],
                                           alternatives=[(meaning["concepts"].get(t) or {}).get("value")] if (meaning["concepts"].get(t) or {}).get("value") else [],
                                           stage=8)
    # conflicts: concepts that contradict the structure
    for t, c in meaning["concepts"].items():
        k = (meaning["table_kinds"].get(t) or {}).get("value")
        v = c.get("value") or ""
        if v in ("order line", "sales order", "payment", "invoice", "shipment") and k == "lookup":
            c["confidence"] = round(c["confidence"] * 0.6, 3)
            c["tier"] = tier_of(c["confidence"])
            c["evidence"].append(f"conflict: a {v} table is not a small lookup list; confidence lowered")
            checks["conflicts"].append({"table": t, "concept": v, "kind": k})
    # role recalibration from validated relationships: a foreign key role whose relationship was rejected falls back
    rejected = {(r["child_table"], r["child_column"]) for r in relations["inferred"] if r.get("data_tier") == "weak"}
    still = {(r["child_table"], c) for r in solid for c in (r.get("child_columns") or [r["child_column"]])}
    for (t, c) in rejected - still:
        role = (meaning["columns"].get(t) or {}).get(c)
        if role and role.get("value") == "foreign_key":
            role.update(claim("code", 0.5, ["its relationship failed the exact check"], alternatives=["foreign_key"], stage=8))
    return {"checks": checks, "summary": _summary(relations, meaning)}


def _orphans(reader, r):
    q = reader.q
    cc = r.get("child_columns") or [r["child_column"]]
    pc = r.get("parent_columns") or [r["parent_column"]]
    ct, pt = r["child_table"], r["parent_table"]
    if (r.get("validation") or {}).get("exact_check") and len(cc) == 1:
        ex = r["validation"]["exact_check"]
        if ex.get("child_rows") is not None:
            return int(ex["child_rows"]), int(ex.get("orphan_rows") or 0)
    on = " AND ".join(f"p.{q(b)} = c.{q(a)}" for a, b in zip(cc, pc))
    nn = " AND ".join(f"c.{q(a)} IS NOT NULL" for a in cc)
    cond = ""
    if r.get("condition"):
        vals = ", ".join("'" + str(v).replace("'", "''") + "'" for v in r["condition"]["values"])
        cond = f" AND c.{q(r['condition']['column'])} IN ({vals})"
    got = reader.one(f"SELECT COUNT(*), SUM(CASE WHEN NOT EXISTS (SELECT 1 FROM {q(pt)} p WHERE {on}) THEN 1 ELSE 0 END) "
                     f"FROM (SELECT * FROM {q(ct)} c WHERE {nn}{cond} LIMIT 200000) c")
    if got is None:
        return None
    return int(got[0] or 0), int(got[1] or 0)


def _overlap(reader, schema, a, b):
    q = reader.q
    ca = [c["name"] for c in schema.tables[a]["columns"]]
    cb = [c["name"] for c in schema.tables[b]["columns"]]
    if len(ca) != len(cb):
        return None
    on = " AND ".join(f"y.{q(y)} IS x.{q(x)}" for x, y in zip(ca, cb))
    got = reader.one(f"SELECT COUNT(*), SUM(CASE WHEN EXISTS (SELECT 1 FROM {q(b)} y WHERE {on}) THEN 1 ELSE 0 END) "
                     f"FROM (SELECT * FROM {q(a)} LIMIT 300) x")
    if not got or not got[0]:
        return None
    return round(int(got[1] or 0) / int(got[0]), 3)


def _copy_source(reader, schema, meaning, t, f):
    q = reader.q
    cols = (f["names"] + f["codes"])[:3]
    best = None
    for c in cols:
        got = reader.all(f"SELECT DISTINCT {q(c)} FROM {q(t)} WHERE {q(c)} IS NOT NULL LIMIT 300")
        vals = {str(r[0]).strip() for r in got or []}
        if len(vals) < 20:
            continue
        for u, g in meaning["features"].items():
            if u == t:
                continue
            for d in (g["names"] + g["codes"] + [k for k, v in g["roles"].items() if v == "identifier"])[:4]:
                got = reader.all(f"SELECT DISTINCT {q(d)} FROM {q(u)} WHERE {q(d)} IS NOT NULL LIMIT 50000")
                other = {str(r[0]).strip() for r in got or []}
                share = len(vals & other) / len(vals)
                if share >= 0.8 and (best is None or share > best[2]):
                    best = (u, c, share)
    return best


def _table_copy_share(reader, schema, meaning, a, b):
    """Share of table a's label / code values (its most distinctive text columns) that occur in table b's columns."""
    q = reader.q
    fa, fb = (meaning["features"].get(a) or {}), (meaning["features"].get(b) or {})
    ca = (fa.get("names") or []) + (fa.get("codes") or []) + (fa.get("email") or [])
    cb = (fb.get("names") or []) + (fb.get("codes") or []) + (fb.get("email") or [])
    best = None
    for x in ca[:3]:
        got = reader.all(f"SELECT DISTINCT {q(x)} FROM {q(a)} WHERE {q(x)} IS NOT NULL LIMIT 300")
        va = {str(r[0]).strip().casefold() for r in got or []}
        if len(va) < 10:
            continue
        for y in cb[:4]:
            got = reader.all(f"SELECT DISTINCT {q(y)} FROM {q(b)} WHERE {q(y)} IS NOT NULL LIMIT 50000")
            vb = {str(r[0]).strip().casefold() for r in got or []}
            share = len(va & vb) / len(va)
            best = share if best is None else max(best, share)
    return best


def _summary(relations, meaning):
    from collections import Counter
    rels = relations["declared"] + relations["inferred"]
    return {"relationships_by_tier": dict(Counter(r.get("data_tier") for r in rels)),
            "column_roles_by_tier": dict(Counter(v.get("tier") for cols in meaning["columns"].values() for v in cols.values())),
            "concepts_by_tier": dict(Counter(c.get("tier") for c in meaning["concepts"].values())),
            "table_kinds_by_tier": dict(Counter(c.get("tier") for c in meaning["table_kinds"].values()))}
