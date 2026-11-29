import sqlite3

import pytest

from core.rag.relationships import _polymorphic_columns
from evaluation.banking import run_banking_eval as rbe


@pytest.mark.parametrize("style,seed", [("abbrev", 11), ("clean", 21)])
def test_banking_dev_and_validation_regression_guard(style, seed, tmp_path):
    res = rbe.run(style, seed, "ci", str(tmp_path), scale=0.3)
    assert res["table_meaning"]["hit_pct"] >= 90 and res["table_meaning"]["confidently_wrong"] == 0
    assert res["relationships"]["recall_pct"] >= 95 and res["relationships"]["precision_pct"] >= 95
    assert res["retrieval"]["all_required_tables_pct"] >= 90 and res["retrieval"]["table_recall"] >= 0.95
    assert res["reference_sql"]["validated_and_executed"] == res["reference_sql"]["cases"]
    fin = res["financial_recomputation"]
    assert fin["completed_transfers_by_currency_matches_independent_calc"] and fin["ledger_balance_by_currency_matches_independent_calc"]


def test_type_paired_ids_are_recognised_as_polymorphic():
    cols = lambda *names: {"columns": [{"name": n} for n in names]}  # noqa: E731
    assert _polymorphic_columns(cols("log_id", "obj_id", "obj_typ")) == {"obj_id"}
    assert _polymorphic_columns(cols("id", "parent_id", "parent_type")) == {"parent_id"}
    assert _polymorphic_columns(cols("id", "customer_id", "customer_type")) == set()
    assert _polymorphic_columns(cols("id", "object_id")) == set()


def test_polymorphic_id_is_not_linked_to_an_arbitrary_table(tmp_path, manager):
    from tests.conftest import build_index
    path = str(tmp_path / "poly.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE accounts (account_id INTEGER PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE audit (audit_id INTEGER PRIMARY KEY, object_id INTEGER, object_type TEXT)")
    con.executemany("INSERT INTO accounts VALUES (?,?)", [(i, f"a{i}") for i in range(1, 200)])
    con.executemany("INSERT INTO audit VALUES (?,?,?)", [(i, (i % 150) + 1, "ACCOUNT" if i % 2 else "LOAN") for i in range(1, 300)])
    con.commit(); con.close()
    build_index(manager, path)
    idx = manager.store.get_index(1, "k")
    rels = [d["payload"] for d in manager.store.get_docs(1, idx["id"], doc_type="relationship")]
    assert not [r for r in rels if r["child_table"] == "audit" and r["child_column"] == "object_id" and not r.get("condition")]


def test_bag_cache_is_not_shared_between_stores_or_schemas():
    from core.rag import retriever

    class _Store:
        def __init__(self, token):
            self.token = token

        def get_docs(self, *a, **k):
            return []

    class _S:
        def __init__(self, names):
            self.tables = {n: {} for n in names}

    idx = {"id": 1, "doc_count": 0, "updated_at": "t"}
    first = retriever._bags(_Store(1), 1, idx, _S(["ln_mst"]))
    second = retriever._bags(_Store(2), 1, idx, _S(["loan"]))
    third = retriever._bags(_Store(2), 1, idx, _S(["card"]))
    assert "ln_mst" in first and "ln_mst" not in second and "loan" in second
    assert "card" in third and "loan" not in third
