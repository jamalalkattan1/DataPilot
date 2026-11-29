"""Candidate blocking in relationship discovery must change only speed, never results."""
import os
import random
import sqlite3
import tempfile

from core import db_connector
from core.rag import profiler, relationships as R


def _schema(n=60, seed=11):
    rnd = random.Random(seed)
    p = os.path.join(tempfile.mkdtemp(), "b.db")
    con = sqlite3.connect(p)
    names = ["customer", "account", "loan", "branch", "card", "order", "item", "employee"]
    for i in range(n):
        t = f"{rnd.choice(names)}_{rnd.choice(['daily', 'map', 'ext', 'hist'])}_{i:03d}"
        con.execute(f"CREATE TABLE {t} (rec_id INTEGER PRIMARY KEY, cust_id INTEGER, acct_no INTEGER, emp_by INTEGER, amt REAL, ref_cd TEXT)")
        rows = rnd.randint(20, 150)
        con.executemany(f"INSERT INTO {t} VALUES (?,?,?,?,?,?)",
                        [(r, rnd.randint(1, 120), rnd.randint(1, 400), rnd.randint(1, 60), rnd.random(), f"C{rnd.randint(1, 30)}")
                         for r in range(1, rows + 1)])
    con.execute("CREATE TABLE customer (cust_id INTEGER PRIMARY KEY, nm TEXT)")
    con.executemany("INSERT INTO customer VALUES (?,?)", [(i, f"c{i}") for i in range(1, 121)])
    con.execute("CREATE TABLE hr_employee (emp_no INTEGER PRIMARY KEY, nm TEXT)")
    con.executemany("INSERT INTO hr_employee VALUES (?,?)", [(i, f"e{i}") for i in range(1, 61)])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    sch = db_connector.introspect_schema(eng)
    for t, (cnt, _e) in db_connector.fetch_row_counts(eng, sch).items():
        sch.tables[t]["row_count"] = cnt
    return eng, sch, {t: profiler.profile_table(eng, t, sch.tables[t]) for t in sch.tables}


def _keys(rels):
    return sorted((r["child_table"], r["child_column"], r["parent_table"], r["parent_column"], r["confidence"], r["ambiguous"],
                   tuple(r["alternatives"])) for r in rels)


def test_blocking_is_exact():
    for budget in (40, 5000):
        eng, sch, prof = _schema()
        R.BLOCKING = False
        try:
            plain = _keys(R.infer_relationships(eng, sch, prof, max_probes=budget))
        finally:
            R.BLOCKING = True
        eng, sch, prof = _schema()
        assert _keys(R.infer_relationships(eng, sch, prof, max_probes=budget)) == plain


def test_unrelated_tables_primary_keys_are_not_references():
    eng, sch, prof = _schema()
    rels = R.infer_relationships(eng, sch, prof)
    assert not [r for r in rels if r["child_column"] == r["parent_column"] == "rec_id" and r["child_table"] != r["parent_table"]
                and not R._tables_share_concept(r["child_table"], r["parent_table"])]


def test_retrieval_document_cache_sees_writes_from_another_store_object_in_the_same_second():
    from core.rag import retriever
    from core.rag.vector_store import VectorStore
    from tests.test_generalization_patterns import _index
    spec = {"tables": [{"t": "cust_mst", "n": 30, "m": [], "c": [("cust_id", "pk"), ("cust_nm", "name")]}]}
    st, _sch, _d, _c, _r = _index(spec)
    idx = st.get_index(1, "k")
    before = retriever._index_docs(st, 1, idx, "tables")["cust_mst"].get("meaning")
    other = VectorStore(st.path)
    doc = next(x for x in other.get_docs(1, idx["id"], doc_type="table") if x["table_name"] == "cust_mst")
    payload = dict(doc["payload"], meaning="changed meaning")
    other.commit_build(1, idx["id"], [{**{k: doc[k] for k in ("object_key", "doc_type", "table_name", "text")}, "payload": payload,
                                       "content_hash": "x", "column_name": doc.get("column_name", "")}], [], {}, [],
                       {"doc_count": idx["doc_count"]})
    idx2 = st.get_index(1, "k")
    assert idx2["doc_count"] == idx["doc_count"]
    assert retriever._index_docs(st, 1, idx2, "tables")["cust_mst"]["meaning"] == "changed meaning" != before


def test_expensive_value_checks_are_skipped_for_huge_unindexed_parents(monkeypatch):
    from core.rag import relationships as R
    calls = []
    monkeypatch.setattr(R, "_probe_in", lambda *a, **k: calls.append(a) or 10)
    big = {"table": "hist", "column": "txn_id", "strength": "observed", "rows": R.ROW_CHECK_PARENT_MAX + 1, "domain_loaded": False}
    assert R._row_containment(None, {"table": "c", "column": "x"}, big) is None
    small_declared = dict(big, strength="declared")
    # declared (indexed) parents keep the row-level check; it runs a query, which fails here on the missing engine and yields None
    assert R._row_containment(None, {"table": "c", "column": "x"}, small_declared) is None
