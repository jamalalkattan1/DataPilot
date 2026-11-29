"""Relationship inference: data evidence outweighs names (found on the messy2 benchmark, 2026-11-14).
Each case isolates one pattern; names are deliberately misleading or meaningless."""
import random
import sqlite3

import pytest

from config import Config
from core import db_connector
from core.rag import profiler, relationships


def _infer(path):
    e = db_connector.connect("sqlite", sqlite_path=str(path))
    s = db_connector.introspect_schema(e)
    for t, (n, _x) in db_connector.fetch_row_counts(e, s).items():
        s.tables[t]["row_count"] = n
    prof = {t: profiler.profile_table(e, t, s.tables[t], sample_rows=Config.INDEX_SAMPLE_ROWS) for t in s.tables}
    for t in prof:
        prof[t]["row_count"] = s.tables[t].get("row_count")
    rels = relationships.infer_relationships(e, s, prof)
    db_connector.dispose_engine(e)
    return {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in rels}


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    p = tmp_path_factory.mktemp("don") / "d.db"
    r = random.Random(4)
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE customers_old (id INTEGER PRIMARY KEY, company TEXT);
        CREATE TABLE depot (did INTEGER, nm TEXT);
        CREATE TABLE hauler (cd TEXT, nm TEXT);
        CREATE TABLE deliveries (id INTEGER PRIMARY KEY, cust_id INTEGER, via TEXT, n INTEGER);
        CREATE TABLE loc (loc_id INTEGER PRIMARY KEY, nm TEXT);
        CREATE TABLE usr (uid INTEGER PRIMARY KEY, nm TEXT);
        CREATE TABLE item (iid INTEGER PRIMARY KEY, descr TEXT);
        CREATE TABLE case_log (cid INTEGER PRIMARY KEY, owner_id INTEGER, t0 TEXT);""")
    c.executemany("INSERT INTO customers_old VALUES (?,?)", [(i, f"S{i}") for i in range(1, 61)])
    c.executemany("INSERT INTO depot VALUES (?,?)", [(i, f"Depot {i}") for i in range(1, 9)])
    c.executemany("INSERT INTO hauler VALUES (?,?)", [(cd, cd.title()) for cd in ("DHX", "UPZ", "FDX", "PST", "LOC")])
    c.executemany("INSERT INTO loc VALUES (?,?)", [(i, f"L{i}") for i in range(1, 26)])
    c.executemany("INSERT INTO usr VALUES (?,?)", [(i, f"U{i}") for i in range(1, 301)])
    c.executemany("INSERT INTO item VALUES (?,?)", [(i, f"I{i}") for i in range(1, 401)])
    c.executemany("INSERT INTO deliveries VALUES (?,?,?,?)",
                  [(i, r.randint(1, 8), r.choice(["DHX", "UPZ", "FDX", "PST", "LOC"]), r.choice([1, 1, 2, 3, 5, 10, 25]))
                   for i in range(1, 12001)])
    c.executemany("INSERT INTO case_log VALUES (?,?,?)", [(i, r.randint(1, 300), "2024-01-01") for i in range(1, 6001)])
    c.commit()
    c.close()
    return _infer(p)


def test_a_reference_follows_the_key_range_it_fills_not_its_name(db):
    assert ("deliveries", "cust_id", "depot", "did") in db              # values 1-8 = every depot key
    assert ("deliveries", "cust_id", "customers_old", "id") not in db   # the name says customer; 8 of 60 keys


def test_a_text_code_into_a_small_labelled_lookup(db):
    assert ("deliveries", "via", "hauler", "cd") in db


def test_a_quantity_is_not_a_reference_to_a_small_key_range(db):
    assert not any(c == ("deliveries", "n") for c in [(x[0], x[1]) for x in db])   # 6 values over 12,000 rows, keys 1-25


def test_a_statistically_implausible_wider_range_is_not_an_alternative(db):
    assert ("case_log", "owner_id", "usr", "uid") in db                 # 1-300 inside both 1-300 and 1-400
    assert ("case_log", "owner_id", "item", "iid") not in db


def test_an_order_biased_profile_sample_does_not_reject_a_real_reference(tmp_path):
    """Snapshot rows written product by product: the first 500 rows show few products; the containment sample sees them all."""
    p = tmp_path / "s.db"
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE itm (p_7 INTEGER PRIMARY KEY, nm TEXT); CREATE TABLE snap (d TEXT, p_7 INTEGER, q INTEGER);")
    c.executemany("INSERT INTO itm VALUES (?,?)", [(i, f"P{i}") for i in range(1, 131)])
    rows = [(f"2024-{m:02d}-28", pid, 5) for pid in range(1, 121) for m in range(1, 13)]
    c.executemany("INSERT INTO snap VALUES (?,?,?)", rows)     # ordered by product: 500-row sample = ~42 products
    c.commit()
    c.close()
    assert ("snap", "p_7", "itm", "p_7") in _infer(p)
