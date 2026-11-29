"""The Database Overview page: what a connected database contains, in plain words, built only from what DataPilot discovered
(the schema itself, the semantic index's readings of tables and columns, and the relationships found or declared) and from
meanings people confirmed in the data dictionary. Nothing is written by hand and nothing is invented:

  * every description carries its certainty - "confirmed" (a person confirmed it, or the database declares it), "likely" (DataPilot
    is fairly sure), "uncertain" (DataPilot's best guess) or "unknown" (not understood; no description is shown, only that fact);
  * only tables and columns the viewer's data policies let them see are included; no sample values or row contents are included;
  * relationships a person rejected are left out; inferred ones say they are inferred and how confident DataPilot is.
"""
from __future__ import annotations

import re

STATUS = {"confirmed": "confirmed", "confident": "likely", "possible": "uncertain", "ambiguous": "unknown", "unknown": "unknown"}
STATUS_LABEL = {"confirmed": "Confirmed", "likely": "DataPilot is fairly sure", "uncertain": "Best guess - not confirmed",
                "unknown": "Not understood yet"}
KIND_GROUP = {
    "entity": ("records", "Main records", "The people, accounts, products or other things the organisation keeps track of."),
    "transaction": ("activity", "Activity and transactions", "Events that happen over time, such as payments, orders or changes."),
    "lookup": ("reference", "Reference lists and codes", "Short lists that explain codes used elsewhere (types, statuses, categories)."),
    "bridge": ("links", "Links between records", "Tables that connect records of two other tables to each other."),
    "view": ("views", "Saved views", "Ready-made views defined in the database on top of other tables."),
}
OTHER_GROUP = ("other", "Other tables", "Tables whose purpose DataPilot could not classify.")
ROLE_WORDS = {
    "identifier": "identifier", "foreign_key": "link to another table", "monetary_amount": "money amount", "quantity": "quantity",
    "date": "date", "datetime": "date and time", "flag": "yes / no flag", "category": "category", "status": "status", "name": "name",
    "description": "description", "text": "text", "email": "email address", "phone": "phone number", "address": "address",
    "percentage": "percentage", "count": "count", "code": "code", "url": "web address", "measure": "measurement",
}
IMPORTANT_ROLES = {"identifier", "foreign_key", "monetary_amount", "date", "datetime", "status", "category", "name", "quantity"}
_PLACEHOLDER = re.compile(r"^\s*(unclear|unknown|n/?a|none|not sure|no description|todo|tbd|\?+)\b", re.I)


def _clean(text: str) -> str:
    t = " ".join(str(text or "").split())
    t = re.sub(r"\s*\(unconfirmed\)\s*$", "", t, flags=re.I)
    t = re.sub(r"^possibly\s+", "", t, flags=re.I)
    return t[:1].upper() + t[1:] if t else ""


def _type_word(sql_type: str) -> str:
    t = (sql_type or "").lower()
    if any(k in t for k in ("int", "num", "dec", "real", "float", "double", "money")):
        return "number"
    if "date" in t or "time" in t:
        return "date / time"
    if "bool" in t or "bit" == t:
        return "yes / no"
    if any(k in t for k in ("char", "text", "clob", "string")):
        return "text"
    if "blob" in t or "binary" in t:
        return "binary data"
    return t or "value"


def _describe(entry: dict) -> tuple[str, str | None, str | None]:
    """(status, description or None, source) for one table or column entry of data_dictionary.listing()."""
    conf = entry.get("confirmed") or {}
    if conf.get("text") and not conf.get("stale"):
        return "confirmed", _clean(conf["text"]), "confirmed by a person"
    status = STATUS.get(entry.get("state") or "unknown", "unknown")
    meaning = entry.get("meaning") or ""
    if status == "unknown" or not meaning.strip() or _PLACEHOLDER.match(meaning):
        return "unknown", None, None
    if status == "confirmed":
        return "confirmed", _clean(meaning), "confirmed by a person" if entry.get("source") == "user_confirmed" else "declared in the database"
    return status, _clean(meaning), "discovered by DataPilot"


def _rel_status(r: dict) -> tuple[str, str]:
    if r.get("status") == "confirmed":
        return "confirmed", "Confirmed by a person"
    if r.get("status") == "declared" or r.get("kind") == "verified":
        return "confirmed", "Declared in the database"
    conf = r.get("confidence")
    pct = f" ({round(float(conf) * 100)}% confident)" if isinstance(conf, (int, float)) else ""
    return ("likely" if isinstance(conf, (int, float)) and conf >= 0.8 else "uncertain"), "Found by DataPilot from the data, not confirmed" + pct


def _cardinality_words(card: str | None) -> str:
    return {"many_to_one": "many rows can point to the same", "one_to_one": "each row matches at most one",
            "one_to_many": "one row can be referred to by many"}.get((card or "").lower(), "")


def build(listing: dict, visible_schema, *, database_name: str, index_state: str | None, db_type: str = "") -> dict:
    tables_in = {t["table"]: t for t in listing.get("tables") or [] if t["table"] in visible_schema.tables}
    visible_cols = {t: {c["name"] for c in info["columns"]} for t, info in visible_schema.tables.items()}

    rels = []
    for r in listing.get("relationships") or []:
        if r.get("status") == "rejected":
            continue
        ct, cc, pt, pc = r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]
        if cc not in visible_cols.get(ct, ()) or pc not in visible_cols.get(pt, ()):
            continue
        status, label = _rel_status(r)
        rels.append({"from_table": ct, "from_column": cc, "to_table": pt, "to_column": pc, "status": status, "status_label": label,
                     "sentence": f"Each row of {ct} refers to a row of {pt} (its {cc} matches {pt}.{pc}).",
                     "cardinality": _cardinality_words(r.get("cardinality"))})

    degree: dict = {}
    for r in rels:
        for t in (r["from_table"], r["to_table"]):
            degree[t] = degree.get(t, 0) + 1

    tables = []
    for name, info in visible_schema.tables.items():
        entry = tables_in.get(name, {"state": "unknown", "columns": []})
        status, desc, source = _describe(entry)
        group = KIND_GROUP.get(entry.get("kind"), OTHER_GROUP) if status != "unknown" or entry.get("kind") else OTHER_GROUP
        cols_in = {c["column"]: c for c in entry.get("columns") or []}
        columns = []
        for c in info["columns"]:
            ce = cols_in.get(c["name"], {"state": "unknown"})
            cst, cdesc, csrc = _describe(ce)
            role = ce.get("role") if cst != "unknown" else None
            links = [r for r in rels if r["from_table"] == name and r["from_column"] == c["name"]]
            columns.append({"name": c["name"], "type": _type_word(str(c.get("type") or ce.get("type") or "")), "status": cst,
                            "status_label": STATUS_LABEL[cst], "description": cdesc, "source": csrc,
                            "kind": ROLE_WORDS.get(role or "", None),
                            "links_to": [f"{r['to_table']}.{r['to_column']}" for r in links],
                            "important": bool(links) or c.get("primary_key") or (role in IMPORTANT_ROLES and cst in ("confirmed", "likely"))})
        columns.sort(key=lambda x: (not x["important"],))
        related = sorted({r["to_table"] for r in rels if r["from_table"] == name} | {r["from_table"] for r in rels if r["to_table"] == name})
        tables.append({"name": name, "status": status, "status_label": STATUS_LABEL[status], "description": desc, "source": source,
                       "group": group[0], "row_count": entry.get("row_count"), "column_count": len(columns),
                       "understood_columns": sum(1 for c in columns if c["status"] != "unknown"), "columns": columns,
                       "related_tables": related, "connections": degree.get(name, 0)})

    groups = []
    for key, title, blurb in [*KIND_GROUP.values(), OTHER_GROUP]:
        members = sorted((t for t in tables if t["group"] == key), key=lambda t: (-t["connections"], t["name"]))
        if members:
            groups.append({"key": key, "title": title, "description": blurb, "tables": [t["name"] for t in members]})

    # areas: tables joined by relationships form one area of the database (connected components)
    parent = {t["name"]: t["name"] for t in tables}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for r in rels:
        if r["from_table"] in parent and r["to_table"] in parent:
            parent[find(r["from_table"])] = find(r["to_table"])
    comps: dict = {}
    for t in tables:
        comps.setdefault(find(t["name"]), []).append(t["name"])
    areas = []
    for members in comps.values():
        if len(members) < 2:
            continue
        hub = max(members, key=lambda n: (degree.get(n, 0), n))
        areas.append({"hub": hub, "tables": sorted(members), "relationship_count": sum(1 for r in rels if r["from_table"] in members)})
    areas.sort(key=lambda a: -len(a["tables"]))
    standalone = sorted(t["name"] for t in tables if degree.get(t["name"], 0) == 0)

    understood = [t for t in tables if t["status"] != "unknown"]
    main = sorted((t for t in understood if t["status"] in ("confirmed", "likely")),
                  key=lambda t: (-t["connections"], -(t["row_count"] or 0), t["name"]))[:6]
    counts = {s: sum(1 for t in tables if t["status"] == s) for s in STATUS_LABEL}
    analysing = index_state in ("pending", "running", "busy", "queued")
    if not tables:
        about = "DataPilot found no tables you are allowed to see in this database."
    elif analysing and not understood:
        about = (f"This database has {len(tables)} table{'s' if len(tables) != 1 else ''}. DataPilot is analysing it right now; "
                 "descriptions of its tables, columns and connections appear here as soon as the analysis finishes.")
    elif index_state is None:
        about = (f"This database has {len(tables)} tables. DataPilot has not studied it yet, so only the names and types of its "
                 "tables and columns are shown; descriptions appear after a SQL Expert runs the analysis.")
    else:
        parts = [f"This database has {len(tables)} table{'s' if len(tables) != 1 else ''}"]
        if groups:
            parts.append(" - " + ", ".join(f"{len(g['tables'])} {g['title'].lower()}" for g in groups))
        about = "".join(parts) + f". DataPilot understood {len(understood)} of them"
        about += (f"; {counts['unknown']} are not understood yet." if counts["unknown"] else ".")
        if main:
            names = [t["name"] for t in main]
            about += " The central subjects are " + (", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]) + "."
    return {"database": database_name, "db_type": db_type, "analysed": index_state is not None, "analysing": analysing,
            "index_state": index_state, "about": about,
            "counts": {"tables": len(tables), "relationships": len(rels), **counts,
                       "columns": sum(t["column_count"] for t in tables),
                       "understood_columns": sum(t["understood_columns"] for t in tables)},
            "status_labels": STATUS_LABEL, "groups": groups, "areas": areas, "standalone_tables": standalone,
            "tables": sorted(tables, key=lambda t: t["name"].lower()), "relationships": rels}
