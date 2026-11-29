"""Stage 6 - Semantic understanding from data evidence (no names).

Built only on stages 1-5:
  - COLUMN ROLES: identifier, foreign_key, code, date / datetime, monetary_amount, quantity, measure, percentage, category, status,
    flag, name, description, email, phone, url, text - from value types (stage 3), keys / sequences / formulas (stage 4) and
    relationships (stage 5). A key-part counter (line 1..n) is an identifier; an integer that takes part in a formula is a
    quantity; a few small integers without a formula is a category; ambiguous cases say so;
  - TABLE KINDS: lookup, entity, transaction, bridge, log - from row count, keys, references in / out, dates and measures;
  - BUSINESS CONCEPTS (customer, product, sales order, order line, shipment, invoice, payment, employee, ...): generic
    signatures over the relationship graph and the data (a header whose lines carry quantity x price; people-like records with
    e-mail addresses referenced by order headers; a dated document at a fixed offset with an amount and a currency = invoice).
    Every concept carries evidence, a confidence and its alternatives. Values such as status words are DATA, not names.
Nothing here reads a table or column name."""
from __future__ import annotations

from core.rag.data_semantics import CASE_STATES, ISO_COUNTRY, ISO_CURRENCY, ORDER_STATES, PAY_METHODS, TIERS
from core.understanding.common import claim

SOLID = ("observed", "strong", "supported")
PERSON_DATA = {"email", "phone", "personal_data"}


def _vt(patterns, t, c):
    return (((patterns.get(t) or {}).get(c) or {}).get("value_type") or {}).get("value")


def understand(schema, structure, profiles, patterns, crosscol, relations, lifecycle: dict | None = None) -> dict:
    rels = [r for r in relations["declared"] + relations["inferred"] if r.get("data_tier") in SOLID]
    lifecycle = lifecycle or {}
    child_cols, parent_cols = {}, {}
    for r in rels:
        for c in (r.get("child_columns") or [r["child_column"]]):
            child_cols.setdefault((r["child_table"], c), []).append(r)
        for c in (r.get("parent_columns") or [r["parent_column"]]):
            parent_cols.setdefault((r["parent_table"], c), []).append(r)
    cols_out, kinds, feats = {}, {}, {}
    for t, info in schema.tables.items():
        if info.get("kind") != "table":
            continue
        cc = crosscol.get(t) or {}
        formula_cols = set()
        for d in cc.get("derived", []):
            formula_cols |= {w for w in d["formula"].replace("(", " ").replace(")", " ").split() if w in {c["name"] for c in info["columns"]}}
            formula_cols.add(d["column"])
        keys = [k for k in cc.get("keys", []) if not k.get("accidental")]
        single = [k["value"][0] for k in keys if len(k["value"]) == 1]
        comp = [k["value"] for k in keys if len(k["value"]) > 1]
        ident = _identifier(t, info, single, parent_cols, patterns, structure)
        roles = {}
        for c in info["columns"]:
            roles[c["name"]] = _role(t, c["name"], ident, single, comp, formula_cols, child_cols, patterns, profiles, cc)
        cols_out[t] = roles
        feats[t] = _features(t, info, roles, structure, patterns, profiles, rels, cc, lifecycle.get(t) or {})
    for t, f in feats.items():
        kinds[t] = _kind(f, relations)
        f["kind"] = kinds[t]["value"]
    concepts = {t: _concept(f, feats) for t, f in feats.items()}
    for _ in range(2):   # second pass: a table's role among neighbours whose concept is established (graph propagation)
        _propagate(concepts, feats, links=False)
    _propagate(concepts, feats, links=True)   # link tables last, once both partners are known
    return {"columns": cols_out, "table_kinds": kinds, "concepts": concepts, "features": {t: _public(f) for t, f in feats.items()}}


# ------------------------------------------------------------------------------------------------------------ column roles
def _identifier(t, info, single, parent_cols, patterns, structure):
    ref = [c for c in single if (t, c) in parent_cols]
    if ref:
        return max(ref, key=lambda c: len(parent_cols[(t, c)]))
    decl = [c for c in (structure["tables"].get(t) or {}).get("declared_pk") or [] if c in single]
    if decl:
        return decl[0]
    for want in ("integer_key_like", "code", "three_letter_code", "two_letter_code"):
        for c in single:
            if _vt(patterns, t, c) == want:
                return c
    return None


def _role(t, c, ident, single, comp, formula_cols, child_cols, patterns, profiles, cc):
    vt = _vt(patterns, t, c)
    tcols = [k for (tt, k) in child_cols if tt == t]
    vts = {k: _vt(patterns, t, k) for k in (((profiles.get(t) or {}).get("columns")) or {})}
    money_row = any(v in ("amount", "currency_amount", "decimal_measure") for v in vts.values())
    dated_ref_row = any(v in ("date", "datetime") for v in vts.values()) and len(tcols) >= 2
    p = ((profiles.get(t) or {}).get("columns") or {}).get(c) or {}
    distinct = (p.get("exact") or {}).get("distinct", p.get("distinct_count") or 0)
    if vt in ("date", "datetime"):
        return claim(vt, 0.95, ["values are dates"], stage=6)
    if (t, c) in child_cols:
        r = child_cols[(t, c)][0]
        why = f"values reference {r['parent_table']}.{r['parent_column']}" + (" (conditional)" if r.get("condition") else "")
        return claim("foreign_key", 0.9 if r.get("data_tier") in ("observed", "strong") else 0.7, [why], stage=6)
    if c == ident:
        return claim("identifier", 0.95, ["complete and unique; the table's key"], stage=6)
    in_comp = any(c in k for k in comp)
    seq = any(s["column"] == c for s in cc.get("sequences", []))
    if vt == "boolean":
        return claim("flag", 0.85, ["two values"], stage=6)
    if vt in ("amount", "currency_amount"):
        return claim("monetary_amount", 0.8, ["decimal amounts with at most two decimals"], stage=6)
    if vt == "fraction":
        return claim("percentage", 0.75, ["values between 0 and 1"], stage=6)
    if vt == "percentage":
        return claim("percentage", 0.85, ["values end with %"], stage=6)
    if vt == "decimal_measure":
        return claim("measure", 0.75, ["decimal values"], stage=6)
    if vt == "year":
        return claim("category", 0.7, ["a year (a period used to group rows)"], stage=6)
    if vt in ("integer_key_like", "integer_reference", "small_integer", "integer", "number"):
        if seq or (in_comp and vt in ("small_integer", "integer") and c not in formula_cols):
            return claim("identifier", 0.75, ["numbers rows inside a group: part of the composite key"], stage=6)
        if c in formula_cols:
            return claim("quantity", 0.85, ["takes part in a formula of this table (e.g. total = quantity x price)"], stage=6)
        if c in single or in_comp:
            return claim("code", 0.6, ["unique integer that is not the table's key"], stage=6)
        if money_row and c not in single and not in_comp:
            return claim("quantity", 0.65, ["a repeating integer next to amounts in the same row"], alternatives=["category", "code"], stage=6)
        if vt == "integer_reference" and dated_ref_row:
            return claim("quantity", 0.55, ["a repeating integer in a dated row that references other tables, itself referencing nothing"],
                         alternatives=["code", "foreign_key"], stage=6)
        if vt == "integer_reference":
            return claim("code", 0.55, ["many repeating integers that reference nothing verified: an identifier copy or code"],
                         alternatives=["foreign_key"], stage=6)
        if distinct and distinct <= 6:
            return claim("category", 0.6, [f"{distinct} small integer values"], alternatives=["quantity"], stage=6)
        return claim("quantity", 0.6, [f"{distinct} distinct non-negative integers"], alternatives=["measure", "code"], stage=6)
    if vt in ("code", "uuid"):
        return claim("code", 0.75 if c in single else 0.6, ["coded identifiers"], stage=6)
    if vt in ("category", "two_letter_code", "three_letter_code"):
        vocab = {str(v[0]).strip().lower() for v in p.get("top_values") or []}
        if vocab & (ORDER_STATES | CASE_STATES):
            return claim("status", 0.8, ["values are states: " + ", ".join(sorted(vocab & (ORDER_STATES | CASE_STATES))[:5])], stage=6)
        if c in single:
            return claim("code", 0.75, ["unique short codes"], stage=6)
        return claim("category", 0.8, [f"{distinct} repeated values"], stage=6)
    if vt in ("email", "phone", "url"):
        return claim(vt, 0.9, [f"values are {vt} values"], stage=6)
    if vt == "free_text":
        return claim("description", 0.7, ["long free text"], stage=6)
    if vt in ("label", "text", "personal_data"):
        return claim("name", 0.7, ["near-unique short text labels"], stage=6)
    return claim(None, 0.0, ["no usable value evidence"], stage=6)


# ------------------------------------------------------------------------------------------------------------- table kinds
def _features(t, info, roles, structure, patterns, profiles, rels, cc, lc):
    rv = {c: r["value"] for c, r in roles.items()}
    has = lambda *xs: [c for c, v in rv.items() if v in xs]  # noqa: E731
    out = [r for r in rels if r["child_table"] == t and r["parent_table"] != t]
    inn = [r for r in rels if r["parent_table"] == t and r["child_table"] != t]
    vocab = set()
    for c in has("category", "status"):
        vocab |= {str(v[0]).strip().lower() for v in (((profiles.get(t) or {}).get("columns") or {}).get(c) or {}).get("top_values") or []}
    neg = [c for c in has("monetary_amount") if ((((profiles.get(t) or {}).get("columns") or {}).get(c) or {}).get("min") or 0) < 0]
    vts = {c: _vt(patterns, t, c) for c in rv}
    return {"table": t, "rows": (structure["tables"].get(t) or {}).get("rows") or 0, "n_cols": len(rv), "roles": rv,
            "out": out, "out_tables": sorted({r["parent_table"] for r in out}), "in": inn,
            "in_tables": sorted({r["child_table"] for r in inn}), "self_ref": any(r["child_table"] == t == r["parent_table"] for r in rels),
            "conditional_out": [r for r in out if r.get("condition")],
            "keys": [k["value"] for k in cc.get("keys", []) if not k.get("accidental")],
            "money": has("monetary_amount"), "negative_money": neg, "quantity": has("quantity"), "fraction": has("percentage"),
            "measure": has("measure"), "dates": has("date", "datetime"), "names": has("name"), "email": has("email", "phone"),
            "codes": has("code"), "unique_names": [c for c in has("name") if (((((profiles.get(t) or {}).get("columns") or {}).get(c) or {})
                                                        .get("exact") or {}).get("distinct") or 0) >= 0.9 * max(1, (structure["tables"].get(t) or {}).get("rows") or 1)], "flags": has("flag"), "status": has("status"), "category": has("category"), "vocab": vocab,
            "currency": [c for c, v in vts.items() if v == "three_letter_code" and _domain(profiles, t, c) & ISO_CURRENCY],
            "country": [c for c, v in vts.items() if v == "two_letter_code" and _domain(profiles, t, c) & ISO_COUNTRY],
            "year": [c for c, v in vts.items() if v == "year"], "derived": cc.get("derived", []),
            "date_order": cc.get("date_order", []), "cat_date": cc.get("category_date_links", []), "lifecycle": lc}


def _domain(profiles, t, c):
    return {str(v[0]).strip().upper() for v in (((profiles.get(t) or {}).get("columns") or {}).get(c) or {}).get("top_values") or []}


def _kind(f, relations):
    ev = [f"{f['rows']} rows, {f['n_cols']} columns, references {len(f['out_tables'])} table(s), referenced by {len(f['in_tables'])}"]
    key_has_date = any(set(k) & set(f["dates"]) for k in f["keys"] if len(k) > 1)
    if f["rows"] <= 100 and f["n_cols"] <= 3 and (f["names"] or f["codes"]) and not f["dates"] and not f["money"]:
        return claim("lookup", 0.8, ev + ["a small code/label list"], stage=6)
    if f["in_tables"] and (f["unique_names"] or f["email"]) and len(f["in_tables"]) >= 2:
        return claim("entity", 0.8, ev + ["named records referenced by several tables"], stage=6)
    if key_has_date and (f["quantity"] or f["money"] or f["measure"]):
        return claim("transaction", 0.75, ev + ["measured rows keyed by references and a date (a snapshot or history)"], stage=6)
    # rows that record a lifecycle (two or more dates) or a dated amount are events, even when their references also happen to
    # form a key (a loan: copy, member, loan / due / return dates); a pure link table carries at most one date and no amount
    eventful = len(f["dates"]) >= 2 or (f["dates"] and (f["money"] or f["quantity"]))
    if any(b["table"] == f["table"] for b in relations.get("bridges", [])) and not eventful:
        return claim("bridge", 0.85, ev + ["its key is made of references to two tables"], stage=6)
    fk_cols = {c for c, v in f["roles"].items() if v == "foreign_key"}
    other = [c for c, v in f["roles"].items() if v not in ("foreign_key", "date", "datetime")]
    if len(fk_cols) >= 2 and len(other) <= 1 and not f["in_tables"] and not eventful and any(set(k) <= fk_cols | set(f["dates"]) for k in f["keys"] if len(k) > 1):
        return claim("bridge", 0.7, ev + ["references only, keyed by them"], stage=6)
    if f["rows"] <= 100 and f["n_cols"] <= 3 and (f["names"] or f["codes"]) and not f["dates"] and not f["money"]:
        return claim("lookup", 0.8, ev + ["a small code/label list"], stage=6)
    if f["conditional_out"] and not f["in_tables"] and f["dates"]:
        return claim("log", 0.7, ev + ["dated rows that point to several kinds of records"], stage=6)
    if not f["keys"] and not f["in_tables"] and not f["out_tables"]:
        return claim("log", 0.5, ev + ["no key, no verified links"], alternatives=["entity"], stage=6)
    if f["out_tables"] and (f["dates"] or f["money"] or f["quantity"]) and (not f["in_tables"] or f["dates"] and f["money"]
                                                                            or len(f["in"]) <= len(f["out"])):
        if not (f["names"] or f["email"]) or f["dates"] and (f["money"] or f["quantity"] or f["status"] or len(f["dates"]) >= 2):
            return claim("transaction", 0.75, ev + ["dated or measured rows referencing other tables"], stage=6)
    if f["dates"] and f["out_tables"] and (f["status"] or len(f["dates"]) >= 2) and not f["unique_names"] and not f["email"]:
        return claim("transaction", 0.7, ev + ["dated rows with a status or several dates, referencing other tables"], stage=6)
    if f["rows"] <= 100 and f["n_cols"] <= 4 and (f["names"] or f["codes"]) and not f["money"]:
        return claim("lookup", 0.65, ev + ["small list with labels"], alternatives=["entity"], stage=6)
    return claim("entity", 0.7, ev + ["keyed records with descriptive attributes"], stage=6)


# ---------------------------------------------------------------------------------------------------------------- concepts
def _concept(f, F):
    cands = []
    G = lambda t: F.get(t) or {}  # noqa: E731
    keyed_by_ref = lambda g: any(len(k) > 1 and any(g["roles"].get(c) == "foreign_key" for c in k) for k in g["keys"])  # noqa: E731
    is_line = lambda g: bool(g and (g["quantity"] or g["derived"]) and (g["money"] or g["fraction"])  # noqa: E731
                             and (len(g["out_tables"]) >= 2 or keyed_by_ref(g)))
    lines_of = lambda g: [t for t in g.get("in_tables", []) if is_line(G(t))]  # noqa: E731
    is_header = lambda g: bool(g and lines_of(g) and g["dates"] and max(G(t)["rows"] / max(1, g["rows"]) for t in lines_of(g)) <= 20)  # noqa: E731
    headers_in = [t for t in f["in_tables"] if is_header(G(t))]
    headers_out = [t for t in f["out_tables"] if is_header(G(t))]
    add = lambda c, s, ev, alts=(): cands.append((c, s, ev, list(alts)))  # noqa: E731

    if is_line(f) and any(is_header(G(t)) for t in f["out_tables"]):
        add("order line", 0.85, [f"quantity / amount per row referencing header {', '.join(t for t in f['out_tables'] if is_header(G(t)))} "
                                 f"and {len(f['out_tables']) - 1} other table(s)"])
    if is_header(f):
        ev = [f"header of line items {', '.join(lines_of(f))}"]
        s = 0.75
        if f["vocab"] & ORDER_STATES:
            s, ev = 0.88, ev + ["order states in the data: " + ", ".join(sorted(f["vocab"] & ORDER_STATES)[:5])]
        add("sales order", s, ev, ["purchase order"])
    if any(is_line(G(t)) for t in f["in_tables"]) and not is_header(f) and (f["money"] or f["names"] or f["codes"]):
        add("product", 0.8, [f"referenced by line items {', '.join(t for t in f['in_tables'] if is_line(G(t)))} far more often than a header",
                             "has a price-like amount" if f["money"] else "has labels / codes"], ["service"])
    if headers_in and (f["email"] or (f["names"] and f["codes"])) and not f["quantity"]:
        s = 0.88 if f["email"] else 0.65
        add("customer", s, [f"referenced by order headers {', '.join(headers_in)}"] + (["has e-mail / phone values"] if f["email"] else
                            ["has names and codes (no contact data)"]), ["supplier", "branch"])
    if f["self_ref"] and (f["names"] or f["email"]) and f["money"]:
        add("employee", 0.82, ["rows reference other rows of the same table (a reporting line)", "an amount per person (salary)"])
    elif f["self_ref"] and f["names"] and not f["money"] and f["n_cols"] <= 4:
        add("category / taxonomy", 0.75, ["rows reference other rows of the same table (a tree) and carry labels"], ["organisation unit"])
    if headers_out and len(f["dates"]) >= 3 and f["kind"] == "transaction":
        add("shipment", 0.8, [f"references order headers {', '.join(headers_out)}", f"{len(f['dates'])} dates in lifecycle order"])
    if headers_out and f["money"] and len(f["dates"]) >= 2 and (f["currency"] or [d for d in f["date_order"] if d["confidence"] >= 0.9]):
        add("invoice", 0.8 if f["currency"] else 0.65, [f"references order headers {', '.join(headers_out)}", "amount and two ordered dates"]
            + (["currency codes"] if f["currency"] else []))
    invoices = [t for t in f["out_tables"] if any(c[0] == "invoice" for c in _quick(G(t), F))]
    if f["money"] and f["dates"] and (invoices or f["negative_money"] or f["vocab"] & PAY_METHODS) and len(f["out_tables"]) <= 2:
        ev = ([f"references invoice-like records {', '.join(invoices)}"] if invoices else []) + \
             (["negative amounts (refunds)"] if f["negative_money"] else []) + \
             (["payment methods: " + ", ".join(sorted(f["vocab"] & PAY_METHODS))] if f["vocab"] & PAY_METHODS else [])
        add("payment", min(0.9, 0.5 + 0.15 * len(ev)), ev)
    lines_out = [t for t in f["out_tables"] if is_line(G(t))]
    if lines_out and f["money"] and f["dates"] and not f["in_tables"]:
        add("return / refund", 0.7, [f"references order lines {', '.join(lines_out)} with an amount and a date"] +
            (["approval flag"] if f["flags"] else []))
    if f["vocab"] & CASE_STATES and len(f["dates"]) >= 2 and not f["money"]:
        add("support ticket", 0.8, ["case states in the data: " + ", ".join(sorted(f["vocab"] & CASE_STATES)[:5]), "opened / closed dates"])
    if f["currency"] and f["kind"] == "lookup":
        add("currency", 0.9, ["keys are ISO currency codes"])
    ccy_ref = [t for t in f["out_tables"] if G(t).get("currency") and G(t).get("kind") == "lookup"]
    if (f["currency"] or ccy_ref) and f["dates"] and (f["fraction"] or f["measure"] or f["money"]) and f["n_cols"] <= 4 and not f["in_tables"]:
        add("exchange rate", 0.75, ["a currency, a date and a rate per row"])
    if f["vocab"] & TIERS:
        add("loyalty account", 0.7, ["tier values: " + ", ".join(sorted(f["vocab"] & TIERS))], ["membership"])
    if (f["money"] or f["measure"]) and len(f["dates"]) == 2 and len(f["out_tables"]) == 1 and f["n_cols"] <= 5 and not f["in_tables"]:
        add("price history", 0.65, ["a validity interval with an amount for one referenced record"])
    if f["quantity"] and f["dates"] and len(f["out_tables"]) >= 2 and not f["money"]:
        add("stock snapshot", 0.7, [f"quantity per date for {len(f['out_tables'])} referenced tables"], ["inventory movement"])
    if f["year"] and f["money"] and f["out_tables"] and not f["dates"]:
        add("budget / plan", 0.7, ["an amount per year and referenced record"])
    if f["kind"] == "log":
        add("event / audit log", 0.6 if f["conditional_out"] else 0.45, ["dated records pointing to several kinds of records"]
            if f["conditional_out"] else ["no key and no verified links: a log, export or stale copy"], ["export / copy"])
    bridges_in = [t for t in f["in_tables"] if G(t).get("kind") == "bridge"]
    if f["kind"] in ("lookup", "entity") and not cands and f["in_tables"]:
        partners = sorted({p for b in bridges_in for p in G(b)["out_tables"] if p != f["table"]})
        add("reference data", 0.4, [f"referenced by {', '.join(f['in_tables'][:4])}"] + ([f"linked many-to-many to {', '.join(partners)}"]
                                    if partners else []), ["region", "branch", "department", "tag", "warehouse", "carrier"])
    if not cands:
        return claim(None, 0.0, ["no business signature matches the data"], stage=6)
    cands.sort(key=lambda x: -x[1])
    c, s, ev, alts = cands[0]
    alts = alts + [x[0] for x in cands[1:] if x[1] >= s - 0.1]
    return claim(c, s, ev, ambiguous=s < 0.5, alternatives=alts, stage=6)


def _quick(g, F):
    """Concept candidates of another table without recursion into payments (used to find invoices)."""
    if not g:
        return []
    out = []
    headers = [t for t in g.get("out_tables", []) if F.get(t) and any(
        F.get(x) and (F[x]["quantity"] or F[x]["derived"]) and (F[x]["money"] or F[x]["fraction"]) and len(F[x]["out_tables"]) >= 2
        for x in F[t]["in_tables"])]
    if headers and g["money"] and len(g["dates"]) >= 2:
        out.append(("invoice", 0.7))
    return out


def _public(f):
    return {k: v for k, v in f.items() if k not in ("out", "in", "conditional_out", "derived", "date_order", "cat_date")}


# --------------------------------------------------------------------------------------------------- neighbour propagation
def _is_link(f) -> bool:
    return f.get("kind") == "bridge" or (len(f["out_tables"]) == 2 and not f["in_tables"] and f["dates"] and not f["money"]
                                        and not f["quantity"] and f["n_cols"] <= 5)


def _propagate(concepts: dict, F: dict, links: bool = False) -> None:
    """Concepts of reference data and link tables follow from the established concepts of their neighbours (generic shapes of
    an operational database; never from names). Only tables without a supported concept are filled, at moderate confidence,
    with the evidence naming the neighbours it relies on."""
    known = {t: c["value"] for t, c in concepts.items() if c.get("value") and c.get("tier") in ("strong", "supported")}
    has = lambda ts, *cs: [t for t in ts if known.get(t) in cs]  # noqa: E731
    for t, f in F.items():
        cur = concepts.get(t) or {}
        if cur.get("tier") in ("strong", "supported") or _is_link(f) != links:
            continue
        ins, outs, kind = f["in_tables"], f["out_tables"], f.get("kind")
        kind = "bridge" if links else kind
        bridges_in = [b for b in ins if F.get(b) and _is_link(F[b])]
        partners = {p for b in bridges_in for p in F[b]["out_tables"] if p != t}
        res = None
        if kind == "bridge" and len(outs) >= 2:
            a, b = (known.get(x) for x in outs[:2])
            if a and b:
                res = (f"{a} - {b} link", 0.7, [f"links {outs[0]} ({a}) and {outs[1]} ({b}) many-to-many"]
                       + ([f"with dates {', '.join(f['dates'])} (a membership / assignment history)"] if f["dates"] else []))
            elif len(outs) == 1 or a or b:
                x = a or b
                res = (f"{x} link", 0.5, [f"links {x} records to {outs[1] if a else outs[0]}"]) if x else None
        elif kind == "bridge" and len(outs) == 1 and known.get(outs[0]):
            res = (f"{known[outs[0]]} line link", 0.55, [f"references {outs[0]} ({known[outs[0]]}) through a composite key"])
        elif has(ins, "shipment") and has(ins, "stock snapshot"):
            res = ("warehouse", 0.8, [f"referenced by shipments {', '.join(has(ins, 'shipment'))} and stock snapshots"])
        elif has(ins, "shipment") and kind == "lookup" and f["codes"] or has(ins, "shipment") and kind == "lookup":
            res = ("carrier / shipping method", 0.6, [f"small list referenced by shipments {', '.join(has(ins, 'shipment'))}"], ["warehouse"])
        elif has(ins, "sales order") and not f["email"] and f["unique_names"] and not has(ins, "order line"):
            res = ("branch / sales location", 0.6, [f"named records referenced by order headers {', '.join(has(ins, 'sales order'))}, "
                                                    "without contact data"], ["sales channel", "customer"])
        elif kind == "lookup" and len([x for x in ins if (F.get(x) or {}).get("kind") in ("entity", "lookup")]) >= 2:
            res = ("region / area", 0.55, [f"small list referenced by several master tables ({', '.join(ins)})"], ["category", "segment"])
        elif partners and has(partners, "customer") and f["dates"] and (f["money"] or len(f["dates"]) >= 2):
            res = ("campaign / promotion", 0.65, ["linked many-to-many to customers", "has a validity interval" +
                                                  (" and a budget amount" if f["money"] else "")], ["event", "program"])
        elif partners and has(partners, "product") and (f["country"] or f["unique_names"]):
            res = ("supplier", 0.65, ["linked many-to-many to products" + (" with a cost" if any(F[b]["money"] for b in bridges_in) else "")]
                   + (["has country codes"] if f["country"] else []), ["manufacturer", "brand"])
        elif partners and has(partners, "support ticket") and kind == "lookup":
            res = ("tag / label", 0.6, ["small list linked many-to-many to support tickets"], ["category"])
        elif bridges_in and kind == "lookup" and any((F.get(b) or {}).get("dates") for b in bridges_in) and has(partners, "employee"):
            res = ("department / organisation unit", 0.6, ["small list that employees are assigned to over time"], ["team", "project"])
        elif has(ins, "product") and f["self_ref"] or has(ins, "product") and kind == "lookup":
            res = ("product category", 0.6, [f"referenced by products {', '.join(has(ins, 'product'))}"], ["brand"])
        if res:
            c, conf, ev, *alts = res
            concepts[t] = claim(c, conf, ev, alternatives=(alts[0] if alts else []) + ([cur["value"]] if cur.get("value") else []), stage=6)
