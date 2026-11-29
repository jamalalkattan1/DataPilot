import json
import sqlite3

import pytest

from core import db_connector
from core.rag import profiler, relationships, semantics
from tests.conftest import connect


def _profiles(engine, schema, **kw):
    for t, (n, _) in db_connector.fetch_row_counts(engine, schema).items():
        schema.tables[t]["row_count"] = n
    return {t: profiler.profile_table(engine, t, i, **kw) for t, i in schema.tables.items()}


# ------------------------------------------------------------------ profiler
def test_profile_statistics_and_exact_ranges(shop_path):
    engine, schema = connect(shop_path)
    schema.tables["orders"]["row_count"] = 400
    p = profiler.profile_table(engine, "orders", schema.tables["orders"], sample_rows=50)
    cols = p["columns"]
    assert p["sampled_rows"] == 50 and not p["sampled_all"]
    assert cols["order_id"]["max"] == 400.0 and cols["order_id"]["exact_range"]
    assert cols["order_date"]["value_kind"] == "date_text" and cols["order_date"]["min"] >= "2024-01-01"
    assert {v[0] for v in cols["status"]["top_values"]} <= {"pending", "shipped", "delivered", "cancelled"}


def test_sensitive_columns_never_expose_values(shop_path):
    engine, schema = connect(shop_path)
    p = profiler.profile_table(engine, "customers", schema.tables["customers"])["columns"]
    for name in ("email", "first_name", "last_name"):
        assert p[name]["sensitive"] == "pii"
        assert not any(k in p[name] for k in ("top_values", "examples", "key_sample", "min", "max"))
    assert p["city"]["sensitive"] is None and p["city"]["top_values"]
    dump = json.dumps(p)
    assert "@example.com" not in dump and "Haddad" not in dump


def test_value_based_pii_detection(tmp_path):
    path = str(tmp_path / "p.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, contact TEXT)")
    con.executemany("INSERT INTO t VALUES (?,?)", [(i, f"person{i}@mail.com") for i in range(30)])
    con.commit()
    con.close()
    engine, schema = connect(path)
    p = profiler.profile_table(engine, "t", schema.tables["t"])["columns"]["contact"]
    assert p["sensitive"] == "pii" and "examples" not in p and "top_values" not in p


def test_raw_values_can_be_disabled(shop_path):
    engine, schema = connect(shop_path)
    p = profiler.profile_table(engine, "orders", schema.tables["orders"], collect_values=False)["columns"]
    assert "top_values" not in p["status"] and "examples" not in p["status"]
    assert p["status"]["distinct"] == 4


def test_profile_failure_is_contained(shop_path):
    engine, schema = connect(shop_path)
    info = dict(schema.tables["orders"])
    p = profiler.profile_table(engine, "no_such_table", info)
    assert p["error"] and p["columns"] == {}


# ------------------------------------------------------------- relationships
def test_declared_relationships_are_verified(shop_path):
    _, schema = connect(shop_path)
    rels = relationships.declared_relationships(schema)
    assert all(r["kind"] == "verified" and r["confidence"] == 1.0 for r in rels)
    assert ("orders", "customer_id", "customers", "customer_id") in {
        (r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in rels}


TRUTH = {("TBL_ORD_DTL", "ORD_NO", "TBL_ORD_HDR", "ORD_NO"), ("TBL_ORD_DTL", "PRD_CD", "TBL_PRD_MST", "PRD_CD"),
         ("TBL_ORD_HDR", "CST_NO", "TBL_CST_MST", "CST_NO"), ("TBL_PRD_MST", "CAT_CD", "TBL_CAT_MST", "CAT_CD"),
         ("TBL_EMP_MST", "DPT_CD", "TBL_DPT_MST", "DPT_CD")}


@pytest.mark.parametrize("fixture", ["obf_path", "obf_bare_path"])
def test_inferred_relationships_on_obfuscated_schema(request, fixture):
    path = request.getfixturevalue(fixture)
    engine, schema = connect(path)
    profiles = _profiles(engine, schema)
    inferred = relationships.infer_relationships(engine, schema, profiles, ignore_declared=True)
    found = {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in inferred}
    assert found == TRUTH
    for r in inferred:
        assert r["kind"] == "inferred" and r["confidence"] < 1.0 and r["evidence"] and r["containment"] >= 0.9


def test_unrelated_columns_are_not_linked(obf_bare_path):
    engine, schema = connect(obf_bare_path)
    inferred = relationships.infer_relationships(engine, schema, _profiles(engine, schema))
    assert not [r for r in inferred if "TBL_MISC_01" in (r["child_table"], r["parent_table"])]


def test_inference_does_not_duplicate_declared(obf_path):
    engine, schema = connect(obf_path)
    assert relationships.infer_relationships(engine, schema, _profiles(engine, schema)) == []


def test_name_affinity_rules():
    assert relationships.name_affinity("orders", "customer_id", "customers", "id")[0] >= 0.8
    assert relationships.name_affinity("TBL_ORD_HDR", "CST_NO", "TBL_CST_MST", "CST_NO")[0] >= 0.8
    assert relationships.name_affinity("film", "length", "actor", "actor_id")[0] == 0.0


# ----------------------------------------------------------------- semantics
def test_heuristics_expand_cryptic_names(obf_path):
    engine, schema = connect(obf_path)
    profiles = _profiles(engine, schema)
    sem = semantics.build_heuristic("TBL_ORD_HDR", schema.tables["TBL_ORD_HDR"], profiles["TBL_ORD_HDR"], 2)
    assert "order" in sem["table"]["meaning"] and "header" in sem["table"]["meaning"]
    assert sem["table"]["source"] == "heuristic" and sem["table"]["confidence"] < 1
    cols = sem["columns"]
    assert cols["CST_NO"]["role"] == "foreign_key" and "customer" in cols["CST_NO"]["meaning"]
    assert cols["AMT_01"]["role"] == "monetary_amount" and "amount" in cols["AMT_01"]["meaning"]
    assert cols["DT_02"]["role"] == "date"
    assert all(c["source"] in ("heuristic", "verified") for c in cols.values())


def test_unclear_columns_stay_uncertain(obf_path):
    engine, schema = connect(obf_path)
    profiles = _profiles(engine, schema)
    sem = semantics.build_heuristic("TBL_MISC_01", schema.tables["TBL_MISC_01"], profiles["TBL_MISC_01"], 0)
    for col in ("X17", "Y03", "Z99"):
        c = sem["columns"][col]
        assert c["uncertain"] and c["confidence"] < 0.5
        assert "unclear" in c["meaning"]


def test_database_comment_is_verified_and_wins():
    info = {"kind": "table", "comment": "Customer invoices", "primary_key": [], "foreign_keys": [],
            "columns": [{"name": "AMT_01", "type": "NUMERIC", "nullable": True, "primary_key": False,
                         "comment": "Invoice total in USD"}], "row_count": 10}
    sem = semantics.build_heuristic("T1", info, None, 0)
    assert sem["table"]["source"] == "verified" and sem["table"]["description"] == "Customer invoices"
    assert sem["columns"]["AMT_01"]["source"] == "verified" and sem["columns"]["AMT_01"]["confidence"] == 1.0


def _llm_json(tables):
    return json.dumps({"tables": tables})


def test_llm_enrichment_is_merged_and_labelled(monkeypatch, obf_path):
    engine, schema = connect(obf_path)
    profiles = _profiles(engine, schema)
    answer = _llm_json([{"table": "TBL_MISC_01", "meaning": "sensor readings", "description": "Looks like readings.",
                         "kind": "log", "confidence": 0.35,
                         "columns": [{"column": "X17", "meaning": "device code", "role": "code", "confidence": 0.3},
                                     {"column": "GHOST", "meaning": "invented", "role": "name", "confidence": 0.9}]}])
    monkeypatch.setattr(semantics.llm_engine, "_generate", lambda prompt: answer)
    sem, mode = semantics.build_semantics(schema, profiles, ["TBL_MISC_01"], {}, use_llm=True)
    cols = sem["TBL_MISC_01"]["columns"]
    assert mode == "ai+heuristic"
    assert "GHOST" not in cols
    assert cols["X17"]["uncertain"] and cols["X17"]["confidence"] <= 0.45
    assert sem["TBL_MISC_01"]["table"]["uncertain"]


def test_llm_failures_degrade_to_heuristics(monkeypatch, obf_path):
    engine, schema = connect(obf_path)
    profiles = _profiles(engine, schema)

    def boom(prompt):
        raise RuntimeError("service down")

    monkeypatch.setattr(semantics.llm_engine, "_generate", boom)
    sem, mode = semantics.build_semantics(schema, profiles, ["TBL_CST_MST"], {}, use_llm=True)
    assert mode == "heuristic-only" and sem["TBL_CST_MST"]["table"]["source"] == "heuristic"
    monkeypatch.setattr(semantics.llm_engine, "_generate", lambda p: "not json at all")
    assert semantics.build_semantics(schema, profiles, ["TBL_CST_MST"], {}, use_llm=True)[1] == "heuristic-only"


def test_llm_prompt_contains_no_sensitive_values(monkeypatch, shop_path):
    engine, schema = connect(shop_path)
    profiles = _profiles(engine, schema)
    seen = []
    monkeypatch.setattr(semantics.llm_engine, "_generate", lambda p: seen.append(p) or "{}")
    semantics.build_semantics(schema, profiles, ["customers"], {}, use_llm=True)
    prompt = seen[0]
    assert "@example.com" not in prompt and "Haddad" not in prompt and "values withheld" in prompt
    assert shop_path not in prompt
