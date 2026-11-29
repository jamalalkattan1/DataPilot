"""Builds the embedding documents (one per database object, at table, column,
relationship and value level) from verified metadata, profiles, semantic
hypotheses, relationships and user-confirmed definitions. Every document keeps
structured identifiers plus a verification label, and a content hash so that
only changed documents are re-embedded."""
from __future__ import annotations

import base64

import numpy as np

import hashlib
import json

from core.rag import lexicon

BUILDER_VERSION = 4
ROLE_PRIORITY = {"identifier": 0, "foreign_key": 0, "monetary_amount": 1, "date": 1, "datetime": 1, "quantity": 2,
                 "name": 2, "status": 3, "category": 3, "flag": 4}


def _hash(doc_type: str, text: str, payload: dict) -> str:
    blob = json.dumps([BUILDER_VERSION, doc_type, text, payload], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _searchable_meaning(tsem: dict) -> str:
    """Open-vocabulary meanings carry a generic glossary definition after ' — '; it is shown to users but kept out of the
    searchable text, where its generic words (person, organisation, customer) would match unrelated questions."""
    m = tsem.get("meaning", "")
    if tsem.get("open_vocabulary") and " — " in m:
        head, _, rest = m.partition(" — ")
        role = rest[rest.rfind("("):] if "(" in rest else ""
        return f"{head} {role}".strip()
    return m


def _label(sem: dict) -> str:
    if sem.get("source") == "verified":
        return "verified from database comment"
    if sem.get("uncertain"):
        return f"uncertain, confidence {sem['confidence']}"
    kind = "inferred" if sem.get("source") in ("ai_inferred", "heuristic") else sem.get("source", "inferred")
    return f"{kind}, confidence {sem['confidence']}"


def _doc(object_key: str, doc_type: str, text: str, payload: dict, *, table: str = "", column: str = "",
         schema: str = "", verification: str = "mixed", confidence: float = 1.0) -> dict:
    return {"object_key": object_key, "doc_type": doc_type, "schema_name": schema or "", "table_name": table,
            "column_name": column, "text": text, "payload": payload, "verification": verification,
            "confidence": confidence, "content_hash": _hash(doc_type, text, payload)}


def _col_value_summary(p: dict) -> str:
    if not p:
        return ""
    parts = []
    if p.get("min") is not None and p.get("value_kind") in ("numeric", "date", "datetime", "date_text",
                                                             "datetime_text"):
        parts.append(f"range {p['min']} to {p['max']}")
        if p.get("avg") is not None and p.get("value_kind") == "numeric":
            parts.append(f"average {round(p['avg'], 2)}")
    if p.get("distinct") is not None and p.get("non_null"):
        parts.append(f"{p['distinct']} distinct values in sample")
    if p.get("null_fraction"):
        parts.append(f"{round(p['null_fraction'] * 100)}% null")
    return "; ".join(parts)


def build_documents(schema, states: dict, relationships: list[dict], definitions: dict, *, label: str,
                    semantic_mode: str, max_column_docs: int = 80, previous_cards: dict | None = None) -> list[dict]:
    docs: list[dict] = []
    default_schema = schema.default_schema or ""
    referenced_by: dict[str, list[str]] = {}
    outgoing: dict[str, list[str]] = {}
    for r in relationships:
        tag = "" if r["kind"] == "verified" else " (inferred)"
        referenced_by.setdefault(r["parent_table"], []).append(
            f"{r['child_table']}.{r['child_column']}{tag}")
        outgoing.setdefault(r["child_table"], []).append(
            f"{r['child_column']} -> {r['parent_table']}.{r['parent_column']}{tag}")

    tables = [t for t in schema.tables if t in states]
    n_views = sum(1 for t in tables if schema.tables[t].get("kind") == "view")
    entities = [states[t]["semantics"]["table"]["meaning"] for t in tables
                if not states[t]["semantics"]["table"].get("uncertain") and schema.tables[t]["kind"] == "table"][:25]
    db_text = (f"Database ({schema.dialect}) {label}. {len(tables) - n_views} tables and {n_views} views"
               f" in schema {default_schema or 'default'}. Main subjects (inferred): {', '.join(entities) or 'unclear'}."
               f" Table names: {', '.join(tables[:60])}.")
    docs.append(_doc("db", "database", db_text,
                     {"dialect": schema.dialect, "schemas": schema.schema_names, "tables": len(tables),
                      "views": n_views, "semantic_mode": semantic_mode},
                     schema=default_schema, verification="mixed", confidence=0.8))

    for table in tables:
        info = schema.tables[table]
        sem = states[table]["semantics"]
        tsem = sem["table"]
        prof = states[table]["profile"]
        prof_cols = prof.get("columns", {})
        row_count = prof.get("row_count")

        col_bits = []
        for c in info["columns"][:60]:
            csem = sem["columns"].get(c["name"], {})
            meaning = csem.get("meaning") or ""
            col_bits.append(f"{c['name']} ({meaning})" if meaning and not csem.get("uncertain") else c["name"])
        lines = [
            f"{'View' if info['kind'] == 'view' else 'Table'}: {table}",
            f"Likely meaning: {_searchable_meaning(tsem)} [{_label(tsem)}]",
            f"Words: {lexicon.expand_identifier_phrase(table)}",
            f"Description: {tsem.get('description', '')}",
            "Columns: " + "; ".join(col_bits) + (" ..." if len(info["columns"]) > 60 else ""),
        ]
        if info.get("primary_key"):
            lines.append("Primary key: " + ", ".join(info["primary_key"]))
        uniques = [u["columns"] for u in info.get("unique_constraints", []) if u["columns"]]
        if uniques:
            lines.append("Unique constraints: " + "; ".join(", ".join(c) for c in uniques[:6]))
        checks = [c["sqltext"] for c in info.get("check_constraints", []) if c.get("sqltext")]
        if checks:
            lines.append("Check constraints: " + "; ".join(checks[:3]))
        if outgoing.get(table):
            lines.append("Links to: " + "; ".join(outgoing[table]))
        if referenced_by.get(table):
            lines.append("Referenced by: " + ", ".join(referenced_by[table][:12]))
        if row_count is not None:
            lines.append(f"Approximate rows: {row_count}")
        if info.get("indexes"):
            lines.append("Indexed columns: " + ", ".join(sorted({c for i in info["indexes"] for c in i["columns"]})))
        verification = "verified" if tsem.get("source") == "verified" else "mixed"
        docs.append(_doc(
            f"table:{table}", "table", "\n".join(lines),
            {"table": table, "kind": tsem.get("kind"), "meaning": tsem["meaning"], "confidence": tsem["confidence"],
             "source": tsem["source"], "uncertain": tsem["uncertain"], "description": tsem.get("description", ""),
             "row_count": row_count, "primary_key": info.get("primary_key", []),
             "columns": [c["name"] for c in info["columns"]],
             **({"data_rules": (tsem.get("data_card") or {}).get("rules")} if (tsem.get("data_card") or {}).get("rules") else {}),
             **{k: tsem[k] for k in ("state", "alternatives", "entity_type", "domain", "high_impact", "requires_approval", "semantic_version", "evidence",
                                         "open_vocabulary", "conflict", "ambiguous_token", "alternatives_hint")
                if k in tsem}},
            table=table, schema=default_schema, verification=verification, confidence=tsem["confidence"]))

        ranked = sorted(info["columns"], key=lambda c: (
            ROLE_PRIORITY.get(sem["columns"].get(c["name"], {}).get("role", "unknown"), 5),
            info["columns"].index(c)))[:max_column_docs]
        for c in ranked:
            name = c["name"]
            csem = sem["columns"].get(name, {"meaning": "", "role": "unknown", "confidence": 0.3,
                                             "source": "heuristic", "evidence": [], "uncertain": True})
            p = prof_cols.get(name, {})
            flags = []
            if name in info.get("primary_key", []):
                flags.append("primary key")
            if not c.get("nullable", True):
                flags.append("not null")
            col_lines = [
                f"Column: {table}.{name} [{c['type']}{', ' + ', '.join(flags) if flags else ''}]",
                f"Likely meaning: {csem['meaning'] or 'unknown'} [{_label(csem)}]; role: {csem['role'].replace('_', ' ')}",
                f"Words: {lexicon.expand_identifier_phrase(name)}; in table {lexicon.expand_identifier_phrase(table)}",
            ]
            if csem.get("evidence"):
                col_lines.append("Evidence: " + "; ".join(csem["evidence"][:3]))
            summary = _col_value_summary(p)
            if summary:
                col_lines.append("Data: " + summary)
            if p.get("sensitive"):
                col_lines.append(f"Contains sensitive {p['sensitive']} data; values are never indexed.")
            docs.append(_doc(
                f"column:{table}.{name}", "column", "\n".join(col_lines),
                {"table": table, "column": name, "type": c["type"], "role": csem["role"],
                 "meaning": csem["meaning"], "confidence": csem["confidence"], "source": csem["source"],
                 "uncertain": csem["uncertain"], "nullable": c.get("nullable", True),
                 "sensitive": p.get("sensitive"), "range": [p.get("min"), p.get("max")] if p.get("min") is not None else None,
                 **{k: csem[k] for k in csem if k.startswith("fin_")}},
                table=table, column=name, schema=default_schema,
                verification="verified" if csem["source"] == "verified" else "mixed", confidence=csem["confidence"]))

            if p.get("top_values") and not p.get("sensitive"):
                vm = csem.get("value_meanings") or {}
                vals = ", ".join(f"{v[0]} ({v[1]}" + (f"; read as {vm[str(v[0])]}" if str(v[0]) in vm else "") + ")" for v in p["top_values"])
                docs.append(_doc(
                    f"values:{table}.{name}", "value_profile",
                    f"Values of {table}.{name} (observed in a sample, {csem['meaning'] or name}): {vals}",
                    {"table": table, "column": name, "top_values": p["top_values"], **({"meanings": vm} if vm else {})},
                    table=table, column=name, schema=default_schema, verification="observed", confidence=0.9))

    for r in relationships:
        key = f"rel:{r['child_table']}.{r['child_column']}->{r['parent_table']}.{r['parent_column']}"
        child_m = states.get(r["child_table"], {}).get("semantics", {}).get("table", {}).get("meaning", r["child_table"])
        parent_m = states.get(r["parent_table"], {}).get("semantics", {}).get("table", {}).get("meaning", r["parent_table"])
        if r["kind"] == "verified":
            status = "declared foreign key (verified)"
        else:
            status = (f"INFERRED, not a declared foreign key (confidence {r['confidence']}, "
                      f"{round(r.get('containment', 0) * 100)}% value overlap)")
        text = (f"Relationship: {r['child_table']}.{r['child_column']} -> {r['parent_table']}.{r['parent_column']} "
                f"[{status}]\nEach {child_m} row refers to a {parent_m} row; join on "
                + " AND ".join(f"{a} = {b}" for a, b in [(r["child_column"], r["parent_column"])]
                               + [tuple(x) for x in r.get("extra_pairs") or [] if len(x) == 2 and x[1]]) + ".")
        if r.get("evidence"):
            text += "\nEvidence: " + "; ".join(r["evidence"])
        if r.get("ambiguous"):
            text += "\nAmbiguous: other candidate parents: " + ", ".join(r.get("alternatives", []))
        if r.get("category") == "audit":   # RC-14: actor stamps (who created / changed the row) are not business relationships
            text = "Audit reference (who acted on the row): " + text
        docs.append(_doc(key, "audit_reference" if r.get("category") == "audit" else "relationship", text, dict(r),
                         table=r["child_table"], column=r["child_column"], schema=default_schema, verification=r["kind"],
                         confidence=r["confidence"]))

    for object_key, definition in definitions.items():
        docs.append(_doc(f"def:{object_key}", "user_definition",
                         f"User-confirmed definition of {object_key}: {definition}",
                         {"object": object_key, "definition": definition},
                         table=(object_key[len("column:"):].rpartition(".")[0] if object_key.startswith("column:")
                                else object_key.split(":", 1)[-1]), schema=default_schema,
                         verification="user_confirmed", confidence=1.0))
    _attach_semantic_cards(schema, states, docs, relationships, previous_cards)
    return docs


def semantic_card(table: str, info: dict, tsem: dict, cols_sem: dict, neighbours: list) -> str:
    """A short natural-language card describing a table by its combined evidence: interpreted meaning (only when not merely a
    guess), readable name words, column meanings/names, and neighbouring tables. Encoded by the sentence model for retrieval."""
    meaning = (tsem.get("meaning") or "").split(" (")[0].replace("possibly ", "")
    if meaning.startswith("unclear"):
        meaning = ""
    cols = []
    for c in info["columns"][:16]:
        m = (cols_sem.get(c["name"]) or {}).get("meaning") or ""
        words = m if m and "unclear" not in m and "unresolved" not in m else lexicon.expand_identifier_phrase(c["name"])
        cols.append(words.split(" (")[0].replace("_", " "))
    parts = [p for p in (meaning, lexicon.expand_identifier_phrase(table)) if p]
    text = "; ".join(dict.fromkeys(parts)) + ". Columns: " + ", ".join(dict.fromkeys(cols))
    if neighbours:
        text += ". Related to: " + ", ".join(lexicon.expand_identifier_phrase(n) for n in neighbours[:4])
    return text[:400]


def _attach_semantic_cards(schema, states: dict, docs: list, relationships: list, previous: dict | None = None) -> None:
    """Sentence-model vectors of each table's semantic card. A card whose text is unchanged since the previous build reuses its
    vector (previous: card text -> encoded vector), so an incremental re-index encodes only the tables whose card changed."""
    from core.rag import sentence_encoder
    if not sentence_encoder.available():
        return
    nb: dict = {}
    for r in relationships:
        nb.setdefault(r["child_table"], []).append(r["parent_table"])
        nb.setdefault(r["parent_table"], []).append(r["child_table"])
    table_docs = [d for d in docs if d["doc_type"] == "table" and d["table_name"] in schema.tables]
    cards = []
    for d in table_docs:
        t = d["table_name"]
        sem = (states.get(t) or {}).get("semantics") or {}
        cards.append(semantic_card(t, schema.tables[t], sem.get("table") or {}, sem.get("columns") or {}, sorted(set(nb.get(t, [])) - {t})))
    if not cards:
        return
    previous = previous or {}
    todo = [c for c in dict.fromkeys(cards) if c not in previous]
    fresh = dict(zip(todo, sentence_encoder.encode(todo))) if todo else {}
    for d, card in zip(table_docs, cards):
        d["payload"]["semantic_card"] = card
        if card in fresh:
            d["payload"]["semantic_vec"] = base64.b64encode(fresh[card].astype(np.float16).tobytes()).decode()
        else:
            d["payload"]["semantic_vec"] = previous[card]
