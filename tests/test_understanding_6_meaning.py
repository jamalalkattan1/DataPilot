"""Stage 6 - semantic understanding from data only: roles, kinds and business concepts on a schema with opaque names."""
import random
import sqlite3

import pytest

from core import db_connector
from core.understanding import pipeline


@pytest.fixture(scope="module")
def km(tmp_path_factory):
    p = tmp_path_factory.mktemp("m") / "m.db"
    rnd = random.Random(5)
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE a (k INTEGER PRIMARY KEY, e TEXT, n TEXT);
        CREATE TABLE b (k INTEGER PRIMARY KEY, s TEXT, p REAL);
        CREATE TABLE h (k INTEGER PRIMARY KEY, r INTEGER, d TEXT, st TEXT);
        CREATE TABLE l (o INTEGER, i INTEGER, q INTEGER, u REAL, f REAL);
        CREATE TABLE z (k INTEGER PRIMARY KEY, nm TEXT);""")
    c.executemany("INSERT INTO a VALUES (?,?,?)", [(i, f"user{i}@mail{i % 9}.com", f"Person {i}") for i in range(1, 501)])
    c.executemany("INSERT INTO b VALUES (?,?,?)", [(i, f"SKU-{i:05d}", round(rnd.uniform(2, 300), 2)) for i in range(1, 81)])
    c.executemany("INSERT INTO h VALUES (?,?,?,?)", [(i, rnd.randint(1, 500), f"2024-{1 + i % 12:02d}-{1 + i % 28:02d}",
                                                       rnd.choice(["open", "shipped", "delivered", "cancelled"])) for i in range(1, 3001)])
    c.executemany("INSERT INTO l VALUES (?,?,?,?,?)", [(o, rnd.randint(1, 80), rnd.randint(1, 12), round(rnd.uniform(2, 300), 2),
                                                         rnd.choice([0.0, 0.05, 0.1])) for o in range(1, 3001) for _ in range(1 + o % 3)])
    c.executemany("INSERT INTO z VALUES (?,?)", [(i, f"Zone {i}") for i in range(1, 7)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    out = pipeline.understand(e, db_connector.introspect_schema(e))["meaning"]
    db_connector.dispose_engine(e)
    return out


def test_column_roles(km):
    r = {t: {c: v["value"] for c, v in cols.items()} for t, cols in km["columns"].items()}
    assert r["h"]["k"] == "identifier" and r["h"]["r"] == "foreign_key" and r["h"]["d"] == "date" and r["h"]["st"] == "status"
    assert r["l"]["o"] == "foreign_key" and r["l"]["q"] == "quantity" and r["l"]["u"] == "monetary_amount"
    assert r["a"]["e"] == "email" and r["a"]["n"] == "name" and r["b"]["s"] == "code"


def test_kinds(km):
    k = {t: v["value"] for t, v in km["table_kinds"].items()}
    assert k["z"] == "lookup" and k["h"] == "transaction" and k["l"] == "transaction" and k["a"] == "entity"


def test_concepts_with_evidence(km):
    c = km["concepts"]
    assert c["l"]["value"] == "order line" and c["h"]["value"] == "sales order"
    assert c["b"]["value"] == "product" and c["a"]["value"] == "customer"
    assert all(c[t]["evidence"] for t in "abhl")
    assert c["z"]["tier"] in ("unknown", "weak", "ambiguous") or c["z"]["value"] is None   # unreferenced list: no claim

