"""Phase 5.7 native MongoDB engine: UNIT and MOCK-based tests (an in-memory stand-in for pymongo's Database / Collection; no
MongoDB server). Real read-only checks against the dedicated test instance are recorded separately
(internal research notes (not published)). These tests do not show that MongoDB works against a real server."""
import re

import pytest

from config import Config
from core import db_connector, mongo_query, text_to_sql
from core.engines import mongodb
from core.rag import profiler, relationships, value_linking


# ------------------------------------------------------------------ in-memory stand-in
def _get(doc, path):
    cur = [doc]
    for part in path.split("."):
        nxt = []
        for c in cur:
            v = c.get(part) if isinstance(c, dict) else None
            if isinstance(v, list):
                nxt.extend(v)
            elif v is not None:
                nxt.append(v)
        cur = nxt
    return cur


class FakeCursor(list):
    def close(self):
        pass


class FakeCollection:
    def __init__(self, docs, indexes=None):
        self.docs, self.indexes, self.pipelines = docs, indexes or {}, []

    def aggregate(self, pipeline, maxTimeMS=None, **kw):
        assert maxTimeMS, "every read must carry maxTimeMS"
        self.pipelines.append(pipeline)
        if pipeline and "$sample" in pipeline[0]:
            return FakeCursor(self.docs[: pipeline[0]["$sample"]["size"]])
        out = list(self.docs)
        for st in pipeline:
            (op, arg), = st.items()
            if op == "$match":
                out = [d for d in out if all(any(x == v for x in _get(d, k)) for k, v in arg.items() if not isinstance(v, dict))]
            elif op == "$group" and arg.get("_id") is None:
                out = [{"_id": None, **{k: len(out) for k in arg if k != "_id"}}]
            elif op == "$limit":
                out = out[:arg]
            elif op == "$project":
                out = [{k: d.get(k) for k in arg if arg[k]} for d in out]
        return FakeCursor(out)

    def find(self, flt, limit=0, max_time_ms=None):
        return self.docs[:limit] if limit else list(self.docs)

    def find_one(self, flt, projection=None, max_time_ms=None):
        assert max_time_ms
        (path, cond), = flt.items()
        rx = re.compile(cond["$regex"], re.IGNORECASE)
        return next(({"_id": d["_id"]} for d in self.docs if any(isinstance(v, str) and rx.match(v) for v in _get(d, path))), None)

    def distinct(self, field, flt, maxTimeMS=None):
        assert maxTimeMS
        wanted = flt[field]["$in"]
        return sorted({v for d in self.docs for v in _get(d, field) if v in wanted}, key=str)

    def index_information(self):
        return {"_id_": {"key": [("_id", 1)]}, **self.indexes}

    def estimated_document_count(self, maxTimeMS=None):
        return len(self.docs)


class FakeDB:
    def __init__(self, colls):
        self.colls = colls

    def __getitem__(self, name):
        return self.colls[name]

    def list_collections(self, filter=None):
        return [{"name": n, "type": "collection", "options": {}} for n in self.colls]


class FakeClient:
    def __init__(self, db):
        self._db = db

    def __getitem__(self, name):
        return self._db

    def close(self):
        pass


def shop():
    customers = [{"_id": i, "name": f"Cust {i}", "tier": ["gold", "silver"][i % 2],
                  "address": {"city": ["Amman", "Cairo", "Doha"][i % 3], "zip": f"1{i:03d}"}} for i in range(1, 41)]
    products = [{"_id": f"P{i:02d}", "title": f"Product {i}", "price": 10.0 + i} for i in range(1, 21)]
    orders = []
    for i in range(1, 121):
        doc = {"_id": 1000 + i, "cust": (i % 40) + 1, "status": ["NEW", "PAID", "SHIPPED"][i % 3],
               "lines": [{"sku": f"P{(i + k) % 20 + 1:02d}", "qty": k + 1} for k in range(2)]}
        if i % 10 == 0:
            doc["coupon"] = "SPRING"           # optional field (10 % of documents)
        if i % 25 == 0:
            doc["status"] = 3                  # inconsistent type
        orders.append(doc)
    db = FakeDB({"customers": FakeCollection(customers), "products": FakeCollection(products),
                 "orders": FakeCollection(orders, {"status_1": {"key": [("status", 1)]}})})
    return mongodb.MongoEngine(FakeClient(db), "SHOP")


@pytest.fixture
def eng(monkeypatch):
    monkeypatch.setattr(Config, "MONGO_SAMPLE_DOCS", 500)
    return shop()


# ------------------------------------------------------------------ discovery
def test_field_paths_include_nested_objects_arrays_and_array_elements():
    paths = mongodb.walk({"a": 1, "b": {"c": "x"}, "items": [{"sku": "S1", "qty": 2}, {"sku": "S2"}], "tags": ["t1", "t2"]})
    assert {"a", "b", "b.c", "items", "items[]", "items[].sku", "items[].qty", "tags", "tags[]"} <= set(paths)
    assert paths["items[].sku"] == ["S1", "S2"] and paths["tags[]"] == ["t1", "t2"]
    assert mongodb.mongo_path("items[].sku") == "items.sku"


def test_introspection_builds_a_document_catalog(eng):
    schema = db_connector.introspect_schema(eng)
    assert schema.dialect == "mongodb" and set(schema.tables) == {"customers", "orders", "products"}
    orders = {c["name"]: c for c in schema.tables["orders"]["columns"]}
    assert orders["_id"]["primary_key"] and schema.tables["orders"]["kind"] == "collection"
    assert orders["coupon"]["presence"] == 0.1 and orders["coupon"]["nullable"]          # optional field kept with its frequency
    assert orders["status"]["type"].startswith("mixed(") and "int" in orders["status"]["bson_types"]   # inconsistent types visible
    assert orders["lines[]"]["array"] and orders["lines[].sku"]["type"] == "string"
    assert {"name": "status_1", "columns": ["status"], "unique": False} in schema.tables["orders"]["indexes"]
    assert "customers" in schema.schema_text and "lines[].sku" in schema.schema_text


def test_fingerprint_ignores_rare_fields_and_sampling_noise(eng):
    a = db_connector.introspect_schema(eng)
    eng.db["orders"].docs[0]["rare"] = 1          # appears in 1 of 120 sampled documents
    b = db_connector.introspect_schema(eng)
    assert a.table_fingerprints["orders"] == b.table_fingerprints["orders"]


def test_profiling_reuses_the_sample_and_reports_presence(eng):
    schema = db_connector.introspect_schema(eng)
    prof = profiler.profile_table(eng, "orders", schema.tables["orders"])
    st = prof["columns"]["status"]
    assert prof["sampled_rows"] == 120 and st["inconsistent_types"] and st["presence"] == 1.0
    assert prof["columns"]["coupon"]["null_fraction"] == 0.9
    assert prof["columns"]["lines[].qty"]["family"] == "int"


def test_reference_inference_uses_data_evidence_not_names(eng):
    schema = db_connector.introspect_schema(eng)
    profiles = {t: profiler.profile_table(eng, t, schema.tables[t])["columns"] for t in schema.tables}
    rels = relationships.infer_relationships(eng, schema, profiles)
    pairs = {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]): r for r in rels}
    cust = pairs[("orders", "cust", "customers", "_id")]          # 'cust' is not 'customer_id': found by containment
    assert cust["containment"] == 1.0 and cust["cardinality"] == "many-to-one"
    sku = pairs[("orders", "lines[].sku", "products", "_id")]     # array of references
    assert sku["cardinality"] == "many-to-many" and any("array of references" in e for e in sku["evidence"])
    assert all(r["tier"] in ("strong", "weak", "candidate") for r in rels)
    assert not any(r["child_column"] == "status" for r in rels)


def test_value_linking_finds_question_values_in_string_fields(eng):
    schema = db_connector.introspect_schema(eng)
    hits = value_linking.link_values(eng, schema, "How many orders came from customers in 'Cairo'?", budget_s=5)
    assert {"table": "customers", "column": "address.city", "value": "Cairo"} in hits


# ------------------------------------------------------------------ pipeline validation
@pytest.fixture
def schema(eng):
    return db_connector.introspect_schema(eng)


def test_valid_pipeline_gets_a_document_cap(schema):
    coll, pipe, _ = mongo_query.validate({"collection": "orders", "pipeline": [{"$match": {"status": "PAID"}},
                                                                               {"$group": {"_id": "$cust", "n": {"$sum": 1}}}]}, schema, 500)
    assert coll == "orders" and pipe[-1] == {"$limit": 501}


@pytest.mark.parametrize("stage", [{"$out": "x"}, {"$merge": {"into": "x"}}, {"$match": {"$where": "this.a == 1"}},
                                   {"$addFields": {"x": {"$function": {"body": "f", "args": [], "lang": "js"}}}},
                                   {"$group": {"_id": None, "x": {"$accumulator": {}}}}, {"$collStats": {}}, {"$currentOp": {}}])
def test_writes_and_server_side_javascript_are_refused(schema, stage):
    with pytest.raises(mongo_query.MongoQueryError):
        mongo_query.validate({"collection": "orders", "pipeline": [stage]}, schema, 500)


def test_unknown_collection_and_fields_are_repairable(schema):
    with pytest.raises(mongo_query.FixableMongoError, match="Unknown collection"):
        mongo_query.validate({"collection": "invoices", "pipeline": []}, schema, 500)
    with pytest.raises(mongo_query.FixableMongoError, match="Unknown field"):
        mongo_query.validate({"collection": "orders", "pipeline": [{"$match": {"customer_id": 3}}]}, schema, 500)
    with pytest.raises(mongo_query.FixableMongoError, match="unknown collection"):
        mongo_query.validate({"collection": "orders", "pipeline": [{"$lookup": {"from": "users", "localField": "cust",
                                                                                "foreignField": "_id", "as": "c"}}]}, schema, 500)


def test_fields_created_by_earlier_stages_and_lookup_are_accepted(schema):
    mongo_query.validate({"collection": "orders", "pipeline": [
        {"$lookup": {"from": "customers", "localField": "cust", "foreignField": "_id", "as": "c"}}, {"$unwind": "$c"},
        {"$match": {"c.address.city": "Amman"}}, {"$unwind": "$lines"},
        {"$group": {"_id": "$lines.sku", "units": {"$sum": "$lines.qty"}}}, {"$sort": {"units": -1}}, {"$limit": 5}]}, schema, 500)


def test_parse_reply_accepts_json_and_clarifications():
    assert mongo_query.parse_reply('```json\n{"collection": "orders", "pipeline": []}\n```') == {"collection": "orders", "pipeline": []}
    assert mongo_query.parse_reply('{"clarification": "Which status?"}') == {"clarification": "Which status?"}
    with pytest.raises(mongo_query.FixableMongoError):
        mongo_query.parse_reply("SELECT * FROM orders")


def test_execute_is_read_only_capped_and_time_limited(eng):
    res = mongo_query.execute(eng, "orders", [{"$match": {"status": "PAID"}}, {"$limit": 6}], max_docs=5)
    assert res["row_count"] == 5 and res["truncated"] and "status" in res["columns"]
    assert eng.db["orders"].pipelines[-1] == [{"$match": {"status": "PAID"}}, {"$limit": 6}]


# ------------------------------------------------------------------ question pipeline (mocked local model)
class FakeMongoLLM:
    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def generate_json(self, prompt):
        self.prompts.append(prompt)
        return self.replies.pop(0)

    def reference_date(self):
        return "2026-11-12"


def test_question_is_answered_with_a_native_pipeline_and_repaired_once(eng, schema):
    llm = FakeMongoLLM([{"collection": "orders", "pipeline": [{"$match": {"state": "PAID"}}]},          # unknown field -> repair
                        {"collection": "orders", "pipeline": [{"$match": {"status": "PAID"}}, {"$group": {"_id": None, "n": {"$sum": 1}}}]}])
    out = text_to_sql.PipelineResult()
    state = type("S", (), {"last_sql": ""})()
    text_to_sql._answer_mongo(out, llm, eng, schema, "How many paid orders?", schema.schema_text, state, __import__("time").time())
    assert out.status == "ok" and out.attempts == 2 and out.sql.startswith("db.orders.aggregate(")
    assert out.result["rows"] == [{"_id": None, "n": 38}]   # 40 PAID by construction, 2 of them overwritten by the int status
    assert "Unknown field(s) state" in llm.prompts[1] and "native MongoDB, not SQL" in llm.prompts[0]


def test_unsafe_pipeline_is_blocked_not_repaired(eng, schema):
    llm = FakeMongoLLM([{"collection": "orders", "pipeline": [{"$out": "copy"}]}])
    out = text_to_sql.PipelineResult()
    text_to_sql._answer_mongo(out, llm, eng, schema, "copy orders", schema.schema_text, type("S", (), {"last_sql": ""})(), 0)
    assert out.status == "blocked" and "$out" in out.error and len(llm.prompts) == 1


def test_mongodb_type_is_enabled_and_not_relational():
    assert "mongodb" in db_connector.enabled_db_types() and "mongodb" not in db_connector.RELATIONAL_DB_TYPES
    assert db_connector.is_document_engine(shop()) and not db_connector.is_document_engine(object())


# ------------------------------------------------------------------ whole pipeline: index -> retrieval -> native pipeline (mocks)
def test_index_retrieval_and_question_end_to_end_on_the_document_catalog(eng, manager):
    from tests.conftest import FakeLLM, SessionStub
    schema = db_connector.introspect_schema(eng)
    manager.ensure(1, "mongo-k", eng, schema, label="mongodb:test", db_type="mongodb", force=True, wait=True)
    status = manager.status(1, "mongo-k", schema.fingerprint)
    assert status["state"] == "ready", status
    docs = manager.store.get_docs(1, manager.store.get_index(1, "mongo-k")["id"], doc_type="relationship")
    assert any(d["payload"]["child_column"] == "cust" and d["payload"]["parent_table"] == "customers" for d in docs)

    class LLM(FakeLLM):
        def generate_json(self, prompt):
            self.calls.append("mongo_pipeline")
            self.contexts.append(prompt)
            return {"collection": "orders", "pipeline": [{"$match": {"status": "SHIPPED"}}, {"$group": {"_id": None, "n": {"$sum": 1}}}]}

        def reference_date(self):
            return "2026-11-12"
    llm = LLM()
    state = SessionStub(eng, schema, key="mongo-k", label="mongodb:test")
    state.db_type = "mongodb"
    out = text_to_sql.run_question(user_id=1, state=state, question="How many orders were shipped?", history=[], manager=manager,
                                   llm=llm, narrate=False)
    assert out.status == "ok", (out.status, out.error, out.clarification)
    assert out.sql.startswith("db.orders.aggregate(") and out.rag.get("used") and "mongo_pipeline" in llm.calls
    assert "orders" in llm.contexts[-1] and "native MongoDB" in llm.contexts[-1]
    assert out.result["rows"][0]["n"] == 39 and out.summary   # 40 SHIPPED by construction, 1 overwritten by the int status


def test_protected_fields_are_removed_from_results_even_for_whole_documents():
    res = {"columns": ["_id", "name", "address.city", "address.zip"], "rows": [{"_id": 1, "name": "A", "address.city": "X", "address.zip": "9"}]}
    mongo_query.drop_hidden(res, {"address.zip", "name"})
    assert res["columns"] == ["_id", "address.city"] and res["rows"] == [{"_id": 1, "address.city": "X"}]
    res2 = {"columns": ["_id", "address"], "rows": [{"_id": 1, "address": "{...}"}]}
    mongo_query.drop_hidden(res2, {"address.zip"})        # a whole sub-document that contains a protected field is removed
    assert res2["columns"] == ["_id"]
