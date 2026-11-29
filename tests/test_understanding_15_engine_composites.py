"""Regression (2026-11-14): on the banking-abbrev and banking-legacy development databases the relationship engine returns a
discriminator-qualified composite reference (acct_hldr_mst.cust_id -> acct_hldr_mst.acct_id when hldr_role = 'PRIMARY'; the second
pair is in extra_pairs, there is no child_columns list). Stage 5 (_mark_implied) assumed every composite record carries
child_columns, raised KeyError, and the indexer silently fell back to the standard name-based semantic layer. Stage 5 now reads the
column pairs of either record shape, and the indexer reports whether the understanding was applied, failed or off."""
import pytest

from config import Config
from core import db_connector
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore
from core.understanding import pipeline, relations

ENGINE_COMPOSITE = {"kind": "inferred", "type": "composite", "child_table": "acct_hldr_mst", "child_column": "cust_id",
                    "parent_table": "acct_hldr_mst", "parent_column": "acct_id", "extra_pairs": [["hldr_role", "hldr_role"]],
                    "condition": {"column": "hldr_role", "values": ["PRIMARY"]}, "data_tier": "supported"}


def test_column_pairs_of_both_record_shapes():
    assert relations.column_pairs(ENGINE_COMPOSITE) == [("cust_id", "acct_id"), ("hldr_role", "hldr_role")]
    stage5 = {"child_column": "a", "parent_column": "x", "child_columns": ["a", "b"], "parent_columns": ["x", "y"]}
    assert relations.column_pairs(stage5) == [("a", "x"), ("b", "y")]
    assert relations.column_pairs({"child_column": "a", "parent_column": "x"}) == [("a", "x")]


def test_mark_implied_accepts_an_engine_composite_record():
    plain = {"kind": "inferred", "type": "inferred", "child_table": "acct_hldr_mst", "child_column": "cust_id", "parent_table": "cust_mst",
             "parent_column": "cust_id", "data_tier": "strong"}
    rels = [dict(ENGINE_COMPOSITE), plain]
    relations._mark_implied(rels)   # raised KeyError: 'child_columns' before the fix
    assert plain["data_tier"] == "strong"


def _index(tmp_path, suite):
    from evaluation.live_llm import suites as S
    path, _ = S.build(suite, str(tmp_path), 11)
    eng = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(eng)
    mgr = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    mgr.ensure(1, "k", eng, schema, label="x", db_type="sqlite", force=True, wait=True)
    summary = mgr.summary(1, "k")
    return eng, schema, summary


@pytest.mark.parametrize("suite", ["banking-abbrev", "banking-legacy"])
def test_understanding_runs_on_the_banking_databases_without_fallback(tmp_path, monkeypatch, suite):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", True)
    eng, schema, summary = _index(tmp_path, suite)
    km = pipeline.understand(eng, schema)   # the pipeline itself completes
    db_connector.dispose_engine(eng)
    assert km["relations"]["names_hidden"] is True
    assert summary["understanding"] == {"state": "applied", "error": None}
    assert summary["inferred_relationships"]
    assert any(t.get("source") == "data" for t in summary["tables"].values())   # stage 9 wrote data-derived meanings into the index


def test_a_failing_understanding_is_reported_not_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", True)

    def boom(*a, **k):
        raise KeyError("child_columns")
    monkeypatch.setattr(pipeline, "understand", boom)
    eng, _schema, summary = _index(tmp_path, "banking-clean")
    db_connector.dispose_engine(eng)
    assert summary["understanding"]["state"] == "failed"
    assert "KeyError" in summary["understanding"]["error"]
    assert summary["tables"]   # the standard semantic layer still produced an index


def test_understanding_off_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", False)
    eng, _schema, summary = _index(tmp_path, "banking-clean")
    db_connector.dispose_engine(eng)
    assert summary["understanding"]["state"] == "off"
