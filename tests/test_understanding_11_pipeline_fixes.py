"""Fixes found by the live evaluation of the ten-stage understanding (2026-11-14):
1. Financial-use approval of a data-inferred reference came from NAME evidence (core/rag/relationships.classify_relationship
   grants tier "strong" only with name evidence). With names hidden (stage 5) every true reference became "weak" and money
   questions over a correct join were refused. The index tier now follows the data tier (exact check, coverage, sample size);
   coincidence-prone, ambiguous and merely supported references stay unapproved.
2. Several records for one join pair: the strongest decides (it used to be whichever came last).
3. Data-first retrieval (Config.DATA_FIRST_RETRIEVAL): when names carry no evidence, a missing name match is not a reason to
   refuse; a small schema is shown whole with its data descriptions."""
import pytest

from config import Config
from core import db_connector, text_to_sql
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore
from core.understanding import knowledge
from tests.test_understanding_9_10_integration import OPAQUE, _db

PLAIN = ({"cust": "customer", "ord": "sales_order", "line": "order_line", "ret": "order_return"},
         {"ck": "customer_id", "ce": "email", "cn": "full_name", "ok": "order_id", "oc": "customer_id", "od": "order_date",
          "os": "status", "lo": "order_id", "ln": "line_no", "lq": "quantity", "lu": "unit_price", "rk": "return_id",
          "ro": "order_id", "rl": "line_no", "ra": "refund_amount"})


def _rel(**kw):
    base = {"child_table": "a", "child_column": "x", "parent_table": "b", "parent_column": "y", "kind": "inferred",
            "tier": "weak", "financial_use_allowed": False, "risks": ["value overlap only; coincidental overlap cannot be excluded"]}
    base.update(kw)
    return base


@pytest.mark.parametrize("data_tier,extra,allowed", [
    ("strong", {}, True), ("observed", {}, True), ("supported", {}, False), ("weak", {}, False),
    ("strong", {"coincidence_prone": True}, False), ("strong", {"ambiguous": True}, False)])
def test_financial_approval_follows_the_data_tier(data_tier, extra, allowed):
    out = knowledge._as_index_rel(_rel(data_tier=data_tier, data_confidence=0.9, **extra))
    assert out["financial_use_allowed"] is allowed
    assert (out["tier"] == "strong") is allowed
    if allowed:
        assert not any(str(x).startswith("value overlap only") for x in out["risks"])


def test_declared_reference_is_not_reclassified():
    out = knowledge._as_index_rel(_rel(kind="verified", tier="declared", financial_use_allowed=True, data_tier="weak"))
    assert out["tier"] == "declared" and out["financial_use_allowed"] is True


def test_strongest_record_decides_a_join_pair():
    class S:
        tables = {"a": {"columns": [{"name": "x"}], "foreign_keys": []}, "b": {"columns": [{"name": "y"}], "foreign_keys": []}}
    join = [{"left_table": "a", "left_column": "x", "right_table": "b", "right_column": "y"}]
    good = _rel(tier="strong", financial_use_allowed=True, confidence=0.9)
    weak = _rel(confidence=0.4)
    for order in ([good, weak], [weak, good]):
        assert text_to_sql._check_joins(None, S(), join, order, []) == []
    assert text_to_sql._check_joins(None, S(), join, [weak], []) == ["a.x = b.y"]


def _schema(names):
    class S:
        tables = {t: {"columns": [{"name": c} for c in cols]} for t, cols in names.items()}
    return S()


def test_names_uninformative_gate():
    assert retriever.names_uninformative(_schema({"zqx": ["kd82k", "hm95f", "wr26f"], "pl7": ["gq48d", "vm49p"]}))
    assert not retriever.names_uninformative(_schema({"sales_order": ["order_id", "order_date", "amt"], "cust": ["cust_id", "email"]}))


@pytest.fixture(scope="module")
def indexed(tmp_path_factory):
    out = {}
    old = Config.DATA_UNDERSTANDING
    Config.DATA_UNDERSTANDING = True
    try:
        for label, names in (("opaque", OPAQUE), ("plain", PLAIN)):
            d = tmp_path_factory.mktemp(label)
            _db(d / "k.db", names)
            store = VectorStore(str(d / "vec.db"))
            mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
            eng = db_connector.connect("sqlite", sqlite_path=str(d / "k.db"))
            schema = db_connector.introspect_schema(eng)
            mgr.ensure(1, "k", eng, schema, label="sqlite:k", db_type="sqlite", force=True, wait=True)
            row = store.get_index(1, "k")
            rels = [x["payload"] for x in store.get_docs(1, row["id"], doc_type="relationship")]
            out[label] = (store, schema, rels)
            db_connector.dispose_engine(eng)
    finally:
        Config.DATA_UNDERSTANDING = old
    return out


@pytest.mark.parametrize("label,child,col,parent", [("opaque", "t_b", "f4", "t_a"), ("plain", "sales_order", "customer_id", "customer")])
def test_true_reference_is_approved_for_money_with_or_without_names(indexed, label, child, col, parent):
    _store, _schema_, rels = indexed[label]
    r = [x for x in rels if x["child_table"] == child and x["child_column"] == col and x["parent_table"] == parent]
    assert r and any(x.get("financial_use_allowed") for x in r), r


def test_data_first_retrieval_does_not_refuse_on_opaque_names(indexed):
    store, schema, _r = indexed["opaque"]
    # words that match neither an (opaque) name nor a data description: the live failure (h4_library L3, "loans per genre")
    q = "How many genres were borrowed most?"
    old = Config.DATA_FIRST_RETRIEVAL
    try:
        Config.DATA_FIRST_RETRIEVAL = False
        off = retriever.build_context(store, 1, "k", schema, q)
        Config.DATA_FIRST_RETRIEVAL = True
        on = retriever.build_context(store, 1, "k", schema, q)
    finally:
        Config.DATA_FIRST_RETRIEVAL = old
    assert off.insufficient          # reproduces the refusal
    assert not on.insufficient
    assert set(on.tables) >= set(schema.tables)   # small schema, names carry nothing: every table shown with its data card


def test_data_first_leaves_named_schemas_alone(indexed):
    store, schema, _r = indexed["plain"]
    q = "What is the total refund amount per customer?"
    old = Config.DATA_FIRST_RETRIEVAL
    try:
        Config.DATA_FIRST_RETRIEVAL = False
        off = retriever.build_context(store, 1, "k", schema, q)
        Config.DATA_FIRST_RETRIEVAL = True
        on = retriever.build_context(store, 1, "k", schema, q)
    finally:
        Config.DATA_FIRST_RETRIEVAL = old
    assert on.tables == off.tables and on.insufficient == off.insufficient
