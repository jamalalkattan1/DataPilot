"""Phase 6: relationship discovery when names carry no meaning (opaque identifiers). Unit / local-integration tests on small
synthetic SQLite databases (real SQLite, no mocks). Measured benefit: internal research notes (not published)"""
import random
import sqlite3

import pytest

from config import Config
from core import db_connector
from core.rag import profiler, relationships as R


def _infer(path):
    e = db_connector.connect("sqlite", sqlite_path=str(path))
    s = db_connector.introspect_schema(e)
    for t, (n, ex) in db_connector.fetch_row_counts(e, s).items():
        s.tables[t]["row_count"], s.tables[t]["row_count_exact"] = n, ex
    prof = {t: profiler.profile_table(e, t, s.tables[t], sample_rows=Config.INDEX_SAMPLE_ROWS) for t in s.tables}
    for t in prof:
        prof[t]["row_count"] = s.tables[t].get("row_count")
    rels = R.infer_relationships(e, s, prof, max_probes=600)
    db_connector.dispose_engine(e)
    return {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]): r for r in rels}


@pytest.mark.parametrize("name,opaque", [("dh74k", True), ("c03", True), ("x7", True), ("fld_2", True), ("sq_n", True),
                                         ("cust_k", False), ("bed_no", False), ("qty", False), ("par_id", False), ("ou_cd", False)])
def test_opaque_names_are_names_without_any_recognisable_word(name, opaque):
    assert R._is_opaque(name) is opaque


def _shop(path):
    rnd = random.Random(7)
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE qz71k (bv12x INTEGER PRIMARY KEY, hm40t TEXT)")                    # lookup: 6 rows with a label
    c.execute("CREATE TABLE tp38d (wx10k INTEGER PRIMARY KEY, nd51c TEXT, rr23f REAL)")         # parent: 400 rows
    c.execute("CREATE TABLE gk55s (mc78d INTEGER PRIMARY KEY, kt50m INTEGER, sn80j INTEGER, zz91b INTEGER)")
    c.executemany("INSERT INTO qz71k VALUES (?, ?)", [(i, f"type {i}") for i in range(1, 7)])
    c.executemany("INSERT INTO tp38d VALUES (?, ?, ?)", [(i, f"n{i}", rnd.random()) for i in range(1, 401)])
    c.executemany("INSERT INTO gk55s VALUES (?, ?, ?, ?)",
                  [(i, rnd.randint(1, 400), rnd.randint(1, 6), rnd.randint(1000, 5000)) for i in range(1, 1501)])
    c.commit()
    c.close()


def test_references_are_found_from_data_alone_when_names_are_opaque(tmp_path):
    p = tmp_path / "opaque.db"
    _shop(p)
    rels = _infer(p)
    fk = rels[("gk55s", "kt50m", "tp38d", "wx10k")]
    assert fk["provenance"]["mode"] == "evidence-only" and fk["containment"] == 1.0
    assert any("no name similarity" in e for e in fk["evidence"])
    lk = rels[("gk55s", "sn80j", "qz71k", "bv12x")]                 # a 6-row lookup with a label column
    assert lk["provenance"]["mode"] == "lookup"
    assert not any(k[1] == "zz91b" for k in rels)                  # a measure outside every key range is never a reference
    assert all(r["tier"] != "strong" or r["provenance"]["mode"] not in ("evidence-only", "lookup") for r in rels.values())


def test_identical_opaque_names_are_not_name_evidence(tmp_path):
    p = tmp_path / "collide.db"
    rnd = random.Random(3)
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t01 (c01 INTEGER PRIMARY KEY, c02 TEXT)")
    c.execute("CREATE TABLE t02 (c01 INTEGER PRIMARY KEY, c02 TEXT)")
    c.execute("CREATE TABLE t03 (c04 INTEGER PRIMARY KEY, c01 INTEGER)")
    c.executemany("INSERT INTO t01 VALUES (?, ?)", [(i, f"a{i}") for i in range(1, 501)])
    c.executemany("INSERT INTO t02 VALUES (?, ?)", [(i, f"b{i}") for i in range(1, 301)])
    c.executemany("INSERT INTO t03 VALUES (?, ?)", [(i, rnd.randint(1, 300)) for i in range(1, 2001)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    assert R.name_affinity("t03", "c01", "t01", "c01")[0] > 0          # the raw name rule still sees "identical"
    db_connector.dispose_engine(e)
    rels = _infer(p)
    # t03.c01 (1..300) fits t02's key range exactly; the identical name "c01" in t01 (1..500) is not evidence
    assert ("t03", "c01", "t02", "c01") in rels or not any(k[:2] == ("t03", "c01") and k[2] == "t01" for k in rels)
    assert not any(k[:2] == ("t03", "c01") and k[2] == "t01" and v["tier"] == "strong" for k, v in rels.items())


def test_opaque_hierarchy_is_recognised_and_a_measure_in_the_key_range_is_not(tmp_path):
    p = tmp_path / "tree.db"
    rnd = random.Random(11)
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE gr9 (c01 INTEGER PRIMARY KEY, c02 TEXT, c03 INTEGER, c04 INTEGER)")
    rows = []
    for i in range(1, 301):
        parent = None if i <= 5 else rnd.randint(1, min(i - 1, 60))        # a forest: parents always earlier rows
        rows.append((i, f"cat {i}", parent, rnd.randint(1, 250)))           # c04: a measure that falls inside the key range
    c.executemany("INSERT INTO gr9 VALUES (?, ?, ?, ?)", rows)
    c.commit()
    c.close()
    rels = _infer(p)
    tree = rels[("gr9", "c03", "gr9", "c01")]
    assert tree["relationship_type"] == "self_reference"
    assert ("gr9", "c04", "gr9", "c01") not in rels


def test_forest_check(tmp_path):
    p = tmp_path / "f.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t (k INTEGER PRIMARY KEY, p INTEGER)")
    c.executemany("INSERT INTO t VALUES (?, ?)", [(1, None), (2, 1), (3, 1), (4, 2)])
    c.execute("CREATE TABLE u (k INTEGER PRIMARY KEY, p INTEGER)")
    c.executemany("INSERT INTO u VALUES (?, ?)", [(1, 2), (2, 3), (3, 1)])                 # a cycle
    c.execute("CREATE TABLE w (k INTEGER PRIMARY KEY, p INTEGER)")
    c.executemany("INSERT INTO w VALUES (?, ?)", [(1, 1), (2, 1)])                         # a self loop
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    assert R._no_self_loops(e, "t", "p", "k") is True
    assert R._no_self_loops(e, "u", "p", "k") is False
    assert R._no_self_loops(e, "w", "p", "k") is False
    db_connector.dispose_engine(e)
