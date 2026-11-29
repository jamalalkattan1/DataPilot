"""Stage 7 - Business logic discovery (from the data; names only as identifiers in the SQL predicates it writes).

Rules, each with a SQL predicate or expression over the real columns, evidence counts and a confidence:
  - LIFECYCLE: the order of a row's dates (created -> shipped -> delivered), from row-wise comparisons; an OUTCOME date that is
    filled only for some rows means "the event has not happened yet" where it is NULL (an open ticket, an active employee, a shipment
    not delivered); a SCHEDULED date at a fixed offset (a due date);
  - STATUS: the vocabulary of status / category columns, spelling variants that denote one value (CANCELLED / cancelled / Canceled:
    case, spacing and one-letter variants), negative states (cancelled, void, returned ...) and the dates they imply (stage 4);
  - SIGN CONVENTIONS: amounts with negative values (refunds, credits, reversals) and their share;
  - DERIVED MEASURES: stored formulas (stage 4) and, for line tables, the line value quantity x price x (1 - discount fraction);
  - VALIDITY INTERVALS: from / to dates per referenced entity; the current row (to IS NULL), overlaps;
  - DUPLICATE ENTITIES: the same e-mail / label after LOWER(TRIM()) on several keys;
  - POLYMORPHIC REFERENCES: references valid only for some values of a discriminator (stage 5)."""
from __future__ import annotations

from core.planning import date_roles
from core.understanding.common import Reader, claim

NEGATIVE_STATES = {"cancelled", "canceled", "void", "voided", "rejected", "returned", "refunded", "deleted", "inactive", "failed",
                   "lost", "declined", "reversed", "cancel", "canceled_by_customer"}


def discover(engine, schema, structure, profiles, patterns, crosscol, relations, meaning, reader: Reader) -> dict:
    q = reader.q
    out = {}
    roles = meaning["columns"]
    for t, info in schema.tables.items():
        if info.get("kind") != "table" or not (structure["tables"].get(t) or {}).get("rows"):
            continue
        rv = {c: (r or {}).get("value") for c, r in (roles.get(t) or {}).items()}
        prof = (profiles.get(t) or {}).get("columns") or {}
        rules = []
        dates = [c for c, v in rv.items() if v in ("date", "datetime")]
        lc = {}
        if dates:
            try:
                lc = date_roles.table_evidence(engine, schema, t, dates, {t: prof}, {d.lower() for d in dates})   # {table: columns}
            except Exception:  # noqa: BLE001
                lc = {}
            rules += _lifecycle_rules(t, dates, lc, crosscol.get(t) or {}, prof, q)
        rules += _status_rules(t, rv, prof, patterns.get(t) or {}, crosscol.get(t) or {}, q)
        rules += _sign_rules(t, rv, prof, q)
        rules += _measure_rules(t, rv, crosscol.get(t) or {}, meaning, relations, q)
        pending = {c for r in rules if r["kind"] == "outcome_pending" for c in r["columns"]}
        rules += _interval_rules(reader, t, rv, lc, prof, structure, q, pending)
        rules += _duplicate_rules(reader, t, rv, prof, meaning, structure, q)
        for r in relations.get("inferred", []):
            if r["child_table"] == t and r.get("condition") and r.get("data_tier") in ("strong", "supported"):
                cond = r["condition"]
                rules.append({"kind": "polymorphic_reference", "table": t, "columns": [r["child_column"], cond["column"]],
                              "predicate": f"{q(cond['column'])} IN ({', '.join(_lit(v) for v in cond['values'])})",
                              **claim(f"{t}.{r['child_column']} refers to {r['parent_table']} only when {cond['column']} in {cond['values']}",
                                      r.get("data_confidence", 0.6), r.get("data_evidence") or [], stage=7)})
        out[t] = {"rules": rules, "lifecycle": {d: {k: v for k, v in (lc.get(d.lower()) or {}).items() if k != "values" or v}
                                                for d in dates}}
    return out


def _lit(v) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _lifecycle_rules(t, dates, lc, cc, prof, q):
    rules = []
    order = [d for d in cc.get("date_order", []) if d["confidence"] >= 0.9]
    if order:
        after = {d: sum(1 for o in order if o["second"] == d) for d in dates}
        chain = sorted([d for d in dates if any(d in (o["first"], o["second"]) for o in order)], key=lambda d: after[d])
        if len(chain) >= 2:
            rules.append({"kind": "lifecycle_order", "table": t, "columns": chain, "predicate": None,
                          **claim(" -> ".join(chain), min(o["confidence"] for o in order),
                                  [f"{o['first']} <= {o['second']} in {o['in_order']} of {o['rows_compared']} rows" for o in order], stage=7)})
    for d in dates:
        e = lc.get(d.lower()) or {}
        nf = (prof.get(d) or {}).get("exact", {}).get("null_fraction", (prof.get(d) or {}).get("null_fraction"))
        if e.get("outcome") or (nf and 0.02 < nf < 0.98 and any(o["second"] == d for o in order)):
            rules.append({"kind": "outcome_pending", "table": t, "columns": [d], "predicate": f"{q(d)} IS NULL",
                          "complement": f"{q(d)} IS NOT NULL",
                          **claim(f"rows with {d} empty have not reached that event yet (open / active / pending)", 0.8,
                                  [f"{d} is empty for {round(100 * (nf or 0))}% of rows and, where set, never precedes the row's other dates"],
                                  stage=7)})
        if e.get("scheduled"):
            rules.append({"kind": "scheduled_date", "table": t, "columns": [d], "predicate": None,
                          **claim(f"{d} is planned at a fixed offset from the first date (a due / expiry date), not an event",
                                  0.8, ["constant day difference to the creation date"], stage=7)})
        if e.get("status_col"):
            rules.append({"kind": "status_implies_date", "table": t, "columns": [e["status_col"], d],
                          "predicate": f"{q(e['status_col'])} IN ({', '.join(_lit(v) for v in sorted(e['values']))})",
                          **claim(f"{d} is set exactly when {e['status_col']} in {sorted(e['values'])}", 0.85,
                                  ["fill rate >= 90% for those values and <= 10% otherwise"], stage=7)})
    return rules


def _edit1(a: str, b: str) -> bool:
    if a == b or abs(len(a) - len(b)) > 1 or min(len(a), len(b)) < 5:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    s, l = (a, b) if len(a) < len(b) else (b, a)
    return any(l[:i] + l[i + 1:] == s for i in range(len(l)))


def _status_rules(t, rv, prof, pats, cc, q):
    rules = []
    for c, v in rv.items():
        if v not in ("status", "category"):
            continue
        vals = [str(x[0]) for x in (prof.get(c) or {}).get("top_values") or [] if x[0] is not None]
        if not vals or len(vals) > 40:
            continue
        groups: dict = {}
        for x in vals:
            groups.setdefault(x.strip().casefold(), set()).add(x)
        keys = sorted(groups)
        merged = {}
        for k in keys:   # one-letter spelling variants of the same word (cancelled / canceled)
            root = next((m for m in merged if _edit1(m, k)), k)
            merged.setdefault(root, set()).update(groups[k] | ({k} if root != k else set()))
        variants = {k: sorted(s) for k, s in merged.items() if len(s) > 1 or k != next(iter(s)).strip().casefold()}
        if variants:
            ev = [f"{k}: {', '.join(s)}" for k, s in variants.items()]
            rules.append({"kind": "value_variants", "table": t, "columns": [c],
                          "normalize": f"LOWER(TRIM({q(c)}))", "groups": {k: sorted({x.strip().casefold() for x in s} | {k}) for k, s in merged.items()},
                          **claim(f"{c} spells one value several ways; compare with LOWER(TRIM({c}))", 0.85, ev, stage=7)})
        neg = sorted({k for k in merged if k in NEGATIVE_STATES or any(x.strip().casefold() in NEGATIVE_STATES for x in merged[k])})
        if neg:
            forms = sorted({x.strip().casefold() for k in neg for x in merged[k]} | set(neg))
            rules.append({"kind": "negative_state", "table": t, "columns": [c],
                          "predicate": f"LOWER(TRIM({q(c)})) IN ({', '.join(_lit(x) for x in forms)})",
                          **claim(f"{c} values {forms} mark rows that did not complete (usually excluded from totals)", 0.75,
                                  [f"state values in the data: {', '.join(forms)}"], stage=7)})
    return rules


def _sign_rules(t, rv, prof, q):
    rules = []
    for c, v in rv.items():
        if v != "monetary_amount":
            continue
        p = prof.get(c) or {}
        mn = p.get("min")
        if mn is not None and float(mn) < 0:
            rules.append({"kind": "negative_amount", "table": t, "columns": [c], "predicate": f"{q(c)} < 0",
                          **claim(f"negative {c} values are reversals (refunds / credits); a plain SUM nets them out", 0.75,
                                  [f"minimum {mn}, maximum {p.get('max')}"], stage=7)})
    return rules


def _measure_rules(t, rv, cc, meaning, relations, q):
    rules = []
    for d in cc.get("derived", []):
        rules.append({"kind": "derived_measure", "table": t, "columns": [d["column"]], "expression": d["formula"],
                      **claim(d["value"], d["confidence"], d["evidence"], stage=7)})
    concept = ((meaning["concepts"].get(t) or {}).get("value") or "")
    qty = [c for c, v in rv.items() if v == "quantity"]
    amt = [c for c, v in rv.items() if v == "monetary_amount"]
    frac = [c for c, v in rv.items() if v == "percentage"]
    if qty and amt and not cc.get("derived") and concept == "order line":
        expr = f"{q(qty[0])} * {q(amt[0])}" + (f" * (1 - {q(frac[0])})" if frac else "")
        ev = [f"{qty[0]} is a quantity and {amt[0]} an amount of the same row" + (f"; {frac[0]} is a 0..1 fraction (discount)" if frac else ""),
              "no stored total column: the line value is computed"]
        header = next((r for r in relations["declared"] + relations["inferred"] if r["child_table"] == t
                       and ((meaning["concepts"].get(r["parent_table"]) or {}).get("value") == "sales order")), None)
        if header:
            ev.append(f"orders: {header['parent_table']} (join {t}.{header['child_column']} = {header['parent_table']}.{header['parent_column']}); "
                      "exclude its negative states for net revenue")
        rules.append({"kind": "line_value", "table": t, "columns": [qty[0], amt[0]] + frac[:1], "expression": expr,
                      "header": header and {"table": header["parent_table"], "join": [header["child_column"], header["parent_column"]]},
                      **claim(f"line value = {expr}", 0.75, ev, stage=7)})
    return rules


def _interval_rules(reader, t, rv, lc, prof, structure, q, pending=frozenset()):
    rules = []
    fks = [c for c, v in rv.items() if v == "foreign_key"]
    dates = [c for c, v in rv.items() if v in ("date", "datetime")]
    nullf = lambda d: ((prof.get(d) or {}).get("exact") or {}).get("null_fraction", (prof.get(d) or {}).get("null_fraction") or 0)  # noqa: E731
    starts = [d for d in dates if (lc.get(d.lower()) or {}).get("always") or nullf(d) <= 0.02]
    ends = [d for d in dates if (lc.get(d.lower()) or {}).get("outcome") or d in pending]
    rows = (structure["tables"].get(t) or {}).get("rows") or 0
    for e in ends:
        for s in starts:
            for fk in fks:
                got = reader.one(f"SELECT COUNT(*), SUM(CASE WHEN n_open > 1 THEN 1 ELSE 0 END), SUM(CASE WHEN n > 1 THEN 1 ELSE 0 END) FROM "
                                 f"(SELECT {q(fk)}, COUNT(*) n, SUM(CASE WHEN {q(e)} IS NULL THEN 1 ELSE 0 END) n_open FROM {q(t)} "
                                 f"WHERE {q(fk)} IS NOT NULL GROUP BY {q(fk)}) g") if rows <= 2_000_000 else None
                if not got or not got[0]:
                    continue
                groups, multi_open, repeated = int(got[0]), int(got[1] or 0), int(got[2] or 0)
                if repeated >= max(5, 0.2 * groups) and multi_open / groups <= 0.02:
                    rules.append({"kind": "validity_interval", "table": t, "columns": [fk, s, e], "predicate": f"{q(e)} IS NULL",
                                  "as_of": f"{q(s)} <= :d AND ({q(e)} IS NULL OR {q(e)} > :d)",
                                  **claim(f"{t} keeps a history per {fk}: valid from {s} to {e}; the current row has {e} empty", 0.8,
                                          [f"{repeated} of {groups} {fk} values have several rows",
                                           f"{groups - multi_open} of {groups} have at most one row with {e} empty"], stage=7)})
                    return rules
    return rules


def _duplicate_rules(reader, t, rv, prof, meaning, structure, q):
    rules = []
    if ((meaning["table_kinds"].get(t) or {}).get("value")) not in ("entity", "lookup"):
        return rules
    ident = next((c for c, v in rv.items() if v == "identifier"), None)
    for c, v in rv.items():
        if v not in ("email", "name", "phone"):
            continue
        got = reader.one(f"SELECT COUNT(DISTINCT {q(c)}), COUNT(DISTINCT LOWER(TRIM({q(c)}))), COUNT({q(c)}) FROM {q(t)}")
        if not got or not got[2]:
            continue
        raw, norm, n = int(got[0]), int(got[1]), int(got[2])
        if raw / n < 0.9 and v == "name":
            continue   # names that repeat by nature (several people with one name) are not evidence of duplicates
        dup = n - norm
        if dup > 0:
            rules.append({"kind": "duplicate_entities", "table": t, "columns": [c] + ([ident] if ident else []),
                          "normalize": f"LOWER(TRIM({q(c)}))",
                          **claim(f"{dup} {t} rows repeat another row's {c} after LOWER(TRIM()): duplicate records of one entity", 0.8 if v == "email" else 0.6,
                                  [f"{n} values, {raw} distinct as stored, {norm} distinct after normalising case and spaces"], stage=7)})
    return rules
