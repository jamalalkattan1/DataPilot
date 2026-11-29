import os
import tempfile

import pytest

from core import db_connector, packs
from core.rag import financial_columns, lexicon, open_semantics, relationships
from evaluation.universal import build_sets, run_set, specgen  # noqa: F401
from evaluation.holdout import run_holdout as rh


def test_pack_registry_and_industry_detection():
    reg = packs.packs()
    assert {"universal", "banking", "healthcare", "telecom", "logistics", "retail", "manufacturing", "insurance", "government"} <= set(reg)
    assert reg["healthcare"].status == "vocabulary-only" and reg["banking"].status == "evaluated"
    assert packs.detect_industry({"nostro", "loan", "settlement", "posting", "covenant", "ledger"})["industry"] == "banking"
    assert packs.detect_industry({"patient", "encounter", "diagnosis", "ward", "provider"})["industry"] == "healthcare"
    assert packs.detect_industry({"order", "customer", "product"})["industry"] == "unknown"


def test_glossary_rejects_bad_lines():
    with pytest.raises(ValueError):
        packs.parse_glossary("word|notakind|gloss")


def _schema(path):
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return engine, db_connector.introspect_schema(engine)


@pytest.fixture(scope="module")
def sets(tmp_path_factory):
    out = {}
    for name in ("dev", "validation"):
        d = str(tmp_path_factory.mktemp(name))
        mod, seed = build_sets.SETS[name]
        import importlib
        specs = importlib.import_module(f"evaluation.universal.{mod}").SPECS
        specgen.build_set(specs, d, seed)
        out[name] = d
    return out


def test_ambiguous_abbreviation_is_resolved_only_from_sibling_columns(sets):
    engine, schema = _schema(os.path.join(sets["dev"], "dev_manufacturing.db"))
    d = open_semantics.describe("mat_master", schema.tables["mat_master"], None, {}, 0, None)
    assert d and "material" in d["phrase"] and any("sibling columns" in e for e in d["evidence"])
    bare = {"columns": [{"name": "k"}, {"name": "x"}], "foreign_keys": []}
    assert open_semantics.describe("mat_master", bare, None, {}, 0, None) is None


def test_unknown_abbreviation_is_not_guessed():
    info = {"columns": [{"name": "a"}, {"name": "b"}], "foreign_keys": []}
    assert open_semantics.describe("zqx_kk", info, None, {}, 0, None) is None


def test_no_banking_assumptions_in_other_industries(sets):
    for db in ("dev_logistics", "dev_retail", "dev_manufacturing"):
        res = rh.score_db(db, tempfile.mkdtemp(), sets["dev"])
        for t in res["table_meaning"]["detail"]:
            low = (t["meaning"] or "").lower()
            assert not any(w in low for w in ("bank", "loan", "ledger", "nostro")), (db, t["table"], low)


def test_dev_and_validation_regression_guard(sets):
    for name, floor in (("dev", 90.0), ("validation", 90.0)):
        d = sets[name]
        import json
        manifest = json.load(open(os.path.join(d, "MANIFEST.json")))
        results = {n: rh.score_db(n, tempfile.mkdtemp(), d) for n in manifest}
        agg = run_set.aggregate(results)
        assert agg["table_accuracy_pct"] >= floor, (name, agg)
        assert agg["table_wrong_in_confident_state"] == 0
        assert agg["column_confidently_wrong"] == 0
        assert agg["relationship_precision_pct"] >= 95 and agg["relationship_recall_pct"] >= 95
        assert agg["retrieval_all_required_pct"] >= 95


def test_relationship_name_affinity_rules():
    aff, why = relationships.name_affinity("consignments", "origin_depot", "depots", "depot_id")
    assert aff >= 0.5 and "role-qualified" in why
    assert relationships.name_affinity("trip_legs", "leg_seq", "trip_legs", "leg_id")[0] == 0.0
    assert relationships.name_affinity("a", "customer_id", "customers", "customer_id")[0] >= 0.5


def test_financial_column_typing_is_conservative():
    assert financial_columns.infer("freight_charge", {"value_kind": "numeric"})["fin_type"] == "monetary_amount"
    assert financial_columns.infer("freight_charge", {"value_kind": "text"}) is None
    assert financial_columns.infer("bal", {"value_kind": "numeric"})["fin_state"] == "low"
    assert financial_columns.infer("dc_flag", {"top_values": [("D", 5), ("C", 5)]})["fin_type"] == "debit_credit_indicator"


def test_holdout2_is_frozen_and_not_evaluated_here():
    d = os.path.join(os.path.dirname(build_sets.__file__), "data", "holdout2")
    if not os.path.exists(os.path.join(d, "MANIFEST.json")):
        pytest.skip("evaluation datasets are not shipped in a release package")
    import json
    manifest = json.load(open(os.path.join(d, "MANIFEST.json")))
    for n, m in manifest.items():
        assert rh.sha(os.path.join(d, f"{n}.db")) == m["db_sha256"]
        assert rh.sha(os.path.join(d, f"{n}.truth.json")) == m["truth_sha256"]
