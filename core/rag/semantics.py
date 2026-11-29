"""Semantic database understanding. Produces, for every table and column, a
hypothesis about its business meaning with a confidence, evidence and source:

  verified     - the database itself says so (a table/column comment)
  heuristic    - derived locally from names, types, keys and value statistics
  ai_inferred  - proposed by the LLM from the verified metadata and profile

Nothing here is a fact about the business; low-confidence items are kept
flagged as uncertain instead of being resolved by guessing."""
from __future__ import annotations

import logging
import re

from core import llm_engine
from core.rag import abbrev, financial_columns, concepts, lexicon, open_semantics

log = logging.getLogger("datapilot.rag")

UNCERTAIN_BELOW = 0.5
PROMPT_CHAR_BUDGET = 12000
# Output sizing for the semantic JSON answer (rough token estimates per table and per listed column) and the completion budget
# for that call, which also covers a reasoning model's hidden reasoning tokens.
OUTPUT_TOKENS_PER_TABLE = 60
OUTPUT_TOKENS_PER_COLUMN = 28
OUTPUT_TOKEN_BUDGET = 1800
SEMANTIC_MAX_COMPLETION_TOKENS = 6000
MAX_PROMPT_COLUMNS = 60
ROLES = {
    "identifier", "foreign_key", "monetary_amount", "quantity", "date", "datetime", "flag", "category",
    "status", "name", "description", "text", "email", "phone", "address", "percentage", "count", "code",
    "url", "measure", "unknown",
}
_MONEY = {"amount", "price", "total", "cost", "salary", "fee", "revenue", "balance", "tax", "discount",
          "payment", "wage", "income", "expense", "charge", "sales", "profit", "budget"}
_QTY = {"quantity", "unit", "units", "stock", "inventory"}
_ID = {"identifier", "number", "key", "code", "reference", "sequence"}
_FLAG = {"flag", "indicator", "active", "enabled", "deleted", "is", "has"}
_STATUS = {"status", "state", "stage"}
_CATEGORY = {"type", "category", "class", "group", "kind", "level", "grade"}
_TEXTY = {"description", "comment", "note", "remark", "text", "message", "body", "detail", "summary"}
_NAMEY = {"name", "title", "label"}
_GENERIC_WORDS = {"misc", "data", "info", "temp", "tmp", "other", "main", "general", "stuff", "test", "new", "old",
                  "table", "item", "value", "field", "record", "entry", "col", "column", "var", "attr"}
_TABLE_KIND_LOOKUP = {"type", "status", "category", "code", "lookup", "reference", "language", "country"}


def _token_confidence(name: str) -> tuple[float, list[str]]:
    tokens = lexicon.identifier_tokens(name)
    if not tokens:
        return 0.2, []
    evidence, scores = [], []
    for tok in tokens:
        if tok in lexicon.ABBREVIATIONS:
            scores.append(0.75)
            evidence.append(f"name token '{tok.upper()}' commonly abbreviates '{' '.join(lexicon.ABBREVIATIONS[tok])}'")
        elif tok in _GENERIC_WORDS:
            scores.append(0.25)
            evidence.append(f"name token '{tok}' is generic and carries little meaning")
        elif len(tok) >= 4:
            scores.append(0.8)
        else:
            scores.append(0.2)
    return round(min(0.9, sum(scores) / len(scores)), 2), evidence


def _fmt_range(p: dict) -> str:
    if p.get("min") is None:
        return ""
    return f"{p['min']}..{p['max']}"


def heuristic_column(table: str, col: dict, prof: dict | None, fk_targets: dict, pk: list[str], expand=None) -> dict:
    name = col["name"]
    words = lexicon.expand_identifier(name)
    if expand is not None:
        words = [w for tok in words for w in (expand(tok) or tok).split()]
    wordset = set(words)
    name_conf, evidence = _token_confidence(name)
    meaning = " ".join(words)
    prof = prof or {}
    kind = prof.get("value_kind")
    family = prof.get("family") or ""
    role, role_conf = "unknown", 0.3

    if col.get("comment"):
        return {"meaning": col["comment"], "role": "unknown", "confidence": 1.0, "source": "verified",
                "evidence": ["column comment in the database"], "uncertain": False}

    n_before = len(evidence)
    if name in fk_targets:
        parent = fk_targets[name]
        role, role_conf = "foreign_key", 0.95
        meaning = f"reference to {lexicon.expand_identifier_phrase(parent)}"
        evidence.append(f"declared foreign key to {parent}")
        name_conf = max(name_conf, 0.85)
    elif name in pk and len(pk) == 1:
        role, role_conf = "identifier", 0.9
        evidence.append("primary key")
    elif prof.get("sensitive") and wordset & {"email", "mail"}:
        role, role_conf = "email", 0.85
    elif wordset & {"phone", "mobile", "fax"}:
        role, role_conf = "phone", 0.8
    elif wordset & {"address", "street"}:
        role, role_conf = "address", 0.75
    elif kind in ("date", "date_text") or family == "date":
        role, role_conf = "date", 0.85
        evidence.append("date-typed values" + (f" ({_fmt_range(prof)})" if _fmt_range(prof) else ""))
    elif kind in ("datetime", "datetime_text") or family == "datetime":
        role, role_conf = "datetime", 0.85
        evidence.append("timestamp-typed values" + (f" ({_fmt_range(prof)})" if _fmt_range(prof) else ""))
    elif kind == "flag" or wordset & _FLAG:
        role, role_conf = "flag", 0.7
        evidence.append("only two/three distinct values" if kind == "flag" else "flag-like name")
    elif wordset & _MONEY and family in ("numeric", "int", "unknown", ""):
        role, role_conf = "monetary_amount", 0.75
        evidence.append("monetary-like name with numeric values")
    elif wordset & _QTY and family in ("numeric", "int", "unknown", ""):
        role, role_conf = "quantity", 0.7
    elif wordset & {"percent", "rate", "ratio"}:
        role, role_conf = "percentage", 0.6
    elif wordset & _ID and (prof.get("uniqueness", 0) >= 0.9 or family == "int"):
        role, role_conf = "identifier", 0.7
        evidence.append("identifier-like name")
    elif wordset & _STATUS:
        role, role_conf = "status", 0.7
    elif wordset & _CATEGORY:
        role, role_conf = "category", 0.65
    elif wordset & _TEXTY or prof.get("avg_len", 0) > 60:
        role, role_conf = "description", 0.6
    elif wordset & _NAMEY and family in ("text", "unknown", ""):
        role, role_conf = "name", 0.7
    elif kind == "text" and prof.get("distinct", 99) <= 25 and prof.get("uniqueness", 1) <= 0.5:
        role, role_conf = "category", 0.5
        evidence.append(f"low-cardinality text ({prof.get('distinct')} distinct values)")
    elif kind == "numeric":
        role, role_conf = "measure", 0.4
        evidence.append("numeric values; business meaning not evident from the name")
    elif kind in ("text", "numeric_text"):
        role, role_conf = "text", 0.4

    if role != "unknown" and len(evidence) == n_before:
        # every classification records its basis (messy2, 2026-11-14); a role decided from the name alone says so
        facts = ", ".join(x for x in (kind or family or None, f"{prof.get('distinct')} distinct" if prof.get("distinct") is not None else None) if x)
        evidence.append(f"name evidence only: '{name}' reads as {role.replace('_', ' ')}" + (f" (observed values: {facts})" if facts else ""))
    confidence = round(min(0.9, (role_conf + name_conf) / 2) if role != "foreign_key" else 0.9, 2)
    if name_conf < 0.4 and role not in ("foreign_key",):
        meaning = f"{role.replace('_', ' ')} (specific meaning of '{name}' unclear)"
        confidence = min(confidence, 0.45)
    return {"meaning": meaning, "role": role, "confidence": confidence, "source": "heuristic",
            "evidence": evidence, "uncertain": confidence < UNCERTAIN_BELOW}


COMMON_NOUNS = {
    "film", "actor", "rental", "store", "city", "language", "address", "staff", "customer", "order", "product", "employee", "invoice",
    "payment", "supplier", "vendor", "warehouse", "shipment", "ticket", "subscription", "campaign", "region", "account", "category",
    "inventory", "item", "student", "course", "teacher", "patient", "doctor", "book", "author", "movie", "user", "role", "session",
    "log", "event", "message", "comment", "review", "country", "department", "branch", "project", "task", "sale", "transaction",
    "customers", "orders", "products", "employees", "invoices", "payments", "suppliers", "vendors", "warehouses", "shipments",
    "tickets", "subscriptions", "campaigns", "regions", "accounts", "categories", "items", "students", "courses", "users", "events",
    "messages", "reviews", "countries", "departments", "branches", "projects", "tasks", "sales", "transactions", "plan", "plans",
    "price", "prices", "rate", "rates", "report", "reports", "audit", "history", "ledger", "journal", "budget", "contract", "lead",
    "contact", "player", "team", "match", "season", "league", "album", "artist", "track", "playlist", "genre", "media", "invoiceline",
}


def _name_is_recognised(table: str) -> bool:
    toks = lexicon.identifier_tokens(table)
    if not toks:
        return False
    vocab = COMMON_NOUNS | concepts.ALL_ENTITY_WORDS | set(lexicon.SYNONYMS) | {w for ws in lexicon.ABBREVIATIONS.values() for w in ws}
    glue = {"list", "by", "per", "of", "and", "for", "with", "view", "summary", "detail", "to", "in"}
    from core import packs
    from core.rag import abbrev as _abbrev
    ok = [t for t in toks if t in vocab or t in glue or t in lexicon.ABBREVIATIONS or lexicon.singularize(t) in vocab
          or (len(t) >= 4 and (packs.general_lookup(lexicon.singularize(t)) or packs.general_lookup(t)) and not _abbrev.shadows_term(t))]
    return len(ok) == len(toks) and not any(t in _GENERIC_WORDS for t in toks)


HIGH_IMPACT_CONCEPTS = {"bank_transaction", "billing_account", "loan", "loan_installment", "journal", "chart_of_accounts", "payment_card",
                        "currency", "fx_rates", "compliance_alert", "reconciliation", "payment", "invoice", "adjustment"}
STATES = ("verified", "high", "medium", "low", "conflicting", "unknown")


def _ambiguous_name_tokens(table: str) -> list[str]:
    toks = lexicon.identifier_tokens(table)
    if any(len(t) >= 4 and t not in lexicon.AMBIGUOUS_ABBREVIATIONS and t not in open_semantics.SUFFIX_WORDS for t in toks):
        return []
    return [t for t in toks if t in lexicon.AMBIGUOUS_ABBREVIATIONS and t not in _FULL_WORDS]


_FULL_WORDS = {"id", "no", "ref"}


def calibrate(sem: dict, concept: dict | None, ambiguous: list[str] | None = None) -> dict:
    """Adds the confidence state, alternatives and approval requirement to a table interpretation."""
    if sem.get("source") == "verified":
        state = "verified"
    elif sem.get("conflict"):
        state = "conflicting"
    elif sem.get("uncertain"):
        state = "low" if sem.get("confidence", 0) >= 0.3 else "unknown"
    else:
        state = "high" if sem.get("confidence", 0) >= 0.65 else "medium"
    alternatives = []
    if concept:
        alternatives = [concepts.CONCEPTS[c]["label"] for c, _ in concept.get("ranked", [])[:3] if c in concepts.CONCEPTS
                        and concepts.CONCEPTS[c]["label"].lower() not in sem.get("meaning", "").lower()]
    for tok in ambiguous or []:
        alternatives.append(f"'{tok}' could also mean: " + ", ".join(lexicon.AMBIGUOUS_ABBREVIATIONS[tok]))
    top = concept["concept"] if concept else None
    high_impact = bool(top in HIGH_IMPACT_CONCEPTS or any(a for a in (ambiguous or [])))
    entity = (concepts.CONCEPTS[top]["primary"] or top) if top in (concepts.CONCEPTS if top else {}) else sem.get("kind")
    sem.update({"state": state, "alternatives": alternatives[:4], "entity_type": entity, "high_impact": high_impact,
                "domain": (concepts.CONCEPTS[top].get("pack") if top in concepts.CONCEPTS else None) or "general",
                "requires_approval": bool(high_impact and state not in ("verified", "high")), "verified": state == "verified",
                "semantic_version": 1})
    return sem


def _own_concept_word(table: str, concept: dict | None, label_words: set) -> str | None:
    """The table's own English name word when it is one of the concept's key words but not the label's ('staff' for Employees), so the
    reading keeps the vocabulary the database itself uses."""
    if not concept or concept.get("concept") not in concepts.CONCEPTS:
        return None
    spec = concepts.CONCEPTS[concept["concept"]]
    for w in reversed(lexicon.identifier_tokens(table)):
        sw = lexicon.singularize(w)
        if len(sw) >= 4 and lexicon.is_english(sw) and sw not in label_words and (sw in spec["key"] or spec["names"].get(sw, 0) >= 2):
            return sw
    return None


def heuristic_table(table: str, info: dict, profile: dict | None, columns_sem: dict, referenced_by: int, concept: dict | None = None,
                    industry: str | None = None, resolver=None) -> dict:
    sem = _heuristic_table(table, info, profile, columns_sem, referenced_by, concept, industry, resolver)
    return calibrate(sem, concept, _ambiguous_name_tokens(table) if sem.get("uncertain") else [])


LOOKUP_MAX_COLUMNS = 5
INDEPENDENT_EVIDENCE = {"values", "structure", "references"}
TYPE_WORDS = {"type", "category", "class", "code", "kind", "status", "classification"}


def _resolved_heads(table: str, toks: list, resolver) -> list:
    if resolver is None:
        return toks
    raw = [t for t in resolver.table_tokens(table)]
    if len(raw) != len(toks) + 1 and len(raw) != len(toks):
        return toks
    out = []
    for i, t in enumerate(toks):
        r = resolver.resolve(raw[i], table) if i < len(raw) else None
        out.append(r.word if r is not None and r.word and r.confidence >= 0.4 else t)
    return out


def _type_list(sem: dict, table: str, info: dict, profile: dict | None, resolver=None) -> dict:
    """A table named '<concept> type/category/code' with few rows lists the types of the concept; it is not the concept itself."""
    toks = lexicon.expand_identifier(table)
    rows = (profile or {}).get("row_count") or info.get("row_count") or 0
    if len(toks) < 2 or toks[-1] not in TYPE_WORDS or (rows and rows > 500) or sem.get("source") == "verified":
        return sem
    m = sem.get("meaning", "")
    head_toks = _resolved_heads(table, [t for t in toks[:-1] if t not in ("identifier", "number")], resolver)
    if any(w in m.lower() for w in TYPE_WORDS | {"types", "categories", "codes"}) and not any(h in m.lower() for h in head_toks):
        out = dict(sem)
        out["meaning"] = f"possibly {' '.join(head_toks)} {toks[-1]} list (unconfirmed)"
        out["confidence"], out["uncertain"] = min(sem.get("confidence", 0.4), 0.4), True
        out["evidence"] = list(sem.get("evidence", [])) + [f"'{' '.join(head_toks)}' is not understood; only the '{toks[-1]}' part of the name is"]
        return out
    if any(w in m.lower() for w in TYPE_WORDS | {"types", "categories", "codes", "reference"}) or m.startswith("unclear"):
        return sem
    base = re.sub(r"^possibly |\s*\(unconfirmed\)$", "", m).split(" — ")[0]
    head = " ".join(head_toks)
    out = dict(sem)
    out["meaning"] = f"{head} {toks[-1]} list (reference list of {base} {toks[-1]}s)"
    out["confidence"] = min(sem.get("confidence", 0.5), 0.6)
    out["uncertain"] = out["confidence"] < UNCERTAIN_BELOW
    out["evidence"] = list(sem.get("evidence", [])) + [f"the name ends with '{toks[-1]}' and the table is small: a list of {toks[-1]}s"]
    return out


def _heuristic_table(table: str, info: dict, profile: dict | None, columns_sem: dict, referenced_by: int, concept: dict | None = None,
                     industry: str | None = None, resolver=None) -> dict:
    return _type_list(_heuristic_table_core(table, info, profile, columns_sem, referenced_by, concept, industry, resolver), table, info, profile,
                      resolver)


def _heuristic_table_core(table: str, info: dict, profile: dict | None, columns_sem: dict, referenced_by: int, concept: dict | None = None,
                          industry: str | None = None, resolver=None) -> dict:
    meaning = lexicon.expand_identifier_phrase(table)
    name_conf, evidence = _token_confidence(table)
    cols = info["columns"]
    fks = info.get("foreign_keys", [])
    roles = [c["role"] for c in columns_sem.values()]
    kind = "entity"
    tokens = set(lexicon.expand_identifier(table))

    if info.get("kind") == "view":
        kind = "view"
    elif len(fks) >= 2 and len(cols) <= len({fk["column"] for fk in fks}) + 3:
        kind = "bridge"
    elif tokens & _TABLE_KIND_LOOKUP and len(cols) <= 5:
        kind = "lookup"
    elif (info.get("row_count") is not None and info["row_count"] <= 200 and len(cols) <= 4 and referenced_by):
        kind = "lookup"
    elif tokens & {"header", "detail", "line", "transaction", "payment", "order", "invoice", "log", "event"} \
            or (fks and ("date" in roles or "datetime" in roles)):
        kind = "transaction"
    elif tokens & {"master"} or referenced_by:
        kind = "entity"
    desc = f"Probably holds {meaning} data ({kind})."
    comment = info.get("comment")
    if comment:
        return {"meaning": meaning, "description": comment, "kind": kind, "confidence": 1.0,
                "source": "verified", "evidence": ["table comment in the database"], "uncertain": False}
    if referenced_by:
        evidence.append(f"referenced by {referenced_by} other table(s)")
    confidence = round(min(0.85, name_conf), 2)
    recognised = _name_is_recognised(table)
    if not recognised:
        confidence = min(confidence, 0.35)
    opened = open_semantics.describe(table, info, profile, columns_sem, referenced_by, industry, resolver)
    interpreted_early = concepts.interpret(concept) if concept else None
    if opened and opened.get("ambiguous") and not opened.get("alternatives"):
        opened = None
    if opened and opened.get("ambiguous"):
        alts = ", ".join(opened["alternatives"][:4])
        return {"meaning": f"unclear ('{opened['token']}' in '{table}' could be: {alts})", "description": "Ambiguous abbreviation; needs confirmation.",
                "kind": kind, "confidence": 0.25, "source": "heuristic", "evidence": evidence + opened["evidence"], "uncertain": True,
                "ambiguous_token": opened["token"], "alternatives_hint": opened["alternatives"][:4]}
    interpreted = concepts.interpret(concept) if concept else None
    rows_n = (profile or {}).get("row_count") or info.get("row_count") or 0
    if interpreted and interpreted.get("kind") == "lookup" and rows_n > 1000 and not interpreted.get("uncertain"):
        interpreted = {**interpreted, "uncertain": True, "confidence": min(interpreted["confidence"], 0.4),
                       "evidence": interpreted["evidence"] + [f"a reference/lookup reading is doubtful for a table with {rows_n} rows"]}
    elif interpreted and interpreted.get("kind") == "lookup" and len(cols) > LOOKUP_MAX_COLUMNS and not interpreted.get("uncertain"):
        interpreted = {**interpreted, "uncertain": True, "confidence": min(interpreted["confidence"], 0.4),
                       "evidence": interpreted["evidence"] + [f"a reference list rarely has {len(cols)} columns; the evidence more likely "
                                                              "describes one column of a wider table"]}
    if interpreted:
        words = set(lexicon.identifier_tokens(interpreted["meaning"])) | set(interpreted["meaning"].lower().split())
        _noise = abbrev.STOP | {"possibly", "unconfirmed", "record", "records", "data"}
        words = {lexicon.singularize(w) for w in words} - _noise
        if opened and opened.get("confidence", 0) >= UNCERTAIN_BELOW:
            ctx = ({lexicon.singularize(w) for w in opened["phrase"].split()} | {lexicon.singularize(w) for w in opened["gloss"].split()}
                   | {lexicon.singularize(w) for w in opened["related"]}) - _noise
            if opened.get("role") == "staging":
                ctx |= {"staging", "temporary", "working", "load", "scratch"}
            unexplained = [w for w, c in opened.get("term_context", {}).items() if not ({lexicon.singularize(x) for x in c} & words)]
            family = any(len(a) >= 6 and len(b) >= 6 and a[:6] == b[:6] for a in words for b in ctx)
            if family and opened.get("support", 0) >= 2:
                return _from_open(opened, kind, f"catalog hypothesis '{interpreted['meaning']}' names the same concept family")
            if len(opened.get("content_terms", [])) >= 2 and unexplained and interpreted["confidence"] < 0.9:
                capped = dict(opened, confidence=min(opened["confidence"], 0.45))
                return _from_open(capped, kind, f"compound name: catalog hypothesis '{interpreted['meaning']}' explains only part of '{opened['phrase']}'")
            if not (words & ctx) and opened["glossary_kind"]:
                if opened["support"] >= 3 and (interpreted["uncertain"] or len(interpreted["evidence"]) < 2):
                    return _from_open(opened, kind, f"catalog hypothesis '{interpreted['meaning']}' has no support from the table's own words or glossary")
                rows = (profile or {}).get("row_count") or info.get("row_count") or 0
                if interpreted["kind"] == "lookup" and rows > 1000 and opened["support"] >= 2:
                    return _from_open(opened, kind, f"catalog hypothesis '{interpreted['meaning']}' is a lookup but the table has {rows} rows")
                if (opened["support"] >= 2 and (concept or {}).get("detail", {}).get("table name (weak)", 0) < 0.5
                        and len(set((concept or {}).get("categories") or []) & INDEPENDENT_EVIDENCE) < 2):
                    capped = dict(opened, confidence=min(opened["confidence"], 0.45))
                    return _from_open(capped, kind, f"catalog hypothesis '{interpreted['meaning']}' rests on columns and values only; the table's own name and glossary say '{opened['phrase']}'")
                if not interpreted["uncertain"] and opened["support"] >= 2:
                    return {**interpreted, "source": "heuristic", "confidence": min(interpreted["confidence"], 0.3), "uncertain": True,
                            "conflict": True, "alternatives_hint": [interpreted["meaning"], opened["label"]],
                            "meaning": f"unclear (conflicting evidence: '{interpreted['meaning']}' from columns and values vs '{opened['phrase']}' from the name)",
                            "evidence": interpreted["evidence"] + [f"CONFLICT: the table's words/glossary say '{opened['phrase']}' ({opened['gloss']})"]}
            if interpreted["uncertain"] and opened["confidence"] >= interpreted["confidence"] and not (words & ctx):
                return _from_open(opened, kind, f"catalog hypothesis '{interpreted['meaning']}' is weaker than the table's own-word evidence")
        elif opened and not opened.get("ambiguous") and interpreted["uncertain"] and (
                opened.get("confidence", 0) >= interpreted["confidence"]
                or (opened.get("support", 0) >= 3 and not (words & {lexicon.singularize(w) for w in opened.get("phrase", "").split()}))):
            return _from_open(opened, kind, f"catalog hypothesis '{interpreted['meaning']}' is no stronger than the name evidence")
        if not recognised or interpreted["confidence"] >= confidence or not interpreted["uncertain"]:
            if recognised and interpreted["uncertain"] is False and meaning.lower() not in interpreted["meaning"].lower():
                interpreted["evidence"].append(f"the table name suggests '{meaning}' but the column and value evidence points here")
            if not interpreted["uncertain"] and (concept or {}).get("detail", {}).get("table name (weak)", 0) < 0.5:
                value_backed = bool(set((concept or {}).get("categories") or []) & INDEPENDENT_EVIDENCE)
                value_backed = value_backed or all(w in open_semantics.QUALIFIER_WORDS for w in (opened or {}).get("phrase", "").split())
                if (opened and not opened.get("ambiguous") and opened.get("phrase") and not value_backed
                        and not (words & {lexicon.singularize(w) for w in opened["phrase"].split()})):
                    capped = dict(opened, confidence=min(opened["confidence"], 0.45))
                    return _from_open(capped, kind, f"catalog hypothesis '{interpreted['meaning']}' rests on column names only (no data-value "
                                                    f"evidence); the table's own name reads '{opened['phrase']}'")
                label = interpreted["meaning"]
                return {**interpreted, "source": "heuristic", "uncertain": True, "confidence": min(interpreted["confidence"], 0.4),
                        "meaning": f"possibly {label} (unconfirmed)",
                        "evidence": interpreted["evidence"] + ["the table's own name gives no support to this reading; columns and values alone are not enough for a confident interpretation"]}
            own = _own_concept_word(table, concept, words)
            if own:
                return {**interpreted, "source": "heuristic", "meaning": f"{own} ({interpreted['meaning']})",
                        "evidence": interpreted["evidence"] + [f"the table's own word '{own}' names the same concept"]}
            return {**interpreted, "source": "heuristic"}
    if opened:
        return _from_open(opened, kind, None)
    ambiguous = _ambiguous_name_tokens(table)
    if ambiguous:
        senses = "; ".join(f"'{t}' = " + " / ".join(lexicon.AMBIGUOUS_ABBREVIATIONS[t][:3]) for t in ambiguous)
        meaning = f"unclear (abbreviation in '{table}' is ambiguous: {senses})"
        desc = f"The name '{table}' depends on an ambiguous abbreviation and no column or value evidence resolved it; needs confirmation."
        confidence = min(confidence, 0.3)
        evidence = evidence + [f"ambiguous abbreviation(s): {senses}"]
    elif name_conf < 0.4:
        meaning = f"unclear (table name '{table}' is not descriptive)"
        desc = f"Purpose of '{table}' is not evident from its name; infer from its columns."
    elif not recognised:
        meaning = f"unclear (name fragment '{meaning}' is not a recognised business term)"
        desc = f"The name '{table}' is not a reliable indicator of purpose; no column or value evidence identified it."
        confidence = min(confidence, 0.3)
    return {"meaning": meaning, "description": desc, "kind": kind, "confidence": confidence,
            "source": "heuristic", "evidence": evidence, "uncertain": confidence < UNCERTAIN_BELOW}


def _from_open(opened: dict, kind: str, note: str | None) -> dict:
    conf = opened["confidence"]
    meaning = opened["label"] if conf >= UNCERTAIN_BELOW else f"possibly {opened['label']} (unconfirmed)"
    ev = list(opened["evidence"]) + ([note] if note else [])
    return {"meaning": meaning, "description": f"Open-vocabulary interpretation of the name: {opened['phrase']}.", "kind": kind, "confidence": conf,
            "source": "heuristic", "evidence": ev, "uncertain": conf < UNCERTAIN_BELOW, "open_vocabulary": True}


def _heuristic_columns(table: str, info: dict, profile: dict | None, resolver=None) -> dict:
    expand = None
    if resolver is not None:
        def expand(tok, _t=table):
            if len(tok) < 2 or tok in ("id", "no", "nm", "cd"):
                return None
            r = resolver.resolve(tok, _t)
            return r.word if r.word and r.confidence >= 0.55 else None
    fk_targets = {fk["column"]: fk["ref_table"] for fk in info.get("foreign_keys", [])}
    pk = info.get("primary_key", [])
    prof_cols = (profile or {}).get("columns", {})
    out = {}
    for c in info["columns"]:
        sem = heuristic_column(table, c, prof_cols.get(c["name"]), fk_targets, pk, expand)
        fin = financial_columns.infer(c["name"], prof_cols.get(c["name"]), expand) if sem.get("source") != "verified" else None
        if fin:
            sem.update(fin)
            if fin["fin_state"] in ("high", "medium"):
                sem["meaning"] = fin["fin_type"].replace("_", " ")
                sem["confidence"] = max(sem["confidence"], 0.7 if fin["fin_state"] == "high" else 0.55)
                sem["uncertain"] = False
            else:
                sem["uncertain"] = True
                sem["confidence"] = min(sem["confidence"], 0.4)
                sem["meaning"] = f"{fin['fin_type']} - unresolved; could be " + " / ".join(fin["fin_alternatives"][:4])
        out[c["name"]] = sem
    _paired_currency(info, prof_cols, out)
    return out


_CCY_WORDS = {"ccy", "cur", "curr", "currency", "iso"}


def _paired_currency(info: dict, prof_cols: dict, out: dict) -> None:
    """A numeric 'rate'/'percent' column with a currency column of the same name stem (net_rt + rt_ccy) is a price in that currency,
    not a percentage: percentages carry no currency."""
    ccy_stems = set()
    for c in info["columns"]:
        toks = lexicon.split_words(c["name"])
        if set(toks) & _CCY_WORDS:
            ccy_stems |= {t for t in toks if t not in _CCY_WORDS}
    if not ccy_stems:
        return
    for c in info["columns"]:
        sem = out.get(c["name"])
        toks = set(lexicon.split_words(c["name"]))
        fam = (prof_cols.get(c["name"]) or {}).get("family") or ""
        if sem and sem.get("role") == "percentage" and toks & _CCY_WORDS:
            sem["role"] = "category"
            sem["meaning"] = sem["meaning"].replace("percentage", "").strip()
            sem["evidence"] = list(sem.get("evidence", [])) + ["a currency code column, not a percentage"]
            continue
        if sem and sem.get("role") == "percentage" and toks & ccy_stems and not toks & _CCY_WORDS and fam in ("numeric", "int", "unknown", ""):
            sem["role"] = "monetary_amount"
            sem["meaning"] = sem["meaning"].replace("percentage", "").strip() + " (price / money amount)"
            sem["evidence"] = list(sem.get("evidence", [])) + ["a currency column with the same name stem accompanies it: a price, not a percentage"]


def build_heuristic(table: str, info: dict, profile: dict | None, referenced_by: int, concept: dict | None = None) -> dict:
    cols = _heuristic_columns(table, info, profile)
    return {"table": heuristic_table(table, info, profile, cols, referenced_by, concept), "columns": cols}


def _name_part_readings(name: str) -> str:
    """'MTR = meter | matrix | metric; INV = invoice | inventory' for the parts of a name that are not plain words: candidate
    readings only (the model chooses with the column evidence); nothing is asserted."""
    parts = []
    for tok in lexicon.identifier_tokens(name):
        if len(tok) < 2 or abbrev.is_known_word(tok):
            continue
        # the dictionary reading AND the alternatives: one fixed expansion ("ln" = line) must not decide alone ("ln" = loan)
        fixed = [" ".join(lexicon.ABBREVIATIONS[tok])] if tok in lexicon.ABBREVIATIONS else []
        cands = list(dict.fromkeys(fixed + [w for w, _s in abbrev.orthographic_candidates(tok)[:4]]))[:4]
        if cands:
            parts.append(f"{tok.upper()} = {' | '.join(cands)}")
    return "; ".join(parts[:6])


def _describe_table_for_prompt(table: str, info: dict, profile: dict | None, hint: dict, refs: dict | None = None,
                               resolver=None) -> str:
    prof_cols = (profile or {}).get("columns", {})
    fk = {f["column"]: f"{f['ref_table']}.{f['ref_column']}" for f in info.get("foreign_keys", [])}
    refs = refs or {}
    # An unconfirmed reading of the name is not evidence: shown as a 'hint' (with dictionary senses of its parts) the model adopts it
    # even when the columns contradict it (prm read as 'permission' beside pcode_area and access=KERB; rnd as 'refund'). Only a
    # reading the evidence supports is shown (a confident reading, or one resting on words this database writes out); otherwise the
    # model is told the name is not established.
    supported = any(("written out" in str(e) or "references this table" in str(e)) for e in hint["table"].get("evidence") or [])
    confirmed = supported or (not hint["table"].get("uncertain")
                              and not str(hint["table"].get("meaning", "")).lower().startswith(("unclear", "possibly")))
    readings = _name_part_readings(table) if confirmed else ""
    name_note = (f" | name-based hint: {hint['table']['meaning']} (confidence {hint['table']['confidence']})" if confirmed else
                 " | name: abbreviated or not descriptive; its meaning is NOT established - infer it from what the columns, values and"
                 " references record")
    by = refs.get("__by__") or []
    by_names: dict = {}
    for x in by:
        by_names.setdefault(x.split(".", 1)[-1], set()).add(x.split(".", 1)[0])
    lines = [f"TABLE {table} ({info.get('kind')}, ~{info.get('row_count', '?')} rows)"
             + (f" comment: {info['comment']}" if info.get("comment") else "")
             + name_note
             + (f" | possible readings of name parts: {readings}" if readings else "")
             + (f" | referenced by {len({x.split('.', 1)[0] for x in by})} table(s) through columns named: "
                + ", ".join(f"{c} ({len(ts)})" for c, ts in sorted(by_names.items(), key=lambda kv: -len(kv[1]))[:6]) if by else "")]
    for col in info["columns"][:MAX_PROMPT_COLUMNS]:
        p = prof_cols.get(col["name"], {})
        bits = [f"{col['name']} {col['type']}"]
        if col["name"] in info.get("primary_key", []):
            bits.append("PK")
        if col["name"] in fk:
            bits.append(f"FK->{fk[col['name']]}")
        elif col["name"] in refs:
            bits.append(f"references->{refs[col['name']]} (inferred from data)")
        if p.get("sensitive"):
            bits.append(f"sensitive:{p['sensitive']}(values withheld)")
        else:
            if p.get("distinct") is not None:
                bits.append(f"distinct={p['distinct']}")
            if p.get("null_fraction"):
                bits.append(f"null={round(p['null_fraction'] * 100)}%")
            if p.get("min") is not None:
                bits.append(f"range={p['min']}..{p['max']}")
            if p.get("top_values"):
                bits.append("values=" + ",".join(str(v[0]) for v in p["top_values"][:8]))
            elif p.get("examples"):
                bits.append("e.g. " + ",".join(str(v) for v in p["examples"]))
        lines.append("  " + " ".join(bits))
    return "\n".join(lines)


INFER_PROMPT = """You are analysing a relational database whose tables and columns may be poorly named.
For each table below infer its likely business meaning using ONLY the evidence given (names, types, keys,
statistics, sample values). Do not invent facts. If the evidence is weak or several meanings are plausible,
use a low confidence (<=0.4) and say "unknown" or describe the ambiguity instead of guessing.

The meaning must name the specific business entity or event that ONE ROW records (what is counted when someone counts the rows),
using the most specific words the evidence supports (columns, values, and how other tables name their references to it).
Avoid generic words such as "details", "information", "data", "record", "management" or "table" unless nothing more specific is
supported.

Respond with ONLY JSON of this exact shape:
{{"tables": [{{"table": "<exact table name>", "meaning": "<2-5 words>", "description": "<one sentence, max 30 words>",
"kind": "entity|transaction|lookup|bridge|log|view|unknown", "confidence": <0..1>,
"columns": [{{"column": "<exact column name>", "meaning": "<2-6 words>", "role": "<one of: {roles}>",
"confidence": <0..1>}}]}}]}}

Include every column listed. Tables:

{tables}
"""


# RC-4 (banking_cards_benchmark full run, 2026-11-22): the 7B model answered "Unknown" as the meaning of 8 of 100 tables. The
# placeholder was stored as the reading ("possibly Unknown"), replaced the rule-based reading, and was counted as an adopted model
# reading; 16 of 22 retrieval misses fell on those tables. A placeholder is an abstention: it carries no meaning, so it is dropped
# (the rule-based reading stays, the model's description is still used) and the abstention is recorded.
_PLACEHOLDER_WORDS = {"unknown", "unclear", "unsure", "na", "n/a", "none", "undetermined", "unspecified", "undefined", "ambiguous",
                      "unidentified", "uncertain", "indeterminate", "null", "nil"}
_PLACEHOLDER_FILLER = {"possibly", "table", "data", "purpose", "meaning", "records", "record", "type", "the", "a", "of", "column",
                       "value", "values", "content", "contents", "entity", "is", "not", "known", "sure", "clear", "determined"}


def is_placeholder_meaning(text) -> bool:
    """'Unknown', 'possibly unknown', 'N/A', 'Unknown table', 'not known', '?': text that names nothing."""
    words = re.findall(r"[a-z/]+", str(text or "").lower())
    if not words:
        return True
    if any(w in _PLACEHOLDER_WORDS for w in words):
        return all(w in _PLACEHOLDER_WORDS or w in _PLACEHOLDER_FILLER for w in words)
    return " ".join(words) in {"not known", "not sure", "not clear", "not determined", "possibly not known"}


def _validate_llm_result(data: dict, batch: dict) -> dict:
    out: dict = {}
    for t in (data.get("tables") or []):
        name = t.get("table")
        if name not in batch:
            continue
        valid_cols = {c["name"] for c in batch[name][0]["columns"]}
        cols = {}
        for c in t.get("columns") or []:
            if c.get("column") in valid_cols:
                conf = _clamp(c.get("confidence"))
                role = c.get("role") if c.get("role") in ROLES else "unknown"
                cmean = str(c.get("meaning") or "")[:120]
                cols[c["column"]] = {"meaning": "" if is_placeholder_meaning(cmean) else cmean, "role": role,
                                     "confidence": conf, "source": "ai_inferred",
                                     "evidence": ["LLM interpretation of names, types, keys and value statistics"],
                                     "uncertain": conf < UNCERTAIN_BELOW}
        conf = _clamp(t.get("confidence"))
        tmean = str(t.get("meaning") or "")[:120]
        abstained = is_placeholder_meaning(tmean)
        out[name] = {"table": {"meaning": "" if abstained else tmean, "abstained": abstained,
                               "description": str(t.get("description") or "")[:300],
                               "kind": t.get("kind") if t.get("kind") in
                               {"entity", "transaction", "lookup", "bridge", "log", "view", "unknown"} else "unknown",
                               "confidence": conf, "source": "ai_inferred",
                               "evidence": ["LLM interpretation of names, keys and value statistics"],
                               "uncertain": conf < UNCERTAIN_BELOW}, "columns": cols}
    return out


def _clamp(v) -> float:
    try:
        return round(max(0.0, min(1.0, float(v))), 2)
    except (TypeError, ValueError):
        return 0.3


_STOP = {"table", "data", "record", "records", "list", "master", "detail", "details", "info", "information", "log", "entry",
         "entries", "possibly", "unclear", "could", "mean", "with", "from", "that", "this", "each", "line", "lines", "item", "items"}


def _content_words(text: str) -> set:
    words = re.findall(r"[a-z]{4,}", (text or "").lower())
    return {w[:5] for w in words if w not in _STOP}


def _calibrate_ai_reading(t: dict, heuristic: dict) -> dict:
    """An LLM's self-reported confidence is not evidence. A reading that shares a content word with a CONFIDENT evidence-based reading
    is corroborated and keeps its confidence; otherwise it is a hypothesis: below the uncertainty threshold,
    phrased "possibly ...", and labelled as such. The state is recomputed from the merged values (it was computed on the heuristic
    reading before the merge, which left an AI reading with a stale state)."""
    support = " ".join([heuristic.get("meaning") or "", " ".join(map(str, heuristic.get("alternatives") or [])),
                        str(heuristic.get("alternatives_hint") or "")])
    # Agreement with a heuristic that was itself unsure is not corroboration: both read the same name (PYRMSTR: the heuristic's
    # "possibly payroll" and the LLM's "Payroll master" were both wrong; it holds payers).
    corroborated = not heuristic.get("uncertain") and bool(_content_words(t["meaning"]) & _content_words(support))
    if not corroborated:
        t["confidence"] = min(t["confidence"], round(UNCERTAIN_BELOW - 0.05, 2))
        t["uncertain"] = True
        if not t["meaning"].lower().startswith("possibly"):
            t["meaning"] = "possibly " + t["meaning"]
        t["evidence"] = t["evidence"] + ["AI reading of the names and sample values, not corroborated by other evidence: a hypothesis"]
    else:
        t["evidence"] = t["evidence"] + ["AI reading agrees with the evidence-based reading"]
    t["ai_corroborated"] = corroborated
    if t.get("source") == "verified":
        t["state"] = "verified"
    elif t.get("conflict"):
        t["state"] = "conflicting"
    elif t.get("uncertain"):
        t["state"] = "low" if t.get("confidence", 0) >= 0.3 else "unknown"
    else:
        t["state"] = "high" if t.get("confidence", 0) >= 0.65 else "medium"
    return t


_FIN_WORDS = {"amount", "amt", "date", "time", "timestamp", "rate", "percentage", "percent", "currency", "code", "fee", "balance",
              "price", "cost", "value", "total", "sum", "interest", "limit", "charge", "payment", "day", "month", "year"}


def _specific_meaning(ai_meaning: str, fin_label: str) -> str:
    """OPT-3 (2026-11-27): the financial typing (fin_type) stays the evidence-based TYPE of the column, but its generic label no longer
    replaces the model's specific wording. 127 money columns of the banking benchmark read only "monetary amount" and 68 date columns
    "created date" (opening dates, last-payment dates and posting dates alike), so the context could not tell CR_LMT_AMT (credit
    limit) from CSH_LMT_AMT (cash limit) or RQST_AMT from DSP_AMT. The type is kept beside the words when the words do not say it."""
    ai_meaning = (ai_meaning or "").strip()
    if not ai_meaning:
        return fin_label
    words = set(re.findall(r"[a-z]+", ai_meaning.lower()))
    label_words = set(re.findall(r"[a-z]+", (fin_label or "").lower()))
    if words & label_words or words & _FIN_WORDS:
        return ai_meaning
    return f"{ai_meaning} ({fin_label})" if fin_label else ai_meaning


def merge_semantics(heuristic: dict, ai: dict | None) -> dict:
    if not ai:
        return heuristic
    merged = {"table": dict(heuristic["table"]), "columns": {k: dict(v) for k, v in heuristic["columns"].items()}}
    ht, at = merged["table"], ai["table"]
    # The LLM's self-reported confidence is not evidence: its reading replaces an evidence-based reading only when that reading is
    # itself uncertain, or when both name the same thing (rnd read as 'refund' by the model must not displace 'round' supported
    # by the database's own words).
    agrees = bool(_content_words(at["meaning"] or "") & _content_words(ht.get("meaning") or ""))
    if ht["source"] != "verified" and at["meaning"] and (ht["uncertain"] or agrees):
        # Merge over the heuristic record: fields the LLM does not produce (concept, conflict markers, ...) must survive.
        merged["table"] = _calibrate_ai_reading({**ht, **at, "evidence": ht["evidence"] + at["evidence"]}, ht)
    elif ht["source"] != "verified" and at.get("description"):
        ht["description"] = at["description"]
    if at.get("abstained") and ht["source"] != "verified":
        ht["evidence"] = ht["evidence"] + ["the model abstained on this table's meaning (answered a placeholder such as 'Unknown')"]
        ht["ai_abstained"] = True
    for name, acol in ai["columns"].items():
        hcol = merged["columns"].get(name)
        if hcol is None or hcol["source"] == "verified" or hcol["role"] == "foreign_key":
            continue
        if acol["meaning"] and (acol["confidence"] >= hcol["confidence"] or hcol["uncertain"]):
            # The deterministic financial typing (fin_type, fin_state, ...) is evidence-based and must not be dropped when the
            # LLM's wording wins: replacing the whole record erased monetary_amount / currency_code / *_date readings.
            merged["columns"][name] = {**hcol, **acol, "role": acol["role"] if acol["role"] != "unknown" else hcol["role"],
                                       "evidence": hcol["evidence"] + acol["evidence"]}
            if hcol.get("fin_state") in ("high", "medium"):
                merged["columns"][name]["meaning"] = _specific_meaning(acol["meaning"], hcol["meaning"])
    return merged


def _budgets() -> tuple[int, int, int]:
    """(output tokens per batch, prompt characters per batch, completion cap). On a local model the batch is sized from the measured
    speed of this host so that one batch finishes well within LLM_TIMEOUT_SECONDS: a 7B model partly on CPU writes a few tokens per
    second, and an 1,800-token batch then ran past the 300 s timeout, so the whole batch fell back to heuristics after 5 minutes.
    Smaller batches cost a few more calls but every one of them returns."""
    from config import Config
    if not llm_engine.local_provider():
        return OUTPUT_TOKEN_BUDGET, PROMPT_CHAR_BUDGET, SEMANTIC_MAX_COMPLETION_TOKENS
    rate = llm_engine.output_rate(probe=True)
    if not rate:
        return OUTPUT_TOKEN_BUDGET, PROMPT_CHAR_BUDGET, SEMANTIC_MAX_COMPLETION_TOKENS
    fits = int(rate * Config.LLM_TIMEOUT_SECONDS * 0.4)        # output that fits in 40% of the timeout (prompt reading included)
    out = max(OUTPUT_TOKENS_PER_TABLE + OUTPUT_TOKENS_PER_COLUMN * 6, min(OUTPUT_TOKEN_BUDGET, fits))
    prompt = max(2500, min(PROMPT_CHAR_BUDGET, int(PROMPT_CHAR_BUDGET * out / OUTPUT_TOKEN_BUDGET)))
    cap = max(out * 2, min(SEMANTIC_MAX_COMPLETION_TOKENS, int(rate * Config.LLM_TIMEOUT_SECONDS * 0.85)))
    log.info("Semantic batches sized for %.1f output tokens/s: %d output tokens, %d prompt chars, cap %d", rate, out, prompt, cap)
    return out, prompt, cap


def _refine_readings(schema, profiles: dict, merged: dict, relationships, ai_results: dict) -> None:
    """OPT-2: the contrastive second reading (core/rag/reading_refine.py). Only model readings are refined (a verified reading or a
    table the model did not read keeps its reading); an uncertain reading stays uncertain ('possibly ...'); the first reading is
    kept in the record and the evidence says what happened."""
    from config import Config
    from core.rag import reading_refine
    mode = str(getattr(Config, "SEMANTIC_REFINE", "off")).lower()
    if mode not in ("every", "generic") or not ai_results:
        return
    pool = {t: merged[t] for t in merged if t in ai_results}
    try:
        new = reading_refine.refine(schema, profiles, pool, relationships, name_parts=_name_part_readings, every=mode == "every")
    except Exception as exc:  # noqa: BLE001 - the first readings stay
        log.warning("Reading refinement skipped: %s", type(exc).__name__)
        return
    for t, m in new.items():
        tt = merged[t]["table"]
        if tt.get("source") == "verified" or is_placeholder_meaning(m):
            continue
        old = str(tt.get("meaning") or "")
        bare = re.sub(r"(?i)^possibly\s+", "", old).strip()
        if m.strip().lower() == bare.lower():
            continue
        tt["first_reading"] = old
        tt["meaning"] = ("possibly " + m) if (tt.get("uncertain") or old.lower().startswith("possibly")) and             not m.lower().startswith("possibly") else m
        tt["evidence"] = list(tt.get("evidence") or []) + [f"second reading beside similar tables (first reading: {old})"]


def _read_codes(schema, profiles: dict, merged: dict, ai_results: dict) -> None:
    """OPT-5: the model's reading of the stored codes of coded columns (core/rag/code_glossary.py), kept on the column record as
    `value_meanings` (a reading, never a fact: the stored code is what a query uses)."""
    from config import Config
    from core.rag import code_glossary, reading_refine
    if not getattr(Config, "CODE_GLOSSARY", False) or not ai_results:
        return
    tables = [t for t in merged if t in ai_results]
    readings = {t: (merged[t].get("table") or {}).get("meaning") or "" for t in merged}
    try:
        got = code_glossary.read_codes(schema, profiles, merged, tables, ", ".join(reading_refine.domain_words(readings)))
    except Exception as exc:  # noqa: BLE001
        log.warning("Code reading skipped: %s", type(exc).__name__)
        return
    for t, cols in got.items():
        for c, meanings in cols.items():
            if c in merged[t]["columns"] and merged[t]["columns"][c].get("source") != "verified":
                merged[t]["columns"][c]["value_meanings"] = meanings


def build_semantics(schema, profiles: dict, targets: list[str], referenced_by: dict, *, use_llm: bool,
                    max_llm_tables: int = 80, progress=None, relationships: list | None = None) -> tuple[dict, str]:
    from core.rag import abbrev
    resolver = abbrev.Resolver(schema, [(r.get("child_table"), r.get("child_column"), r.get("parent_table"), r.get("parent_column"))
                                        for r in (relationships or []) if isinstance(r, dict)], profiles)
    industry = resolver.industry
    all_cols = {t: _heuristic_columns(t, info, profiles.get(t), resolver) for t, info in schema.tables.items()}
    try:
        classified = concepts.classify(schema, profiles, all_cols, relationships, targets, industry)
    except Exception as exc:  # noqa: BLE001
        log.warning("Concept inference failed: %s", type(exc).__name__)
        classified = {}
    heuristics = {t: {"table": heuristic_table(t, schema.tables[t], profiles.get(t), all_cols[t], referenced_by.get(t, 0), classified.get(t), industry,
                                               resolver),
                      "columns": all_cols[t]} for t in targets}
    if not use_llm or not targets:
        return heuristics, "heuristic-only"

    llm_targets = targets[:max_llm_tables]
    out_budget, prompt_budget, max_completion = _budgets()
    batches, current, size, out_est = [], {}, 0, 0
    refs: dict = {}
    for r in relationships or []:
        if not isinstance(r, dict) or r.get("condition") or r.get("category") == "audit":
            continue
        if r.get("kind") != "verified" and r.get("confidence", 0) >= 0.6:
            refs.setdefault(r["child_table"], {})[r["child_column"]] = f"{r['parent_table']}.{r['parent_column']}"
        if r.get("kind") == "verified" or r.get("confidence", 0) >= 0.6:
            # RC-18: declared references name the entity too (twelve tables call the credit-account key CR_ACCT_ID)
            refs.setdefault(r["parent_table"], {}).setdefault("__by__", []).append(f"{r['child_table']}.{r['child_column']}")
    for t in llm_targets:
        text = _describe_table_for_prompt(t, schema.tables[t], profiles.get(t), heuristics[t], refs.get(t), resolver)
        # The answer lists every column, so its size grows with the batch: bound the expected OUTPUT too. With input-only
        # batching a 16-table batch overflowed a 2,048-token completion budget and the whole pass silently fell back to heuristics.
        est = OUTPUT_TOKENS_PER_TABLE + OUTPUT_TOKENS_PER_COLUMN * len(schema.tables[t]["columns"])
        if current and (size + len(text) > prompt_budget or out_est + est > out_budget):
            batches.append(current)
            current, size, out_est = {}, 0, 0
        current[t] = (schema.tables[t], text)
        size += len(text)
        out_est += est
    if current:
        batches.append(current)

    ai_results: dict = {}
    failures = 0
    for i, batch in enumerate(batches):
        prompt = INFER_PROMPT.format(roles=", ".join(sorted(ROLES)),
                                     tables="\n\n".join(text for _info, text in batch.values()))
        try:
            data = llm_engine.generate_json(prompt, max_tokens=max_completion)
            ai_results.update(_validate_llm_result(data, batch))
        except Exception as exc:  # noqa: BLE001 - the batch keeps its heuristic reading; recorded in the index mode
            failures += 1
            # LLMError messages are redacted by llm_engine; the message says which failure it was (e.g. a timeout vs a refusal).
            log.warning("Semantic LLM batch %d/%d failed: %s %s: %s", i + 1, len(batches), type(exc).__name__, getattr(exc, "kind", ""),
                        str(exc)[:200])
        if progress:
            progress(i + 1, len(batches))

    merged = {t: merge_semantics(heuristics[t], ai_results.get(t)) for t in targets}
    _refine_readings(schema, profiles, merged, relationships, ai_results)
    _read_codes(schema, profiles, merged, ai_results)
    if failures == 0 and len(llm_targets) == len(targets):
        mode = "ai+heuristic"
    elif ai_results:
        mode = "partial-ai"
    else:
        mode = "heuristic-only"
    return merged, mode
