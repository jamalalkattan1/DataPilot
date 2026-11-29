"""Data-derived semantics (DATA_SEMANTICS): what tables and columns represent, inferred from the DATA, never from their names.

Names are not read anywhere in this module. Inputs: profiles (value statistics and samples), inferred / declared relationships,
date lifecycle evidence (core/planning/date_roles.py) and table kinds (core/rag/indexer.reconcile_table_kinds).

1. Column value types (from values only): email, money (and whether negative amounts occur), fraction (0..1), quantity (small
   positive integers), ISO currency / country codes, year, flag (0/1), code (letters+digits, near-unique), label text
   (near-unique free text), category vocabulary (the words the data itself uses: DELIVERED, refund, Support ...).
2. A data card per table: kind, value types, date lifecycle (creation -> intermediate -> outcome, scheduled, validity
   interval), category vocabulary, what it references / what references it.
3. Archetypes: GENERIC business-database patterns (no database-specific mapping), each a signature over the evidence above
   plus the relationship graph. A table gets an archetype only when its signature matches; competing matches are kept as
   alternatives, and nothing is forced: no match -> the card stays a plain evidence description.
Every conclusion carries its evidence. The card text is added to the table's retrieval document and to the generation context,
so a question about "customers" can reach a table whatever it is called.
"""
from __future__ import annotations

import re

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_CODE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_\-]{4,}$")
ISO_CURRENCY = {"EUR", "USD", "GBP", "PLN", "JPY", "CHF", "SEK", "NOK", "DKK", "CAD", "AUD", "CNY", "INR", "BRL", "MXN", "CZK",
                "HUF", "RON", "TRY", "ZAR", "SGD", "HKD", "NZD", "KRW", "SAR", "AED"}
ISO_COUNTRY = {"DE", "FR", "NL", "PL", "CN", "US", "GB", "UK", "IT", "ES", "PT", "BE", "AT", "CH", "SE", "NO", "DK", "FI", "IE",
               "CZ", "HU", "RO", "TR", "IN", "JP", "BR", "MX", "CA", "AU", "SA", "AE"}
# generic business vocabularies of VALUES (lowercase); the presence of such values is evidence of what a record tracks
ORDER_STATES = {"open", "pending", "processing", "shipped", "delivered", "cancelled", "canceled", "completed", "returned",
                "confirmed", "dispatched", "on hold", "backordered"}
CASE_STATES = {"open", "closed", "pending", "resolved", "in progress", "escalated", "new", "reopened"}
PAY_METHODS = {"card", "cash", "transfer", "cheque", "check", "paypal", "credit card", "debit", "bank transfer", "wire", "sepa"}
TIERS = {"bronze", "silver", "gold", "platinum", "basic", "premium"}


def _vals(p: dict) -> list:
    raw = [v[0] if isinstance(v, (list, tuple)) else v for v in (p.get("top_values") or [])]
    return raw or list(p.get("key_sample") or []) or list(p.get("examples") or [])


def column_type(p: dict) -> tuple[str | None, str]:
    """(value type, evidence) of one profiled column, from its values only."""
    if not p or not p.get("non_null"):
        return None, ""
    kind, vals = p.get("value_kind"), _vals(p)
    strs = [str(v).strip() for v in vals if v is not None]
    if kind in ("date", "datetime", "date_text", "datetime_text"):
        return "date", f"{kind} values"
    if strs and sum(bool(_EMAIL.match(s)) for s in strs) >= 0.9 * len(strs):
        return "email", "values are e-mail addresses"
    if p.get("sensitive") and p.get("sensitive_source") == "values" and p.get("uniqueness", 0) >= 0.9:   # values, not a name
        return "personal", "values look like personal data"
    if kind == "numeric":
        mn, mx = p.get("min"), p.get("max")
        if mn is None or mx is None:
            return None, ""
        ints = p.get("all_integers")
        if ints and set(map(lambda v: int(float(v)), vals or [])) <= {0, 1} and vals:
            return "flag", "integer values are only 0 / 1"
        if ints and 1900 <= mn and mx <= 2100 and (p.get("distinct") or 99) <= 15:
            return "year", f"integers {int(mn)}-{int(mx)}"
        if not ints and 0 <= mn and mx <= 1:
            return "fraction", f"values between {mn} and {mx}"
        if not ints:
            neg = mn < 0
            return ("money_signed" if neg else "money"), (f"decimal amounts {mn}..{mx}" + (" incl. negative amounts" if neg else ""))
        if ints and mn >= 0 and mx <= 1000 and (p.get("uniqueness") or 1) < 0.2:
            return "quantity", f"small non-negative integers {int(mn)}..{int(mx)}, repeated"
        return "integer", f"integers {int(mn)}..{int(mx)}"
    if strs:
        up = [s.upper() for s in strs]
        if all(len(s) == 3 and s.isalpha() for s in strs) and sum(s in ISO_CURRENCY for s in up) >= 0.8 * len(up):
            return "currency_code", "values are ISO currency codes (" + ", ".join(sorted(set(up))[:6]) + ")"
        if all(len(s) == 2 and s.isalpha() for s in strs) and sum(s in ISO_COUNTRY for s in up) >= 0.8 * len(up):
            return "country_code", "values are ISO country codes (" + ", ".join(sorted(set(up))[:6]) + ")"
        if (p.get("uniqueness") or 0) >= 0.9 and sum(bool(_CODE.match(s)) for s in strs) >= 0.9 * len(strs):
            return "code", "near-unique codes of letters and digits"
        if (p.get("distinct") or 99) <= 25 and (p.get("uniqueness") or 1) <= 0.5:
            words = sorted({s.lower() for s in strs})
            return "category", "values: " + ", ".join(words[:10])
        if (p.get("uniqueness") or 0) >= 0.8:
            return "label", "near-unique free text"
        return "text", "free text"
    return None, ""


def _vocab(p: dict) -> set:
    return {str(v).strip().lower() for v in _vals(p) if isinstance(v, str)}


def table_features(table: str, info: dict, prof: dict, sem: dict, rels: list, lifecycle: dict) -> dict:
    cols = [c["name"] for c in info.get("columns", [])]
    types = {}
    for c in cols:
        t, why = column_type(prof.get(c) or {})
        if t:
            types[c] = (t, why)
    roles = {c: ((sem.get("columns") or {}).get(c) or {}).get("role") for c in cols}
    out = {(r["child_column"], r["parent_table"]) for r in rels if r["child_table"] == table and r["parent_table"] != table}
    inn = {(r["child_table"], r["child_column"]) for r in rels if r["parent_table"] == table and r["child_table"] != table}
    self_ref = any(r["child_table"] == table and r["parent_table"] == table for r in rels)
    vocab = set()
    for c, (t, _w) in types.items():
        if t == "category":
            vocab |= _vocab(prof.get(c) or {})
    lc = {k: [c for c, e in (lifecycle or {}).items() if e.get(k)] for k in ("earliest", "intermediate", "outcome", "scheduled", "latest")}
    ref_cols = {c for c, _ in out}
    has = lambda *ts: [c for c, (t, _w) in types.items() if t in ts and c not in ref_cols]  # noqa: E731
    return {"table": table, "rows": info.get("row_count") or 0, "cols": cols, "types": types, "roles": roles, "out": out,
            "out_tables": {p for _, p in out}, "in": inn, "in_tables": {c for c, _ in inn}, "self_ref": self_ref, "vocab": vocab,
            "lifecycle": lc, "kind": ((sem.get("table") or {}).get("kind")),
            "money": has("money", "money_signed"), "signed_money": has("money_signed"), "fraction": has("fraction"),
            "quantity": has("quantity"), "email": has("email", "personal"), "labels": has("label", "personal"), "codes": has("code"),
            "currency": has("currency_code"), "country": has("country_code"), "dates": has("date"), "year": has("year")}


# --------------------------------------------------------------------------------------------- archetypes (generic signatures)
def _archetypes(f: dict, F: dict) -> list[tuple[str, float, list[str]]]:
    """(concept, score, evidence) candidates for one table; F = features of every table (graph context)."""
    out = []
    lc = f["lifecycle"]
    refs_by = lambda pred: [t for t in f["in_tables"] if t in F and pred(F[t])]  # noqa: E731
    is_line = lambda g: bool(g["quantity"] and g["money"] and len(g["out_tables"]) >= 2)  # noqa: E731
    is_header = lambda g: bool(refs_by_t(g, is_line))  # noqa: E731

    def refs_by_t(g, pred):
        return [t for t in g["in_tables"] if t in F and pred(F[t])]

    if is_line(f):
        out.append(("order line item", 0.75, [f"quantity ({', '.join(f['quantity'])}) and amount ({', '.join(f['money'])}) per row, "
                                              f"referencing {len(f['out_tables'])} tables"]))
    lines = refs_by(is_line)
    # a header has few lines each; a catalogue item is referenced by many (generic many-to-one shape, not a name)
    per_parent = lambda: max((F[t]["rows"] / max(1, f["rows"])) for t in lines) if lines else 0  # noqa: E731
    if lines and f["dates"] and per_parent() <= 20:
        ev = [f"header of line items {', '.join(lines)} (quantity x price)"]
        sc = 0.7
        if f["vocab"] & ORDER_STATES:
            ev.append("status values of an order lifecycle: " + ", ".join(sorted(f["vocab"] & ORDER_STATES)[:6]))
            sc = 0.85
        out.append(("sales order", sc, ev))
    if lines and f["money"] and per_parent() > 20 and f["kind"] in ("entity", "lookup", "transaction"):
        out.append(("product", 0.75, [f"referenced by line items {', '.join(lines)}; has a price-like amount ({', '.join(f['money'])})"]))
    headers = refs_by(lambda g: bool(refs_by_t(g, is_line)) and bool(g["dates"]))
    if headers and f["email"] and not f["quantity"]:
        # people-like records (e-mail addresses) referenced by order headers; names alone do not make a customer (a branch,
        # a category or a product also has names)
        out.append(("customer", 0.85, [f"referenced by order headers {', '.join(headers)}", "has e-mail addresses"]))
    elif headers and f["labels"] and not f["quantity"]:
        out.append(("customer", 0.45, [f"referenced by order headers {', '.join(headers)}", "has near-unique names (no e-mail): "
                                       "could also be a branch, channel or other dimension"]))
    if f["self_ref"] and (f["labels"] or f["email"]) and f["money"]:
        out.append(("employee", 0.75, ["records point to other records of the same table (a reporting hierarchy)",
                                       f"amount per person ({', '.join(f['money'])})"]))
    elif f["money"] and lc["outcome"] and (f["labels"] or f["email"]) and not f["quantity"]:
        out.append(("employee", 0.55, [f"amount per record ({', '.join(f['money'])}) and an optional end date ({', '.join(lc['outcome'])})"]))
    parents_order = [t for t in f["out_tables"] if t in F and refs_by_t(F[t], is_line)]
    if parents_order and lc["intermediate"] and lc["outcome"]:
        out.append(("shipment", 0.85, [f"references order headers {', '.join(parents_order)}",
                                       f"date lifecycle {', '.join(lc['earliest'])} -> {', '.join(lc['intermediate'])} -> "
                                       f"{', '.join(lc['outcome'])} (the last only for some rows)"]))
    if parents_order and lc["scheduled"] and f["money"]:
        ev = [f"references order headers {', '.join(parents_order)}", f"a date at a fixed offset ({', '.join(lc['scheduled'])}: due date)",
              f"amount ({', '.join(f['money'])})"]
        if f["currency"]:
            ev.append(f"currency codes ({', '.join(f['currency'])})")
        out.append(("invoice", 0.85, ev))
    invoices = [t for t in f["out_tables"] if t in F and F[t]["lifecycle"]["scheduled"] and F[t]["money"]]
    if f["money"] and (invoices or f["signed_money"] or f["vocab"] & PAY_METHODS) and f["dates"] and len(f["out_tables"]) <= 2:
        ev = []
        if invoices:
            ev.append(f"references invoice-like records {', '.join(invoices)}")
        if f["signed_money"]:
            ev.append(f"amounts include negatives (refunds) ({', '.join(f['signed_money'])})")
        if f["vocab"] & PAY_METHODS:
            ev.append("payment methods: " + ", ".join(sorted(f["vocab"] & PAY_METHODS)))
        out.append(("payment", 0.5 + 0.15 * len(ev), ev))
    if lc["outcome"] and f["dates"] and f["vocab"] & CASE_STATES and not f["money"]:
        out.append(("support ticket / case", 0.75, [f"opened {', '.join(lc['earliest']) or '?'}, closed {', '.join(lc['outcome'])} "
                                                     "(empty while open)", "status values: " + ", ".join(sorted(f["vocab"] & CASE_STATES))]))
    shipments = refs_by(lambda g: bool(g["lifecycle"]["intermediate"] and g["lifecycle"]["outcome"]))
    if shipments and f["kind"] in ("entity", "lookup") and f["rows"] <= 1000 and not f["money"]:
        out.append(("warehouse / location", 0.6, [f"small table referenced by shipment-like records {', '.join(shipments)}"]))
    if f["currency"] and f["kind"] == "lookup":
        out.append(("currency", 0.85, ["keys are ISO currency codes"]))
    ccy_refs = [t for t in f["out_tables"] if t in F and F[t]["currency"] and F[t]["kind"] == "lookup"]
    if (f["currency"] or ccy_refs) and f["dates"] and (f["fraction"] or f["money"]) and len(f["cols"]) <= 4 and not f["in_tables"]:
        out.append(("exchange rate", 0.6, ["a currency, a date and a rate per row"]))
    if f["vocab"] & TIERS:
        out.append(("loyalty / membership", 0.6, ["tier values: " + ", ".join(sorted(f["vocab"] & TIERS))]))
    if f["money"] and lc["outcome"] and f["dates"] and len(f["out_tables"]) == 1 and not f["vocab"] and len(f["cols"]) <= 5:
        out.append(("price history", 0.55, [f"validity interval {', '.join(lc['earliest'])} .. {', '.join(lc['outcome'])} with an amount"]))
    if f["quantity"] and f["dates"] and len(f["out_tables"]) >= 2 and not f["money"]:
        out.append(("stock / inventory snapshot", 0.55, [f"quantity per date and {len(f['out_tables'])} referenced tables"]))
    if f["kind"] == "log" or (len(f["vocab"]) <= 6 and f["dates"] and not f["out_tables"] and not f["in_tables"] and f["rows"] > 1000):
        out.append(("event / audit log", 0.5, ["dated records, neither referencing nor referenced"]))
    return out


def describe(schema, states: dict, rels: list, lifecycles: dict) -> dict:
    """{table: card}; card = {"concept", "confidence", "alternatives", "evidence", "column_types", "text"}."""
    solid = [r for r in rels if not r.get("condition") and not r.get("ambiguous") and r.get("strength") != "weak"]
    F = {}
    for t, st in states.items():
        info = schema.tables.get(t) or {}
        F[t] = table_features(t, info, (st.get("profile") or {}).get("columns") or {}, st.get("semantics") or {}, solid,
                              lifecycles.get(t) or {})
    cards = {}
    for t, f in F.items():
        cands = sorted(_archetypes(f, F), key=lambda x: -x[1])
        concept, conf, ev = (cands[0] if cands else (None, 0.0, []))
        alts = [c for c, s, _ in cands[1:] if s >= conf - 0.15]
        bits = []
        if concept:
            bits.append(f"data evidence suggests: {concept}" + (f" (or: {', '.join(alts)})" if alts else ""))
        if f["kind"]:
            bits.append(f"{f['kind']} table, {f['rows']} rows")
        tv = {}
        for c, (ty, why) in f["types"].items():
            tv.setdefault(ty, []).append(c)
        bits.append("value types: " + "; ".join(f"{ty} ({', '.join(cs[:4])})" for ty, cs in sorted(tv.items())))
        lcs = f["lifecycle"]
        if any(lcs.values()):
            bits.append("date lifecycle: " + ", ".join(f"{k} {'/'.join(v)}" for k, v in lcs.items() if v))
        if f["vocab"]:
            bits.append("category values: " + ", ".join(sorted(f["vocab"])[:14]))
        if f["out_tables"]:
            bits.append("references: " + ", ".join(sorted(f["out_tables"])))
        if f["in_tables"]:
            bits.append("referenced by: " + ", ".join(sorted(f["in_tables"])[:8]))
        cards[t] = {"concept": concept, "confidence": round(conf, 2), "alternatives": alts, "evidence": ev,
                    "column_types": {c: {"type": ty, "evidence": why} for c, (ty, why) in f["types"].items()},
                    "text": "; ".join(bits)}
    return cards
