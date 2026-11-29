"""Stage 5 - Relationship discovery from the data, with names physically hidden.

The relationship engine (core/rag/relationships.py: candidate keys, value containment, coverage, key-range fit, conditional and
composite references, sibling and alternate-key passes, exact referential checks) runs against a MASKED copy of the database:
on SQLite a private in-memory connection ATTACHes the database read-only and exposes every table and column through a temporary
view with an opaque alias (zqt3.zqc41). No table or column name can support, veto or break a tie - the engine falls back to its
data-only rules everywhere. Names come back only in stage 10.

On top of the single-column references this stage adds, from earlier stages:
  - composite references: column pairs of a child whose value pairs fall inside a parent's composite key (stage 4);
  - bridges: tables whose composite key is made of references to two parents (many-to-many between those parents);
  - indirect relationships: parent <- bridge -> parent paths, and self-references (hierarchies);
  - a DATA tier per relationship (observed / strong / supported / weak / ambiguous) from containment, coverage, key-range fit,
    the number of distinct values checked and the value types of both sides (stage 3); a 'reference' whose values are dates,
    amounts or fractions is rejected as a measure that happens to overlap a key range."""
from __future__ import annotations

import itertools
import re
import sqlite3
from dataclasses import replace

from core.rag import relationships
from core.understanding.common import Reader, claim, tier_of

INT_TYPES = {"integer_key_like", "integer_reference", "small_integer", "integer", "year"}
DATE_TYPES = {"date", "datetime"}
CODE_TYPES = {"code", "three_letter_code", "two_letter_code", "category", "label", "text"}
NEVER_REFERENCE = {"amount", "decimal_measure", "fraction", "date", "datetime", "boolean", "free_text", "email", "url", "percentage",
                   "currency_amount", "json", "label"}   # labels: near-unique human-readable text ('Person 17'), not codes


# ------------------------------------------------------------------------------------------------------------------ masking
class Masked:
    """A read-only, name-free view of a SQLite database: aliases zqt<i> for tables and zqc<j> for columns (globally unique)."""

    def __init__(self, engine, schema, profiles: dict):
        from sqlalchemy import create_engine
        from sqlalchemy.pool import StaticPool
        self.t_fwd, self.c_fwd, self.t_back, self.c_back = {}, {}, {}, {}
        j = 0
        for i, (t, info) in enumerate(schema.tables.items()):
            if info.get("kind") not in ("table", None):
                continue
            a = f"zqt{i}"
            self.t_fwd[t], self.t_back[a] = a, t
            for c in info["columns"]:
                ca = f"zqc{j}"
                j += 1
                self.c_fwd[(t, c["name"])], self.c_back[(a, ca)] = ca, (t, c["name"])
        path = engine.url.database
        qi = lambda n: '"' + str(n).replace('"', '""') + '"'  # noqa: E731
        views = []
        for t, a in self.t_fwd.items():
            cols = ", ".join(f"{qi(c['name'])} AS {qi(self.c_fwd[(t, c['name'])])}" for c in schema.tables[t]["columns"])
            views.append(f"CREATE TEMP VIEW {qi(a)} AS SELECT {cols} FROM src.{qi(t)}")

        def creator():
            conn = sqlite3.connect(":memory:", uri=True, check_same_thread=False)
            conn.execute("ATTACH DATABASE ? AS src", (f"file:{path}?mode=ro",))
            for v in views:
                conn.execute(v)
            return conn
        self.engine = create_engine("sqlite://", creator=creator, poolclass=StaticPool)
        tables = {}
        for t, a in self.t_fwd.items():
            info = schema.tables[t]
            cf = lambda c, t=t: self.c_fwd.get((t, c), c)  # noqa: E731
            tables[a] = {**info, "kind": "table", "definition": None,
                         "columns": [{**c, "name": cf(c["name"])} for c in info["columns"]],
                         "primary_key": [cf(c) for c in info.get("primary_key") or []],
                         "foreign_keys": [{**fk, "column": cf(fk["column"]), "ref_table": self.t_fwd.get(fk["ref_table"], fk["ref_table"]),
                                           "ref_column": self.c_fwd.get((fk["ref_table"], fk["ref_column"]), fk["ref_column"])}
                                          for fk in info.get("foreign_keys") or []],
                         "unique_constraints": [{**u, "columns": [cf(c) for c in u.get("columns") or []]} for u in info.get("unique_constraints") or []],
                         "indexes": [{**x, "name": None, "columns": [cf(c) for c in x.get("columns") or []]} for x in info.get("indexes") or []]}
        self.schema = replace(schema, tables=tables, schema_text="", table_fingerprints={self.t_fwd.get(k, k): v for k, v in schema.table_fingerprints.items()})
        self.profiles = {}
        for t, a in self.t_fwd.items():
            p = dict(profiles.get(t) or {})
            p["columns"] = {self.c_fwd[(t, c)]: _with_exact(v) for c, v in (p.get("columns") or {}).items() if (t, c) in self.c_fwd}
            self.profiles[a] = p

    def unmask_text(self, s: str) -> str:
        s = re.sub(r"\b(zqt\d+)\.(zqc\d+)\b", lambda m: ".".join(self.c_back.get((m.group(1), m.group(2)), (m.group(1), m.group(2)))), s)
        cols = {ca: c for (_a, ca), (_t, c) in self.c_back.items()}
        s = re.sub(r"\bzqc\d+\b", lambda m: cols.get(m.group(0), m.group(0)), s)
        return re.sub(r"\bzqt\d+\b", lambda m: self.t_back.get(m.group(0), m.group(0)), s)

    def unmask(self, obj):
        if isinstance(obj, str):
            return self.unmask_text(obj)
        if isinstance(obj, list):
            return [self.unmask(x) for x in obj]
        if isinstance(obj, dict):
            out = {k: self.unmask(v) for k, v in obj.items()}
            for side in ("child", "parent"):
                tk, ck = f"{side}_table", f"{side}_column"
                if tk in obj and ck in obj:
                    t, c = self.c_back.get((obj[tk], obj[ck]), (self.t_back.get(obj[tk], obj[tk]), obj[ck]))
                    out[tk], out[ck] = t, c
            return out
        return obj

    def close(self):
        self.engine.dispose()


def _with_exact(p: dict) -> dict:
    """Stage-2 exact counts replace the sample's distinct count and uniqueness (a sample of 500 rows shows 350 of 3,052 codes and
    makes a 99%-covering reference look like an 11% one)."""
    ex = p.get("exact") or {}
    if not ex.get("non_null"):
        return p
    q = dict(p)
    q["distinct"] = ex["distinct"]
    q["uniqueness"] = round(ex["distinct"] / ex["non_null"], 4)
    return q


# ---------------------------------------------------------------------------------------------------------------- discovery
def discover(engine, schema, structure: dict, profiles: dict, patterns: dict, crosscol: dict, reader: Reader,
             max_probes: int = 600) -> dict:
    declared = relationships.declared_relationships(schema)
    for r in declared:
        r["data_tier"] = "observed"
        r["data_confidence"] = 1.0
    inferred, masked_ok = [], False
    if engine.dialect.name == "sqlite" and engine.url.database not in (None, "", ":memory:"):
        m = Masked(engine, schema, profiles)
        try:
            raw = relationships.infer_relationships(m.engine, m.schema, m.profiles, max_probes=max_probes)
            inferred = [m.unmask(r) for r in raw]
            masked_ok = True
        finally:
            m.close()
    vt = lambda t, c: (((patterns.get(t) or {}).get(c) or {}).get("value_type") or {}).get("value")  # noqa: E731
    rels = []
    pd = lambda t, c: ((((profiles.get(t) or {}).get("columns") or {}).get(c) or {}).get("exact") or {}).get("distinct")  # noqa: E731
    for r in inferred:
        _data_tier(r, vt(r["child_table"], r["child_column"]), vt(r["parent_table"], r["parent_column"]), pd(r["parent_table"], r["parent_column"]))
        rels.append(r)
    comps = _composite_refs(reader, schema, structure, crosscol, patterns, declared + rels)
    _key_qualifiers(rels, comps)
    rels += comps
    _mark_implied(rels)
    usable = [r for r in declared + rels if r.get("data_tier") in ("observed", "strong", "supported")]
    return {"declared": declared, "inferred": rels, "names_hidden": masked_ok,
            "bridges": _bridges(schema, crosscol, usable), "self_references": [r for r in usable if r["child_table"] == r["parent_table"]],
            "graph": _graph(usable)}


def _data_tier(r: dict, child_type, parent_type, pdist=None) -> None:
    v = r.get("validation") or {}
    ex = v.get("exact_check") or {}
    contain = r.get("containment") or 0
    if ex.get("child_rows"):
        contain = 1 - (ex.get("orphan_rows") or 0) / ex["child_rows"]
    cov, fit = v.get("coverage"), v.get("range_fit")
    n = v.get("child_values_checked") or 0
    ev = [f"{round(100 * contain, 1)}% of child values exist in the parent key ({n} distinct values checked)"]
    if cov is not None:
        ev.append(f"the child references {round(100 * cov)}% of the parent keys")
    if fit is not None:
        ev.append(f"child values span {round(100 * fit)}% of the parent key range")
    if child_type in NEVER_REFERENCE:
        conf, ev = 0.1, ev + [f"the child values are {child_type} values: a measure or a date, not a reference"]
    elif parent_type in NEVER_REFERENCE:
        conf, ev = 0.1, ev + [f"the parent column holds {parent_type} values: unique by accident, not a key"]
    else:
        conf = contain
        conf *= 1.0 if n >= 30 else 0.9 if n >= 10 else 0.7
        conf *= 1.0 if (cov or 0) >= 0.5 or (fit or 0) >= 0.9 else 0.8 if (cov or 0) >= 0.2 else 0.6
        if (r.get("provenance") or {}).get("normalized"):
            conf *= 0.95
            if r.get("cardinality") == "one-to-one":
                # unique codes ('SKU-00001') that equal another table's integer keys only once prefixes and zero padding are
                # stripped: most likely the table's own code numbering, not a reference
                conf *= 0.5
                ev.append("matches only after stripping prefixes / padding, and the child values are unique: probably the "
                          "table's own code numbering")
        if r.get("condition"):
            ev.append(f"valid only when {r['condition']['column']} in {r['condition']['values']}")
        small_parent = pdist is not None and pdist <= 100
        if (n < 30 or small_parent) and child_type in ("small_integer", "integer", "integer_reference", "integer_key_like"):
            # a few small integers inside a small key range: a quantity, a count or a size fits as well as a reference
            # (party size 1-12 vs 12 outlets); the data cannot exclude the coincidence
            conf = min(conf, 0.7)
            r["coincidence_prone"] = True
            ev.append(f"{n} distinct small integers into a key domain of {pdist if pdist is not None else '?'} values: a quantity or count "
                      "would overlap this key range too")
    amb = bool(r.get("ambiguous"))
    if amb:
        ev.append("other parents fit as well: " + ", ".join(r.get("alternatives") or []))
    r["data_confidence"] = round(conf, 3)
    r["data_tier"] = tier_of(conf, ambiguous=amb)
    r["data_evidence"] = ev
    r["stage"] = 5


def _key_qualifiers(rels, composites) -> None:
    """A column that is a part of a verified composite reference (order, line -> order line) is explained by it: a small-range
    single-column match of that part with another, small table (line numbers 1..6 vs a 6-row lookup) is weak evidence."""
    parts = {}
    for r in composites:
        if r.get("data_tier") in ("observed", "strong", "supported"):
            for c in r["child_columns"][1:]:
                parts[(r["child_table"], c)] = r
    for r in rels:
        comp = parts.get((r["child_table"], r["child_column"]))
        if not comp or r.get("type") == "composite" or r["parent_table"] == comp["parent_table"]:
            continue
        if (r.get("validation") or {}).get("child_values_checked", 99) >= 30:
            continue
        r["data_confidence"] = min(r.get("data_confidence", 0), 0.4)
        r["data_tier"] = "weak"
        r.setdefault("data_evidence", []).append(f"{r['child_column']} is part of the composite reference to {comp['parent_table']}; "
                                                  f"its small value range overlapping {r['parent_table']} may be a coincidence")


def _tclass(t):
    return "int" if t in INT_TYPES else "date" if t in DATE_TYPES else "code" if t in CODE_TYPES else None


def _composite_refs(reader, schema, structure, crosscol, patterns, known, cap: int = 20000) -> list:
    """Child column pairs whose value pairs lie inside a parent's composite key. Each column's distinct values are read once
    (capped); a pair is tested only when both columns separately fall inside the key columns' domains, then its distinct value
    pairs are checked against the key's pairs in memory (no correlated subquery on an unindexed composite key)."""
    q = reader.q
    vt = lambda t, c: (((patterns.get(t) or {}).get(c) or {}).get("value_type") or {}).get("value")  # noqa: E731
    have = {(r["child_table"], r["child_column"], r["parent_table"]) for r in known}
    doms: dict = {}

    def dom(t, c):
        if (t, c) not in doms:
            got = reader.all(reader.limit(f"SELECT DISTINCT {q(c)} FROM {q(t)} WHERE {q(c)} IS NOT NULL", cap))
            doms[(t, c)] = None if got is None else {str(r[0]).strip() for r in got}
        return doms[(t, c)]

    def own_key(t, c):
        return any(k["value"] == [c] and not k.get("accidental") for k in (crosscol.get(t) or {}).get("keys", []))

    def inside(a, b):
        return bool(a) and b is not None and len(a & b) / len(a) >= 0.95

    out = []
    for p, res in crosscol.items():
        for k in (res or {}).get("keys", []):
            if len(k["value"]) != 2 or k.get("accidental"):
                continue
            k1, k2 = k["value"]
            want = (_tclass(vt(p, k1)), _tclass(vt(p, k2)))
            if None in want or (structure["tables"].get(p) or {}).get("rows", 0) > 300_000:
                continue
            keypairs = None
            for ct, info in schema.tables.items():
                if ct == p or info.get("kind") != "table" or not (structure["tables"].get(ct) or {}).get("rows"):
                    continue
                cols = [c["name"] for c in info["columns"]]
                for c1, c2 in itertools.permutations(cols, 2):
                    if (_tclass(vt(ct, c1)), _tclass(vt(ct, c2))) != want:
                        continue
                    if (ct, c1, p) in have and (ct, c2, p) in have:
                        continue
                    if own_key(ct, c1) or own_key(ct, c2):
                        continue   # a pair holding the child's own unique key is the reverse of a reference into it
                    if not inside(dom(ct, c1), dom(p, k1)) or not inside(dom(ct, c2), dom(p, k2)):
                        continue
                    if keypairs is None:
                        got = reader.all(f"SELECT DISTINCT {q(k1)}, {q(k2)} FROM {q(p)}") or []
                        keypairs = {(str(x).strip(), str(y).strip()) for x, y in got}
                    got = reader.all(reader.limit(f"SELECT DISTINCT {q(c1)}, {q(c2)} FROM {q(ct)} WHERE {q(c1)} IS NOT NULL AND {q(c2)} IS NOT NULL", cap))
                    if not got:
                        continue
                    pairs = {(str(x).strip(), str(y).strip()) for x, y in got}
                    n, hit = len(pairs), len(pairs & keypairs)
                    if n >= 20 and hit / n >= 0.95:
                        conf = hit / n * (1.0 if n >= 50 else 0.9)
                        out.append({"kind": "inferred", "type": "composite", "relationship_type": "composite", "child_table": ct,
                                    "child_column": c1, "parent_table": p, "parent_column": k1, "extra_pairs": [[c2, k2]],
                                    "child_columns": [c1, c2], "parent_columns": [k1, k2], "containment": round(hit / n, 3),
                                    "confidence": round(conf, 3), "data_confidence": round(conf, 3), "data_tier": tier_of(conf),
                                    "data_evidence": [f"{hit} of {n} distinct ({c1}, {c2}) pairs exist as ({k1}, {k2}) in {p}, "
                                                      f"whose key is composite"], "evidence": [], "stage": 5,
                                    "provenance": {"source": "inferred", "algorithm": "composite-key containment (stage 5)", "mode": "composite"}})
    return out


def column_pairs(r) -> list:
    """Every (child column, parent column) pair of a reference, whichever record shape it has: stage-5 composites list
    child_columns / parent_columns; the relationship engine's discriminator-qualified composites carry the leading pair in
    child_column / parent_column and the others in extra_pairs; a single-column reference is one pair."""
    if r.get("child_columns") and r.get("parent_columns"):
        return list(zip(r["child_columns"], r["parent_columns"]))
    pairs = [(r["child_column"], r["parent_column"])]
    pairs += [(c, p) for c, p in (r.get("extra_pairs") or []) if c and p]
    return pairs


def _mark_implied(rels) -> None:
    """A direct reference child.c -> Q.k that only restates a path child.c -> P.p -> Q.k through a composite reference
    (an order line's product copied from its shipment line) is IMPLIED, not a separate relationship: kept, tier lowered, not a join edge."""
    edge = {(r["child_table"], r["child_column"]): (r["parent_table"], r["parent_column"]) for r in rels
            if r.get("data_tier") in ("observed", "strong", "supported")}
    for r in rels:
        if r.get("type") != "composite":
            continue
        for cc, pc in column_pairs(r):
            nxt = edge.get((r["parent_table"], pc))
            for o in rels:
                if o is not r and o["child_table"] == r["child_table"] and o["child_column"] == cc and nxt and                         (o["parent_table"], o["parent_column"]) == nxt and o.get("type") != "composite":
                    o["relationship_type"] = "implied"
                    o["implied_via"] = f"{r['child_table']}.{cc} -> {r['parent_table']}.{pc} -> {nxt[0]}.{nxt[1]}"
                    o["data_tier"] = "weak"
                    o.setdefault("data_evidence", []).append("implied by the composite reference " + o["implied_via"])


def _bridges(schema, crosscol, rels) -> list:
    out = []
    by_child = {}
    for r in rels:
        if r["child_table"] != r["parent_table"]:
            by_child.setdefault(r["child_table"], []).append(r)
    for t, rs in by_child.items():
        cols = {r["child_column"]: r["parent_table"] for r in rs}
        keys = [k["value"] for k in (crosscol.get(t) or {}).get("keys", []) if not k.get("accidental") and len(k["value"]) >= 2]
        for k in keys:
            refs = [c for c in k if c in cols]
            if len(refs) >= 2:
                a, b = refs[:2]
                n_cols = len(schema.tables[t]["columns"])
                out.append({"table": t, "links": [[a, cols[a]], [b, cols[b]]], **claim(
                    f"{t} links {cols[a]} and {cols[b]} (many-to-many)", 0.9 if n_cols <= 4 else 0.75,
                    [f"its key ({', '.join(k)}) is made of references to {cols[a]} and {cols[b]}", f"{n_cols} columns"], stage=5)})
                break
    return out


def _graph(rels) -> dict:
    edges = {}
    for r in rels:
        edges.setdefault(r["child_table"], set()).add(r["parent_table"])
    return {t: sorted(ps) for t, ps in edges.items()}
