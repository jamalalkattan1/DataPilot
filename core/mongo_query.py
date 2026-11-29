"""Native MongoDB question answering (Phase 5.7): prompt, validation and read-only execution of aggregation pipelines.
DATAPILOT-own code. MongoDB queries are never translated from SQL; the local model writes a pipeline as JSON:

    {"collection": "<name>", "pipeline": [ {"$match": {...}}, {"$group": {...}}, ... ]}
    or {"clarification": "<one short question>"}

Validation (fail-closed): known collection; at most MAX_STAGES stages; every stage operator in ALLOWED_STAGES; no forbidden
operator anywhere in the tree ($out, $merge, $function, $accumulator, $where, server-introspection stages ...); `$lookup`,
`$graphLookup` and `$unionWith` only to collections of the same database, their sub-pipelines validated recursively; field
references (`$match` keys and "$path" strings) must exist in the discovered field catalog, else a repairable error naming the
known fields; a final `$limit` caps the documents returned. Execution: `aggregate(maxTimeMS, allowDiskUse=False)`; values are
converted to JSON-friendly scalars; nested sub-documents are flattened one level for the result table.
"""
from __future__ import annotations

import json
import re
import time

from core.engines import mongodb

MAX_STAGES = 20
ALLOWED_STAGES = {"$match", "$project", "$addFields", "$set", "$unset", "$group", "$sort", "$limit", "$skip", "$unwind",
                  "$count", "$lookup", "$graphLookup", "$unionWith", "$replaceRoot", "$replaceWith", "$bucket", "$bucketAuto",
                  "$sortByCount", "$facet", "$sample", "$densify", "$fill", "$setWindowFields", "$redact"}
FORBIDDEN = {"$out", "$merge", "$function", "$accumulator", "$where", "$currentOp", "$listSessions", "$listLocalSessions",
             "$planCacheStats", "$collStats", "$indexStats", "$documents", "$changeStream", "$listSearchIndexes",
             "$querySettings", "$listSampledQueries", "$shardedDataDistribution", "$search", "$vectorSearch", "$jsonSchema",
             "$eval", "$queryStats"}
_PATH_RE = re.compile(r"^\$(?!\$)([A-Za-z_][\w]*(?:\.[\w]+)*)$")


class MongoQueryError(Exception):
    """Not a safe read-only pipeline (not repairable)."""


class FixableMongoError(MongoQueryError):
    """A pipeline the model can repair (unknown collection or field, malformed JSON)."""


PROMPT = """You answer questions about a MongoDB database by writing ONE MongoDB aggregation pipeline (native MongoDB, not SQL).

Database: {database}
Today's date: {today}

Collections and fields (the ONLY collections and field paths you may use; "a.b" is a nested field, "items[]" is an array and
"items[].sku" a field of the array's elements - in the pipeline write it as "items.sku" and use $unwind: "$items" when you need
one row per element):
{context}

Rules:
- Reply with JSON only: {{"collection": "<collection>", "pipeline": [ ... ]}}. No markdown, no explanation.
- Allowed stages: $match, $project, $addFields/$set, $unset, $group, $sort, $limit, $skip, $unwind, $count, $lookup (same database),
  $replaceRoot, $bucket, $sortByCount, $facet, $setWindowFields. Never use $out, $merge, $function, $where or $accumulator.
- Dates: compare with {{"$date": "YYYY-MM-DDTHH:MM:SSZ"}}. ObjectIds: {{"$oid": "<24 hex>"}}.
- Use $lookup with localField/foreignField to combine collections; use the references listed above.
- If a field is missing in some documents, remember that $match on it excludes those documents.
- If the question cannot be answered from these collections or is ambiguous in a way that changes the answer, reply
  {{"clarification": "<one short question>"}} instead.

Previous pipeline (empty if this is the first question):
{previous}

Question: {question}
"""

REPAIR = """The MongoDB pipeline below was rejected or failed: {error}
Rewrite it so that it answers the question. Same rules and JSON format as before.

Collections and fields:
{context}

Failed pipeline:
{failed}

Question: {question}
"""


def parse_reply(raw) -> dict:
    """The model's reply -> {"collection", "pipeline"} or {"clarification"}; extended JSON ($date, $oid) is decoded."""
    if isinstance(raw, dict):
        obj = raw
    else:
        text = re.sub(r"^```(?:json)?|```$", "", str(raw or "").strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise FixableMongoError("The reply is not a JSON object with a collection and a pipeline.")
        try:
            obj = json.loads(text[start:end + 1])
        except json.JSONDecodeError as exc:
            raise FixableMongoError(f"The reply is not valid JSON: {exc.msg}") from exc
    if isinstance(obj.get("clarification"), str) and obj["clarification"].strip():
        return {"clarification": obj["clarification"].strip()}
    try:
        from bson import json_util
        obj = json_util.loads(json.dumps(obj))
    except ImportError:
        pass
    if not isinstance(obj.get("collection"), str) or not isinstance(obj.get("pipeline"), list):
        raise FixableMongoError('The JSON must have "collection" (a string) and "pipeline" (a list of stages).')
    return {"collection": obj["collection"], "pipeline": obj["pipeline"]}


def _known_paths(schema, collection: str) -> set:
    info = schema.tables.get(collection) or {}
    paths = set()
    for c in info.get("columns", []):
        p = mongodb.mongo_path(c["name"])
        parts = p.split(".")
        for i in range(1, len(parts) + 1):
            paths.add(".".join(parts[:i]))
    return paths


def _walk_operators(node, found: list, depth: int = 0) -> None:
    if depth > 40:
        raise MongoQueryError("The pipeline is nested too deeply.")
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and k.startswith("$"):
                found.append(k)
            _walk_operators(v, found, depth + 1)
    elif isinstance(node, list):
        for v in node:
            _walk_operators(v, found, depth + 1)


def _field_refs(node, out: set, defined: set) -> None:
    """'$path' string references (excluding $$variables and paths created earlier in the pipeline)."""
    if isinstance(node, str):
        m = _PATH_RE.match(node)
        if m:
            out.add(m.group(1))
    elif isinstance(node, dict):
        for v in node.values():
            _field_refs(v, out, defined)
    elif isinstance(node, list):
        for v in node:
            _field_refs(v, out, defined)


def validate(spec: dict, schema, max_docs: int) -> tuple[str, list, list]:
    """Returns (collection, pipeline with the document cap, warnings) or raises MongoQueryError / FixableMongoError."""
    coll, pipeline = spec["collection"], spec["pipeline"]
    if coll not in schema.tables or schema.tables[coll].get("kind") not in ("collection", "view"):
        raise FixableMongoError(f"Unknown collection '{coll}'. Known collections: " + ", ".join(sorted(schema.tables)[:40]))
    if len(pipeline) > MAX_STAGES:
        raise MongoQueryError(f"The pipeline has more than {MAX_STAGES} stages.")
    ops: list = []
    _walk_operators(pipeline, ops)
    bad = sorted({o for o in ops if o in FORBIDDEN})
    if bad:
        raise MongoQueryError("Pipeline blocked: operator(s) " + ", ".join(bad) + " are not allowed (read-only queries only).")
    warnings: list = []
    known = _known_paths(schema, coll)
    defined: set = set()   # fields created by earlier stages ($group, $project, $addFields, $lookup as, $count ...)
    unknown: set = set()
    for i, stage in enumerate(pipeline):
        if not isinstance(stage, dict) or len(stage) != 1:
            raise FixableMongoError(f"Stage {i + 1} must be an object with exactly one stage operator.")
        (op, arg), = stage.items()
        if op not in ALLOWED_STAGES:
            raise MongoQueryError(f"Pipeline blocked: stage '{op}' is not allowed.")
        if op in ("$lookup", "$graphLookup", "$unionWith"):
            target = arg if isinstance(arg, str) else (arg or {}).get("from") if op != "$unionWith" else (arg or {}).get("coll")
            if op == "$unionWith" and isinstance(arg, dict):
                target = arg.get("coll")
            if not isinstance(target, str) or target not in schema.tables:
                raise FixableMongoError(f"{op} refers to an unknown collection '{target}'.")
            sub = arg.get("pipeline") if isinstance(arg, dict) else None
            if sub:
                validate({"collection": target, "pipeline": sub}, schema, max_docs)
            if op != "$unionWith" and isinstance(arg, dict) and arg.get("as"):
                defined.add(str(arg["as"]).split(".")[0])
        if op == "$match" and isinstance(arg, dict):
            for k in arg:
                if not k.startswith("$") and k.split(".")[0] not in defined and k not in known:
                    unknown.add(k)
        if op not in ("$lookup", "$graphLookup", "$unionWith", "$facet"):
            refs: set = set()
            _field_refs(arg, refs, defined)
            for r in refs:
                if r.split(".")[0] not in defined and r not in known:
                    unknown.add(r)
        if op in ("$group",) and isinstance(arg, dict):
            defined |= {k for k in arg}
            known = set()          # after $group only the group's output fields exist
        elif op in ("$project", "$addFields", "$set") and isinstance(arg, dict):
            defined |= {k.split(".")[0] for k in arg}
        elif op == "$count" and isinstance(arg, str):
            defined.add(arg)
            known = set()
        elif op in ("$bucket", "$bucketAuto", "$sortByCount", "$facet", "$replaceRoot", "$replaceWith", "$setWindowFields"):
            defined |= {"_id", "count"} | ({k for k in (arg.get("output") or {})} if isinstance(arg, dict) else set())
            if op in ("$facet",) and isinstance(arg, dict):
                defined |= set(arg)
            if op in ("$replaceRoot", "$replaceWith", "$facet"):
                known = set()
                defined.add("*")
    if unknown and "*" not in defined:
        sample = ", ".join(sorted(_known_paths(schema, coll))[:60])
        raise FixableMongoError("Unknown field(s) " + ", ".join(sorted(unknown)[:8]) + f" in collection '{coll}'. Known fields: {sample}")
    capped = list(pipeline)
    last = capped[-1] if capped else {}
    if not (isinstance(last, dict) and "$limit" in last and isinstance(last["$limit"], int) and last["$limit"] <= max_docs):
        capped.append({"$limit": int(max_docs) + 1})
    return coll, capped, warnings


def _flatten(doc: dict) -> dict:
    row = {}
    for k, v in doc.items():
        if isinstance(v, dict) and len(v) <= 12:
            for k2, v2 in v.items():
                row[f"{k}.{k2}"] = mongodb.scalar(v2) if not isinstance(v2, (dict, list)) else json.dumps(v2, default=str)
        elif isinstance(v, list):
            row[k] = json.dumps([mongodb.scalar(x) if not isinstance(x, (dict, list)) else x for x in v][:50], default=str)
        else:
            row[k] = mongodb.scalar(v)
    return row


def execute(engine, collection: str, pipeline: list, max_docs: int, max_time_ms: int | None = None) -> dict:
    from config import Config
    from core.query_executor import ExecutionError
    started = time.time()
    try:
        cursor = engine.db[collection].aggregate(pipeline, maxTimeMS=int(max_time_ms or Config.MONGO_MAX_TIME_MS), allowDiskUse=False,
                                                 batchSize=min(1000, max_docs + 1))
        docs = []
        for d in cursor:
            docs.append(d)
            if len(docs) > max_docs:
                break
        cursor.close()
    except Exception as exc:  # noqa: BLE001 - pymongo OperationFailure / ExecutionTimeout / network errors
        from core.safety import redact_secrets
        raise ExecutionError(redact_secrets(str(exc))[:500]) from exc
    truncated = len(docs) > max_docs
    rows = [_flatten(d) for d in docs[:max_docs]]
    columns: list = []
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    rows = [{c: r.get(c) for c in columns} for r in rows]
    return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": truncated,
            "execution_time_ms": round((time.time() - started) * 1000, 1)}


def drop_hidden(result: dict, hidden: set) -> None:
    """Removes result columns that are (or lie inside) a protected field path. Result columns are flattened one level ("a.b")."""
    def is_hidden(col: str) -> bool:
        return any(col == h or col.startswith(h + ".") or h.startswith(col + ".") for h in hidden)
    keep = [c for c in result["columns"] if not is_hidden(c)]
    if len(keep) != len(result["columns"]):
        result["columns"] = keep
        result["rows"] = [{c: r.get(c) for c in keep} for r in result["rows"]]
        result["protected_fields_removed"] = True


def render(collection: str, pipeline: list) -> str:
    """The query shown to the user and kept as conversation context."""
    try:
        from bson import json_util
        body = json_util.dumps(pipeline, indent=None)
    except ImportError:
        body = json.dumps(pipeline, default=str)
    return f"db.{collection}.aggregate({body})"
