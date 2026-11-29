import random
import sqlite3

import pytest

from core import db_connector
from core.rag import profiler, relationships

R = relationships


def _infer(path):
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    for t, (n, _x) in db_connector.fetch_row_counts(engine, schema).items():
        schema.tables[t]["row_count"] = n
    profiles = {t: profiler.profile_table(engine, t, i) for t, i in schema.tables.items()}
    out = R.infer_relationships(engine, schema, profiles)
    db_connector.dispose_engine(engine)
    return {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]): r for r in out}


@pytest.fixture(scope="module")
def messy(tmp_path_factory):
    rnd = random.Random(7)
    path = str(tmp_path_factory.mktemp("rel") / "m.db")
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE ou_a (ou_id INTEGER, par_id INTEGER, nm TEXT);
        CREATE TABLE wh_z (wk INTEGER, rgn_k TEXT);
        CREATE TABLE reg_t (rg_cd TEXT, rg_nm TEXT);
        CREATE TABLE snap_a (r INTEGER, wh_k INTEGER, v REAL);
        CREATE TABLE mv_a (r INTEGER, wh_k INTEGER, v REAL);
        CREATE TABLE ldg_a (r INTEGER, rgn_k TEXT, v REAL);
        CREATE TABLE cust_a (c1 INTEGER, src_n INTEGER, nm TEXT);
        CREATE TABLE cust_b (k_ref TEXT, nm TEXT);
        CREATE TABLE ord_a (r INTEGER, cust_k TEXT, src_n INTEGER, rcv_qty INTEGER);
        CREATE TABLE adj_a (adj_k INTEGER, adj_ref INTEGER);
    """)
    c.executemany("INSERT INTO ou_a VALUES (?,?,?)", [(100 + i, 100 + (i // 3) if i >= 3 else None, f"u{i}") for i in range(30)])
    c.executemany("INSERT INTO wh_z VALUES (?,?)", [(i, rg) for i, rg in zip(range(1, 7), ["EU", "NA", "MENA", "APAC", "LATAM", "EU "])])
    c.executemany("INSERT INTO reg_t VALUES (?,?)", [("NA", "North America"), ("EU", "Europe"), ("MENA", "Middle East"), ("APAC", "Asia Pacific"), ("LATAM", "Latin America")])
    c.executemany("INSERT INTO snap_a VALUES (?,?,?)", [(i, 1 + i // 600, 1.0) for i in range(3000)])
    c.executemany("INSERT INTO mv_a VALUES (?,?,?)", [(i, rnd.randint(1, 6), 1.0) for i in range(400)])
    names = ["EU", "North America", "na", "Europe", "MENA", "apac", "Latin America", "LATAM", "Asia Pacific", "Middle East"]
    c.executemany("INSERT INTO ldg_a VALUES (?,?,?)", [(i, rnd.choice(names), 1.0) for i in range(300)])
    c.executemany("INSERT INTO cust_a VALUES (?,?,?)", [(i, 1 if i < 200 else 3, "a") for i in range(1, 260)])
    c.executemany("INSERT INTO cust_b VALUES (?,?)", [(f"C-{i:06d}" if i % 2 else str(i), "b") for i in range(1000, 1200)])
    rows = [(i, str(rnd.randint(1, 199)), 1, rnd.randint(1, 500)) for i in range(250)] + \
           [(1000 + i, f"C-{rnd.randint(1000, 1199):06d}", 2, rnd.randint(1, 500)) for i in range(250)]
    c.executemany("INSERT INTO ord_a VALUES (?,?,?,?)", rows)
    c.executemany("INSERT INTO adj_a VALUES (?,?)", [(i, i - 100 if i > 100 else None) for i in range(1, 140)])
    c.commit()
    c.close()
    return _infer(path)


def test_self_reference_by_parent_token(messy):
    r = messy[("ou_a", "par_id", "ou_a", "ou_id")]
    assert r["provenance"]["mode"] == "self-reference" and r["kind"] == "inferred"


def test_same_stem_self_reference(messy):
    assert ("adj_a", "adj_ref", "adj_a", "adj_k") in messy


def test_low_diversity_sample_is_refreshed(messy):
    assert ("snap_a", "wh_k", "wh_z", "wk") in messy


def test_sibling_column_name_link(messy):
    pairs = [k for k in messy if k[1] == "wh_k"]
    assert ("mv_a", "wh_k", "wh_z", "wk") in pairs


def test_discriminator_qualified_reference_is_conditional(messy):
    hits = [r for k, r in messy.items() if k[:2] == ("ord_a", "cust_k")]
    assert hits and all(r.get("condition", {}).get("column") == "src_n" for r in hits)
    assert any(r["parent_table"] == "cust_b" for r in hits)


def test_measure_columns_are_never_keys(messy):
    assert not [k for k in messy if k[1] in ("rcv_qty", "v")]


def test_no_reverse_duplicate_for_lookup_pairs(messy):
    assert not (("reg_t", "rg_cd", "wh_z", "rgn_k") in messy and ("wh_z", "rgn_k", "reg_t", "rg_cd") in messy)


def test_code_or_name_values_link_to_lookup(messy):
    r = messy.get(("ldg_a", "rgn_k", "reg_t", "rg_cd"))
    assert r and r["provenance"]["mode"] == "alternate-key"


@pytest.mark.parametrize("a,b,expected", [("rgn", "rg", True), ("adj", "adj", False), ("c", "cust", False), ("wh", "wk", False), ("qty", "q", False)])
def test_abbreviation_rule(a, b, expected):
    assert R._abbreviates(a, b) is expected


def test_every_inferred_relationship_is_labelled(messy):
    for r in messy.values():
        assert r["kind"] == "inferred" and r["evidence"] and r["validation"]["status"] == "validated against data"
        assert 0 < r["confidence"] <= 0.9
