"""Stage 9 - The database knowledge model, and its use by the rest of DATAPILOT.

`build(km)` assembles stages 1-8 into one model:
  tables:        kind, business concept (with tier, alternatives, evidence), rows, business rules, and per column: role, value
                 type, a DATA-DERIVED meaning phrase (what the values are: "e-mail address", "date the record was created
                 (first in its lifecycle)", "completion date - empty while not completed", "status: open / shipped / ...",
                 "reference to <table> (<concept>)"), its tier and evidence;
  relationships: the validated references (declared + data-inferred) in the index's relationship format, with data tiers;
  rules:         stage-7 rules (net value expressions, negative states, pending outcomes, current rows, value variants).
`apply_to_states(model, states)` writes the model into the index states with DATA PRIORITY: the data meaning, role and table
concept replace name-derived readings (kept as `name_reading`); name readings are used only where the data says nothing
(stage 10, core/understanding/names.py). Everything downstream - knowledge documents and embeddings (retrieval and ranking by
meaning), table / column selection, join paths, date / measure selection, the SQL generator's schema context and the answer
explanation - reads these states, so the data understanding reaches the whole question-answering pipeline without any
"show the whole schema" shortcut."""
from __future__ import annotations

SOLID = ("observed", "strong", "supported")


def build(km: dict) -> dict:
    M = km["meaning"]
    B = km.get("business") or {}
    rels = [r for r in km["relations"]["declared"] + km["relations"]["inferred"]]
    concept_of = {t: (c or {}).get("value") for t, c in M["concepts"].items()}
    by_child = {}
    for r in rels:
        if r.get("data_tier") in SOLID:
            for c in r.get("child_columns") or [r["child_column"]]:
                by_child.setdefault((r["child_table"], c), r)
    tables = {}
    for t, cols in M["columns"].items():
        rules = (B.get(t) or {}).get("rules", [])
        life = (B.get(t) or {}).get("lifecycle", {})
        lc_rule = next((r for r in rules if r["kind"] == "lifecycle_order"), None)
        chain = lc_rule["columns"] if lc_rule else []
        pending = {c for r in rules if r["kind"] == "outcome_pending" for c in r["columns"]}
        status_dates = {r["columns"][1]: r for r in rules if r["kind"] == "status_implies_date"}
        variants = {r["columns"][0]: r for r in rules if r["kind"] == "value_variants"}
        negstate = {r["columns"][0]: r for r in rules if r["kind"] == "negative_state"}
        negamt = {r["columns"][0] for r in rules if r["kind"] == "negative_amount"}
        concept = concept_of.get(t) or "record"
        out = {}
        for c, role in cols.items():
            vt = ((((km["patterns"].get(t) or {}).get(c) or {}).get("value_type")) or {}).get("value")
            phrase = _phrase(t, c, role.get("value"), vt, concept, by_child.get((t, c)), concept_of, chain, pending, status_dates, life,
                             variants.get(c), negstate.get(c), c in negamt, km["profiles"].get(t) or {})
            out[c] = {"role": role.get("value") or "unknown", "value_type": vt, "meaning": phrase, "confidence": role.get("confidence"),
                      "tier": role.get("tier"), "evidence": role.get("evidence", [])}
        cc = M["concepts"].get(t) or {}
        tables[t] = {"kind": (M["table_kinds"].get(t) or {}).get("value"), "kind_tier": (M["table_kinds"].get(t) or {}).get("tier"),
                     "concept": cc.get("value"), "concept_tier": cc.get("tier"), "concept_confidence": cc.get("confidence"),
                     "concept_alternatives": cc.get("alternatives", []), "concept_evidence": cc.get("evidence", []),
                     "rows": (km["structure"]["tables"].get(t) or {}).get("rows"), "columns": out, "rules": rules,
                     "card": _card(t, cc, M["table_kinds"].get(t) or {}, out, rules, M["features"].get(t) or {})}
    return {"tables": tables, "relationships": [_as_index_rel(r) for r in rels], "names_hidden": km["relations"].get("names_hidden"),
            "validation": (km.get("validation") or {}).get("summary"), "timings": km.get("timings")}


def _phrase(t, c, role, vt, concept, rel, concept_of, chain, pending, status_dates, life, variants, negstate, negamt, prof) -> str | None:
    p = (prof.get("columns") or {}).get(c) or {}
    if role == "identifier":
        return f"identifier of the {concept}"
    if role == "foreign_key" and rel:
        pc = concept_of.get(rel["parent_table"])
        s = f"reference to {rel['parent_table']}" + (f" ({pc})" if pc else "")
        if rel.get("condition"):
            s += f", only when {rel['condition']['column']} in {rel['condition']['values']}"
        return s
    if role in ("date", "datetime"):
        e = life.get(c) or {}
        bits = []
        if c in status_dates:
            vals = sorted(status_dates[c].get("predicate", "").split("IN")[-1].strip(" ()").replace("'", "").split(", "))
            bits.append(f"date of the {'/'.join(v.lower() for v in vals)} event")
        if e.get("scheduled"):
            bits.append("planned / due date at a fixed offset (not an event that happened)")
        elif c in pending:
            bits.append("completion / end date; empty while the event has not happened (open, active, pending)")
        elif chain and chain[0] == c or e.get("earliest"):
            bits.append(f"date the {concept} was created / placed / started (first date of each row)")
        elif e.get("intermediate") or (chain and c in chain[1:-1]):
            bits.append("intermediate step date (between creation and completion)")
        elif chain and c == chain[-1]:
            bits.append("latest date of each row's lifecycle")
        return "; ".join(bits) or "date"
    if role == "status" or role == "category":
        vals = [str(v[0]) for v in (p.get("top_values") or [])[:8]]
        s = ("status" if role == "status" else "category") + (": " + ", ".join(vals) if vals and not p.get("sensitive") else "")
        if variants:
            s += "; spelled several ways - compare with LOWER(TRIM())"
        if negstate:
            s += "; values marking cancelled / void rows: " + negstate["predicate"].split("IN")[-1].strip()
        return s
    if role == "monetary_amount":
        return "monetary amount" + ("; negative values are refunds / reversals" if negamt else "")
    return {"quantity": "quantity / count of units", "percentage": "fraction or percentage (0..1)", "measure": "numeric measure",
            "flag": "yes / no flag", "code": "code / external identifier", "email": "e-mail address", "phone": "phone number",
            "url": "web address", "name": "name / label", "description": "free-text description"}.get(role)


def _card(t, cc, kind, cols, rules, f) -> str:
    bits = []
    if cc.get("value"):
        bits.append(f"{cc['value']}" + (f" (or {', '.join(a for a in cc.get('alternatives', []) if a)})" if cc.get("alternatives") else "")
                    + f" [{cc.get('tier')}]")
    if kind.get("value"):
        bits.append(f"{kind['value']} table, {f.get('rows')} rows")
    roles = {}
    for c, v in cols.items():
        if v["meaning"]:
            roles.setdefault(v["meaning"], []).append(c)
    bits.append("; ".join(f"{c}: {m}" for m, cs in list(roles.items())[:14] for c in cs[:1]))
    for r in rules:
        if r["kind"] in ("line_value", "derived_measure", "validity_interval", "negative_amount", "duplicate_entities"):
            bits.append(r["value"])
    return ". ".join(b for b in bits if b)


def _as_index_rel(r: dict) -> dict:
    tier = r.get("data_tier")
    conf = float(r.get("data_confidence") if r.get("data_confidence") is not None else r.get("confidence") or 0)
    out = {k: v for k, v in r.items() if k not in ("data_evidence",)}
    out["confidence"] = round(conf, 3)
    out["strength"] = "strong" if tier in ("observed", "strong") else "supported" if tier == "supported" else "weak"
    if out.get("kind") != "verified" and not out.get("human_confirmed"):
        # The index tier gates financial use. The relationship engine grants "strong" only with name evidence, which stage 5
        # hides on purpose; here the tier comes from the data: exact orphan check (stage 8), coverage, sample size, type fit.
        # Coincidence-prone, ambiguous and merely supported references stay unapproved for financial use.
        data_strong = tier in ("observed", "strong") and not r.get("coincidence_prone") and not r.get("ambiguous")
        out["tier"] = "strong" if data_strong else "weak" if tier == "supported" else "candidate"
        out["financial_use_allowed"] = data_strong
        out["approval_status"] = ("not required (strong data evidence); a data steward may still confirm it" if data_strong
                                  else "approval required for financial use")
        out["risks"] = [x for x in (r.get("risks") or []) if not (data_strong and str(x).startswith("value overlap only"))]
        if data_strong:
            out["verification_status"] = "validated against the data (exact check), not declared"
    out["evidence"] = list(r.get("evidence") or []) + [f"data: {e}" for e in r.get("data_evidence") or []]
    out.setdefault("provenance", {})["understanding"] = {"stage": 5, "tier": tier, "names_hidden": True}
    return out


KIND_TEXT = {"transaction": "event / transaction records", "entity": "entity records", "lookup": "lookup list",
             "bridge": "link table", "log": "log records"}


def uninformative(text, name: str = "", hedged_is_empty: bool = True) -> bool:
    """A name reading that carries nothing: empty, 'unclear ...', the identifier itself, or - when `hedged_is_empty` - a hedged
    'possibly ...' guess. Where the schema's names carry real words, a hedged reading of a name ('possibly cargo manifest') is
    information (it is what lexical retrieval matches on); where they are internal codes it is noise."""
    s = str(text or "").strip().lower()
    prefixes = ("unclear", "possibly", "unknown") if hedged_is_empty else ("unclear", "unknown")
    return (not s or s.startswith(prefixes) or s == str(name or "").lower()
            or s.replace(" ", "_") == str(name or "").lower())


def names_carry_words(model: dict) -> bool:
    """The schema-level test used for data-first retrieval (core.rag.retriever.names_uninformative), on the model's own tables."""
    from core.rag import retriever
    return not retriever.names_mute_for(tuple(sorted((t, c) for t, tm in model.get("tables", {}).items()
                                                     for c in (tm.get("columns") or {}))))


def structural_summary(tm: dict) -> str:
    """'event / transaction records: references pd94t, pc58p; 2 dates; status (WAIT, READY, DONE)' from the data model."""
    cols = tm.get("columns") or {}
    refs = sorted({m.split("reference to ", 1)[1].split(" ")[0].split(",")[0] for m in (c.get("meaning") or "" for c in cols.values())
                   if m.startswith("reference to ")})
    dates = [c for c, v in cols.items() if v.get("role") in ("date", "datetime")]
    money = [c for c, v in cols.items() if v.get("role") == "monetary_amount"]
    qty = [c for c, v in cols.items() if v.get("role") in ("quantity", "count", "measure")]
    status = [v.get("meaning") for v in cols.values() if v.get("role") in ("status", "category") and v.get("meaning")]
    bits = []
    if refs:
        bits.append("references " + ", ".join(refs[:4]))
    if money:
        bits.append(f"{len(money)} monetary amount(s)")
    if qty:
        bits.append(f"{len(qty)} quantity / measure column(s)")
    if dates:
        bits.append(f"{len(dates)} date(s)")
    if status:
        bits.append(status[0][:60])
    return KIND_TEXT.get(tm.get("kind"), f"{tm.get('kind')} records") + (": " + "; ".join(bits) if bits else "")


def apply_to_states(model: dict, states: dict) -> None:
    """Data priority: the data meaning, role and concept replace the name reading (kept as `name_reading`)."""
    hedged_is_empty = not names_carry_words(model)
    for t, tm in model["tables"].items():
        if t not in states:
            continue
        sem = states[t].setdefault("semantics", {})
        tab = sem.setdefault("table", {})
        if tab.get("source") != "verified":
            if tm["concept"] and tm["concept_tier"] in ("strong", "supported"):
                if tab.get("meaning") and tm["concept"] not in str(tab.get("meaning")).lower():
                    tab["name_reading"] = tab.get("meaning")
                alts = [a for a in tm["concept_alternatives"] if a]
                tab["meaning"] = tm["concept"] + (f" (or {', '.join(alts)})" if alts else "")
                tab["confidence"] = tm["concept_confidence"]
                tab["uncertain"] = False   # supported (>= 0.5) concepts were 17/18 correct on development data
                tab["source"] = "data"
                tab.setdefault("evidence", []).extend(["data: " + e for e in tm["concept_evidence"]])
            elif tm["kind"] and uninformative(tab.get("meaning"), t, hedged_is_empty):
                # no supported business concept and a name that says nothing: the header states what the data shows (the kind of
                # table and what it holds) instead of "unclear (name fragment ...)"; still marked uncertain
                if tab.get("meaning"):
                    tab["name_reading"] = tab.get("meaning")
                tab["meaning"] = structural_summary(tm)
                tab["confidence"] = min(0.5, float(tm.get("kind_confidence") or 0.5))
                tab["uncertain"] = True
                tab["source"] = "data"
                tab.setdefault("evidence", []).append("data: table kind and contents (no business concept was supported)")
            if tm["kind"]:
                tab["kind"] = tm["kind"]
        tab["data_card"] = {"text": tm["card"], "concept": tm["concept"], "tier": tm["concept_tier"], "rules": [
            {k: r.get(k) for k in ("kind", "columns", "predicate", "expression", "normalize", "value")} for r in tm["rules"]]}
        tab["description"] = ((tab.get("description") or "").split(" Data evidence:")[0] + " Data evidence: " + tm["card"]).strip()
        cols = sem.setdefault("columns", {})
        for c, cm in tm["columns"].items():
            e = cols.setdefault(c, {})
            if e.get("source") == "verified":
                continue
            if cm["role"] != "unknown" and cm["tier"] in ("observed", "strong", "supported"):
                if e.get("role") and e.get("role") != cm["role"]:
                    e["name_role"] = e.get("role")
                e["role"] = cm["role"]
                e["confidence"] = cm["confidence"]
                e["uncertain"] = False      # data roles in the supported band were 30/33 correct on development data
            if cm["meaning"]:
                if e.get("meaning") and cm["meaning"] not in str(e.get("meaning")):
                    e["name_reading"] = e.get("meaning")
                e["meaning"] = cm["meaning"]
                e["source"] = "data"
            e.setdefault("evidence", []).extend(["data: " + x for x in cm["evidence"]])
