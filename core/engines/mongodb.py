"""Native MongoDB engine (Phase 5.7). DATAPILOT-own code (pymongo, Apache-2.0, is the only dependency; nothing copied).

MongoDB is not translated to SQL. This module provides:
- `connect`: a read-only `MongoEngine` bound to ONE database (server selection, connect and socket timeouts; retryable writes
  off; every read carries `maxTimeMS`). Nothing in DATAPILOT issues a MongoDB write command.
- `introspect`: collections and views of that database -> a document catalog. Each collection becomes a catalog object of kind
  "collection" whose "columns" are FIELD PATHS discovered from a random `$sample` of documents: nested objects as
  `a.b`, arrays as `items[]` and fields of array elements as `items[].sku`. Every path keeps its BSON type distribution and
  presence frequency (optional / inconsistent fields stay visible). Indexes (incl. unique) come from `index_information`.
  This catalog shape lets the existing knowledge base, retrieval and semantics work on documents; query GENERATION and
  EXECUTION stay native (core/mongo_query.py: aggregation pipelines).
- `profile_collection`: per field path, the same profile entry the relational profiler produces (null / missing fraction,
  distinct, uniqueness, value kinds, top values, ranges) plus `presence` and `bson_types`.
- `infer_references`: references between collections from DATA evidence: sampled values of a field (incl. array elements)
  looked up in another collection's `_id` / unique-indexed field with `$in` (bounded); BSON type agreement (ObjectId) and
  containment decide, field names only adjust confidence.
- `link_values`: question values found in string fields (anchored, case-insensitive, time-limited).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import re
import time
from collections import Counter
from decimal import Decimal
from types import SimpleNamespace

log = logging.getLogger("datapilot.mongodb")

_DB_NAME_RE = re.compile(r'^[^/\\. "$*<>:|?]{1,63}$')
ARRAY = "[]"


class MongoEngine:
    """A connection to one MongoDB database. `dialect.name` is "mongodb" so code that dispatches on the dialect can branch;
    `kind` is "document" (db_connector.is_document_engine)."""
    kind = "document"

    def __init__(self, client, database: str, label: str = ""):
        self.client = client
        self.database = database
        self.dialect = SimpleNamespace(name="mongodb")
        self.label = label
        self.samples: dict = {}          # collection -> sampled documents (one introspection pass, reused by profiling)

    @property
    def db(self):
        return self.client[self.database]

    def dispose(self) -> None:
        try:
            self.client.close()
        except Exception:  # noqa: BLE001
            pass


def _config():
    from config import Config
    return Config


def connect(host: str = "", port: str = "", database: str = "", username: str = "", password: str = "", **_ignored) -> MongoEngine:
    from core.db_connector import ConnectionError as DPConnectionError
    try:
        import pymongo
        from pymongo.errors import PyMongoError
    except ImportError as exc:
        raise DPConnectionError("MongoDB support needs the 'pymongo' package.") from exc
    if not host:
        raise DPConnectionError("A MongoDB host is required.")
    if not database or not _DB_NAME_RE.match(database):
        raise DPConnectionError("A valid MongoDB database name is required.")
    cfg = _config()
    kw = dict(host=host, port=int(port or 27017), serverSelectionTimeoutMS=5000, connectTimeoutMS=5000,
              socketTimeoutMS=int(cfg.MONGO_MAX_TIME_MS) + 5000, retryWrites=False, appname="DATAPILOT", tz_aware=True,
              directConnection=True)
    if username:
        kw.update(username=username, password=password or "", authSource=database)
    client = pymongo.MongoClient(**kw)
    try:
        client[database].command("ping")
    except PyMongoError as exc:
        client.close()
        from core.safety import redact_secrets
        raise DPConnectionError(f"Could not connect to MongoDB: {redact_secrets(str(exc))[:300]}") from exc
    return MongoEngine(client, database, label=f"{host}:{port or 27017}/{database}")


# ------------------------------------------------------------------ BSON types
def bson_type(v) -> str:
    try:
        from bson import Decimal128, ObjectId
        from bson.binary import Binary
        from bson.timestamp import Timestamp
    except ImportError:  # unit tests without pymongo
        ObjectId = Decimal128 = Binary = Timestamp = ()  # noqa: N806
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int" if -2**31 <= v < 2**31 else "long"
    if isinstance(v, float):
        return "double"
    if isinstance(v, str):
        return "string"
    if ObjectId and isinstance(v, ObjectId):
        return "objectId"
    if isinstance(v, (_dt.datetime, _dt.date)):
        return "date"
    if (Decimal128 and isinstance(v, Decimal128)) or isinstance(v, Decimal):
        return "decimal"
    if isinstance(v, dict):
        return "object"
    if isinstance(v, (list, tuple)):
        return "array"
    if (Binary and isinstance(v, Binary)) or isinstance(v, bytes):
        return "binData"
    if Timestamp and isinstance(v, Timestamp):
        return "timestamp"
    return type(v).__name__


# relational-style type names so the shared profiler / semantics treat field values by family
_SQL_TYPE = {"int": "INTEGER", "long": "BIGINT", "double": "DOUBLE", "decimal": "DECIMAL", "string": "TEXT", "bool": "BOOLEAN",
             "date": "TIMESTAMP", "objectId": "CHAR(24)", "object": "JSON", "array": "JSON", "binData": "BLOB",
             "timestamp": "TIMESTAMP", "null": "TEXT"}


def scalar(v):
    """JSON-friendly form of a BSON value (ObjectId -> hex string, dates -> ISO, Decimal128 -> Decimal)."""
    t = bson_type(v)
    if t == "objectId":
        return str(v)
    if t == "date":
        return v.isoformat()
    if t == "decimal":
        try:
            return v.to_decimal()
        except AttributeError:
            return v
    if t == "binData":
        return f"<binary {len(v)} bytes>"
    if t == "timestamp":
        return str(v)
    return v


# ------------------------------------------------------------------ field-path discovery
def walk(doc, prefix: str = "", out: dict | None = None, depth: int = 0) -> dict:
    """{path: [values]} for one document. Objects nest with '.', arrays add '[]'; elements of an array are walked under it."""
    out = {} if out is None else out
    if depth > 12:
        return out
    for k, v in (doc or {}).items():
        path = f"{prefix}.{k}" if prefix else str(k)
        out.setdefault(path, []).append(v)
        if isinstance(v, dict):
            walk(v, path, out, depth + 1)
        elif isinstance(v, list):
            ap = path + ARRAY
            for el in v[:200]:
                out.setdefault(ap, []).append(el)
                if isinstance(el, dict):
                    walk(el, ap, out, depth + 1)
    return out


def mongo_path(path: str) -> str:
    """Catalog path -> MongoDB dotted path (`items[].sku` -> `items.sku`; MongoDB traverses arrays implicitly)."""
    return path.replace(ARRAY, "")


def field_stats(docs: list) -> dict:
    """{path: {"present": docs with the path, "types": Counter, "values": [element values]}} over sampled documents."""
    stats: dict = {}
    for d in docs:
        seen = set()
        for path, vals in walk(d).items():
            s = stats.setdefault(path, {"present": 0, "types": Counter(), "values": []})
            if path not in seen:
                s["present"] += 1
                seen.add(path)
            for v in vals:
                s["types"][bson_type(v)] += 1
                if len(s["values"]) < 5000:
                    s["values"].append(v)
    return stats


def _dominant(types: Counter) -> str:
    real = Counter({t: n for t, n in types.items() if t != "null"})
    if not real:
        return "null"
    (top, n), total = real.most_common(1)[0], sum(real.values())
    if n == total:
        return top
    mix = ", ".join(f"{t} {round(100 * c / total)}%" for t, c in real.most_common(3))
    return f"mixed({mix})"


def _sample(engine: MongoEngine, name: str, size: int) -> list:
    cfg = _config()
    try:
        return list(engine.db[name].aggregate([{"$sample": {"size": int(size)}}], maxTimeMS=int(cfg.MONGO_MAX_TIME_MS)))
    except Exception as exc:  # noqa: BLE001 - a view or a restricted collection: fall back to the first documents
        log.info("$sample failed on %s (%s); using find().limit", name, type(exc).__name__)
        return list(engine.db[name].find({}, limit=int(size), max_time_ms=int(cfg.MONGO_MAX_TIME_MS)))


def introspect(engine: MongoEngine):
    from core.db_connector import SchemaInfo, table_fingerprint
    cfg = _config()
    db = engine.db
    infos = list(db.list_collections(filter={"name": {"$not": {"$regex": "^system\\."}}}))
    tables: dict = {}
    lines: list = []
    for ci in sorted(infos, key=lambda c: c["name"]):
        name, ctype = ci["name"], ci.get("type", "collection")
        docs = _sample(engine, name, cfg.MONGO_SAMPLE_DOCS)
        engine.samples[name] = docs
        stats = field_stats(docs)
        n = max(1, len(docs))
        paths = sorted(stats, key=lambda p: (p != "_id", -stats[p]["present"], p))[: int(cfg.MONGO_MAX_FIELDS_PER_COLLECTION)]
        try:
            idx = db[name].index_information() if ctype == "collection" else {}
        except Exception:  # noqa: BLE001
            idx = {}
        indexes = [{"name": iname, "columns": [k for k, _o in spec.get("key", [])], "unique": bool(spec.get("unique")) or iname == "_id_"}
                   for iname, spec in idx.items()]
        columns = []
        for p in paths:
            s = stats[p]
            dom = _dominant(s["types"])
            presence = round(s["present"] / n, 4)
            columns.append({"name": p, "type": dom, "nullable": presence < 1 or s["types"].get("null", 0) > 0, "primary_key": p == "_id",
                            "comment": None, "presence": presence, "bson_types": dict(s["types"]),
                            "path": tuple(mongo_path(p).split(".")), "array": ARRAY in p})
        try:
            est = db[name].estimated_document_count(maxTimeMS=5000) if ctype == "collection" else None
        except Exception:  # noqa: BLE001
            est = None
        tables[name] = {"kind": "collection" if ctype == "collection" else "view", "schema": None, "columns": columns,
                        "primary_key": ["_id"] if "_id" in stats else [], "foreign_keys": [],
                        "unique_constraints": [{"name": i["name"], "columns": i["columns"]} for i in indexes if i["unique"] and i["name"] != "_id_"],
                        "check_constraints": [], "indexes": [i for i in indexes if i["name"] != "_id_"], "comment": None,
                        "definition": json.dumps(ci.get("options", {}).get("pipeline"), default=str) if ctype == "view" else None,
                        "row_count": est, "row_count_exact": False, "sampled_documents": len(docs)}
        fields = ", ".join(f"{c['name']} {c['type']}" + (f" (in {round(c['presence'] * 100)}% of documents)" if c["presence"] < 1 else "")
                           for c in columns)
        lines.append(f"collection {name} (~{est if est is not None else '?'} documents; {len(docs)} sampled): {fields}")
    fps = {t: table_fingerprint(_stable_view(info)) for t, info in tables.items()}
    overall = hashlib.sha256(json.dumps(sorted(fps.items())).encode("utf-8")).hexdigest()[:32]
    return SchemaInfo(dbms="mongodb", dialect="mongodb", tables=tables, schema_text="\n".join(lines) or "(no collections found)",
                      default_schema=engine.database, schema_names=[engine.database], fingerprint=overall, table_fingerprints=fps)


def _stable_view(info: dict) -> dict:
    """What the fingerprint sees of a sampled collection: fields present in at least 20 % of the sample, with their base type.
    Rare optional fields and exact type percentages vary between random samples and must not trigger a re-index."""
    def base(t: str) -> str:
        return re.sub(r"^mixed\(([a-zA-Z]+).*$", r"mixed:\1", t)
    cols = [{**c, "type": base(c["type"]), "nullable": False} for c in info["columns"] if (c.get("presence") or 0) >= 0.2]
    return {**info, "columns": cols}


def row_counts(engine: MongoEngine, schema) -> dict:
    out = {}
    for name, info in schema.tables.items():
        if info.get("kind") != "collection":
            continue
        try:
            out[name] = (int(engine.db[name].estimated_document_count(maxTimeMS=5000)), False)
        except Exception:  # noqa: BLE001
            continue
    return out


# ------------------------------------------------------------------ profiling
def profile_collection(engine: MongoEngine, name: str, info: dict, *, sample_rows: int = 500, collect_values: bool = True, **_kw) -> dict:
    """The relational profile shape per field path, computed from the sampled documents (missing = null for null_fraction)."""
    from core.rag import profiler
    docs = engine.samples.get(name)
    if docs is None:
        docs = _sample(engine, name, max(sample_rows, 1))
        engine.samples[name] = docs
    result = {"sampled_rows": len(docs), "error": None, "sampled_all": False, "columns": {}}
    if not docs:
        return result
    total = info.get("row_count")
    per_doc = [walk(d) for d in docs]
    for col in info["columns"]:
        p = col["name"]
        t = col["type"]
        base = t if t in _SQL_TYPE else (re.sub(r"^mixed\(([a-zA-Z]+).*$", r"\1", t) if t.startswith("mixed(") else "string")
        if ARRAY in p and not p.endswith(ARRAY):
            values = [v for d in per_doc for v in d.get(p, [])]
        elif p.endswith(ARRAY):
            values = [v for d in per_doc for v in d.get(p, [])]
        else:
            values = [(d.get(p) or [None])[0] for d in per_doc]
        flat = [None if isinstance(v, (dict, list)) else scalar(v) for v in values]
        entry = profiler._profile_column(p, _SQL_TYPE.get(base, "TEXT"), name, flat, collect_values, total)
        entry["presence"] = col.get("presence")
        entry["bson_types"] = col.get("bson_types")
        if isinstance(t, str) and t.startswith("mixed("):
            entry["inconsistent_types"] = True
        result["columns"][p] = entry
    return result


# ------------------------------------------------------------------ references between collections
_KEYISH = re.compile(r"(^|[._\[\]])(id|ref|key|code|no|num)$|_id$|Id$|Ref$", re.IGNORECASE)


def _singular(word: str) -> str:
    w = word.lower()
    return w[:-3] + "y" if w.endswith("ies") else w[:-1] if w.endswith("s") and not w.endswith("ss") else w


def _name_affinity(child_path: str, parent: str) -> float:
    tokens = set(re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", child_path).lower())) - {"", "id", "ref", "key"}
    p = _singular(parent)
    return 1.0 if p in tokens or any(t and (t.startswith(p) or p.startswith(t)) and len(t) >= 3 for t in tokens) else 0.0


def infer_references(engine: MongoEngine, schema, profiles: dict, max_probes: int | None = None, **_kw) -> list[dict]:
    """Inferred references child.path -> parent._id (or a unique-indexed parent field), validated with bounded `$in` lookups."""
    from core.rag.relationships import classify_relationship
    cfg = _config()
    budget = int(max_probes or cfg.MONGO_MAX_REFERENCE_PROBES)
    parents = []
    for t, info in schema.tables.items():
        if info.get("kind") != "collection":
            continue
        keys = ["_id"] + [u["columns"][0] for u in info.get("unique_constraints", []) if len(u["columns"]) == 1]
        for k in keys:
            col = next((c for c in info["columns"] if c["name"] == k), None)
            if col:
                parents.append({"table": t, "column": k, "type": col["type"]})
    out = []
    for t, info in schema.tables.items():
        if info.get("kind") != "collection":
            continue
        docs = engine.samples.get(t) or []
        stats = field_stats(docs)
        for col in info["columns"]:
            path = col["name"]
            if path == "_id" or col["type"] in ("object", "array", "null", "bool", "double", "date") or path.endswith(ARRAY) and \
                    all(x in ("object",) for x in (col.get("bson_types") or {})):
                continue
            vals = [scalar(v) for v in stats.get(path, {}).get("values", []) if bson_type(v) in ("objectId", "string", "int", "long")]
            distinct = list(dict.fromkeys(vals))
            if len(distinct) < 3:
                continue
            raw_by_key = {}
            for v in stats[path]["values"]:
                raw_by_key.setdefault(scalar(v), v)
            ctype = col["type"]
            uniq = len(set(vals)) / max(1, len(vals))
            for par in parents:
                if par["table"] == t and par["column"] == "_id":
                    continue
                if not (ctype == par["type"] or (ctype in ("int", "long") and par["type"] in ("int", "long"))):
                    continue
                if budget <= 0:
                    break
                budget -= 1
                probe = [raw_by_key[k] for k in distinct[:200]]
                try:
                    found = engine.db[par["table"]].distinct(par["column"], {par["column"]: {"$in": probe}}, maxTimeMS=5000)
                except Exception as exc:  # noqa: BLE001
                    log.info("reference probe failed %s.%s -> %s: %s", t, path, par["table"], type(exc).__name__)
                    continue
                matched = len({scalar(v) for v in found} & set(distinct[:200]))
                containment = matched / len(distinct[:200])
                if containment < 0.9:
                    continue
                affinity = _name_affinity(path, par["table"])
                typed = ctype == "objectId"
                conf = round(min(0.95 if typed else 0.85, 0.45 + 0.35 * containment + 0.15 * affinity + (0.1 if typed else 0.0)), 2)
                evidence = [f"{round(containment * 100)}% of {len(distinct[:200])} sampled distinct values of {t}.{path} exist in "
                            f"{par['table']}.{par['column']}",
                            ("both are ObjectId values" if typed else f"both are {ctype} values"),
                            (f"name evidence: '{path}' refers to '{par['table']}'" if affinity else "no name similarity; relies on value evidence")]
                if ARRAY in path:
                    evidence.append("the field is an array of references (one document refers to many)")
                rec = {"kind": "inferred", "child_table": t, "child_column": path, "parent_table": par["table"], "parent_column": par["column"],
                       "confidence": conf, "containment": round(containment, 3), "evidence": evidence, "ambiguous": False, "alternatives": [],
                       "strength": "strong" if conf >= 0.8 else "supported" if conf >= 0.6 else "weak",
                       "cardinality": "many-to-many" if ARRAY in path else ("one-to-one" if uniq >= 0.99 else "many-to-one"),
                       "validation": {"method": "mongodb $in lookup", "child_values_checked": len(distinct[:200]), "matched": matched,
                                      "containment": round(containment, 3), "coverage": None, "range_fit": None, "status": "validated against data"},
                       "provenance": {"source": "inferred", "algorithm": "mongodb-reference-v1", "normalized": False,
                                      "mode": "named" if affinity else "evidence-only"}}
                out.append(classify_relationship(rec))
    # several plausible parents for one child path: mark all as ambiguous (never silently pick one)
    by_child: dict = {}
    for r in out:
        by_child.setdefault((r["child_table"], r["child_column"]), []).append(r)
    for group in by_child.values():
        if len(group) > 1:
            for r in group:
                r["ambiguous"] = True
                r["alternatives"] = [f"{g['parent_table']}.{g['parent_column']}" for g in group if g is not r]
                r.setdefault("risks", []).append("more than one plausible parent")
    return out


# ------------------------------------------------------------------ value linking
def link_values(engine: MongoEngine, schema, question: str, budget_s: float = 1.5, max_probes: int = 200,
                visible_columns: set | None = None) -> list[dict]:
    from core.rag.value_linking import candidate_values
    cands = candidate_values(question)
    if not cands:
        return []
    fields = [(t, c["name"]) for t, info in schema.tables.items() if info.get("kind") == "collection"
              for c in info["columns"] if c["type"] == "string" and c["name"] != "_id"
              and (visible_columns is None or f"{t}.{c['name']}".lower() in visible_columns)]
    hits, n, t0 = [], 0, time.time()
    for v in cands:
        for t, path in fields:
            left = budget_s - (time.time() - t0)
            if n >= max_probes or left <= 0:
                return hits
            n += 1
            try:
                doc = engine.db[t].find_one({mongo_path(path): {"$regex": f"^{re.escape(v)}$", "$options": "i"}}, {"_id": 1},
                                            max_time_ms=max(1, int(left * 1000)))
            except Exception:  # noqa: BLE001
                continue
            if doc is not None:
                hits.append({"table": t, "column": path, "value": v})
                break
    return hits
