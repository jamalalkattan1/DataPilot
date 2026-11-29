"""Stages 7 and 8 on opaque names: business rules from data (status variants, negative states, refunds, pending outcomes,
validity intervals, duplicate entities, line value) and exact validation (declared FK orphans, copies)."""
import random
import sqlite3

import pytest

from core import db_connector
from core.understanding import pipeline


@pytest.fixture(scope="module")
def km(tmp_path_factory):
    p = tmp_path_factory.mktemp("b") / "b.db"
    rnd = random.Random(9)
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE a (k INTEGER PRIMARY KEY, e TEXT, n TEXT);
        CREATE TABLE b (k INTEGER PRIMARY KEY, s TEXT, p REAL);
        CREATE TABLE h (k INTEGER PRIMARY KEY, r INTEGER, d TEXT, st TEXT, d9 TEXT);
        CREATE TABLE l (o INTEGER, i INTEGER, q INTEGER, u REAL, f REAL);
        CREATE TABLE y (k INTEGER PRIMARY KEY, o INTEGER, d TEXT, v REAL);
        CREATE TABLE x (i INTEGER, f TEXT, t TEXT, v REAL);
        CREATE TABLE w (k INTEGER PRIMARY KEY, r INTEGER REFERENCES a(k));
        CREATE TABLE cp (n TEXT, ts TEXT);""")
    people = [(i, f"user{i}@mail{i % 9}.com", f"Person {i}") for i in range(1, 501)]
    people += [(500 + i, f"USER{i}@mail{i % 9}.com ", f"Person {i}b") for i in range(1, 21)]        # 20 duplicate customers
    c.executemany("INSERT INTO a VALUES (?,?,?)", people)
    c.executemany("INSERT INTO b VALUES (?,?,?)", [(i, f"SKU-{i:05d}", round(rnd.uniform(2, 300), 2)) for i in range(1, 81)])
    hs = []
    for i in range(1, 3001):
        st = rnd.choice(["open", "shipped", "delivered", "CANCELLED", "cancelled", "Canceled"])
        d = f"2024-{1 + i % 12:02d}-{1 + i % 20:02d}"
        hs.append((i, rnd.randint(1, 520), d, st, f"2024-{1 + i % 12:02d}-{25 + i % 3:02d}" if st == "delivered" else None))
    c.executemany("INSERT INTO h VALUES (?,?,?,?,?)", hs)
    c.executemany("INSERT INTO l VALUES (?,?,?,?,?)", [(o, rnd.randint(1, 80), rnd.randint(1, 12), round(rnd.uniform(2, 300), 2),
                                                         rnd.choice([0.0, 0.05, 0.1])) for o in range(1, 3001) for _ in range(1 + o % 3)])
    c.executemany("INSERT INTO y VALUES (?,?,?,?)", [(i, rnd.randint(1, 3000), f"2024-{1 + i % 12:02d}-{1 + i % 27:02d}",
                                                       round(rnd.uniform(-80, 400), 2)) for i in range(1, 1501)])
    hist = []
    for i in range(1, 81):
        hist += [(i, "2023-01-01", "2023-06-30", 10.0), (i, "2023-07-01", "2023-12-31", 11.0), (i, "2024-01-01", None, 12.5)]
    c.executemany("INSERT INTO x VALUES (?,?,?,?)", hist)
    c.executemany("INSERT INTO w VALUES (?,?)", [(i, i if i <= 90 else 9000 + i) for i in range(1, 101)])     # 10% orphans
    c.executemany("INSERT INTO cp VALUES (?,?)", [(f"Person {i}", "2019-05-01 10:00") for i in range(1, 301)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    out = pipeline.understand(e, db_connector.introspect_schema(e))
    db_connector.dispose_engine(e)
    return out


def rules(km, t, kind):
    return [r for r in km["business"][t]["rules"] if r["kind"] == kind]


def test_status_variants_and_negative_state(km):
    v = rules(km, "h", "value_variants")[0]
    assert {"cancelled", "canceled"} <= set(next(g for g in v["groups"].values() if "cancelled" in g))
    n = rules(km, "h", "negative_state")[0]
    assert "cancelled" in n["predicate"] and "canceled" in n["predicate"] and "LOWER(TRIM(" in n["predicate"]


def test_pending_outcome_refunds_intervals_duplicates_line_value(km):
    assert rules(km, "h", "outcome_pending")[0]["columns"] == ["d9"]
    assert rules(km, "y", "negative_amount")[0]["columns"] == ["v"]
    iv = rules(km, "x", "validity_interval")[0]
    assert iv["columns"] == ["i", "f", "t"] and iv["predicate"].replace('"', '') == 't IS NULL'
    dup = rules(km, "a", "duplicate_entities")
    assert any(r["columns"][0] == "e" and "20 a rows" in r["value"] for r in dup)
    lv = rules(km, "l", "line_value")[0]
    assert lv["expression"].replace('"', '') == 'q * u * (1 - f)' and lv["header"]["table"] == "h"


def test_declared_foreign_key_with_orphans_is_demoted(km):
    w = next(r for r in km["relations"]["declared"] if r["child_table"] == "w")
    assert w["validation"]["stage8_exact"]["orphan_rows"] == 10 and w["data_tier"] == "supported"


def test_copy_detected_by_value_overlap(km):
    cps = km["validation"]["checks"]["copies"]
    assert any(c["table"] == "cp" and c["source"] == "a" for c in cps)
    assert km["meaning"]["concepts"]["cp"]["value"] == "export / copy of a"

