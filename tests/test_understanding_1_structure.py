"""Stage 1 - structural discovery: declarations recorded as declarations, observed storage and shape, twins, views."""
import sqlite3

import pytest

from core import db_connector
from core.understanding import structure


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "s.db"
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE a1 (k INTEGER PRIMARY KEY, x TEXT, y, z REAL, m INTEGER);
        CREATE TABLE a2 (k INTEGER PRIMARY KEY, x TEXT, y, z REAL, m INTEGER);
        CREATE TABLE w (code TEXT PRIMARY KEY, v INTEGER) WITHOUT ROWID;
        CREATE TABLE e (q INTEGER);
        CREATE INDEX ix_a1_y ON a1(y);
        CREATE VIEW v1 AS SELECT a1.k, w.v FROM a1 JOIN w ON w.code = a1.x;""")
    c.executemany("INSERT INTO a1 VALUES (?,?,?,?,?)", [(i, str(i), (i if i % 3 else f"t{i}"), i / 2, (i if i % 2 else "n/a")) for i in range(1, 301)])
    c.executemany("INSERT INTO a2 VALUES (?,?,?,?,?)", [(i, "a", "b", 1.0, 1) for i in range(1, 11)])
    c.executemany("INSERT INTO w VALUES (?,?)", [(f"c{i}", i) for i in range(5)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    yield structure.discover(e, db_connector.introspect_schema(e))
    db_connector.dispose_engine(e)


def test_declarations_are_recorded_as_declarations(db):
    a1 = db["tables"]["a1"]
    assert a1["declared_pk"] == ["k"] and a1["columns"]["k"]["declared_pk"] and a1["columns"]["y"]["indexed"]
    assert a1["shape"]["tier"] == "observed" and a1["rows"] == 300


def test_observed_storage_differs_from_the_declared_type(db):
    x, y = db["tables"]["a1"]["columns"]["x"], db["tables"]["a1"]["columns"]["y"]
    assert x["declared_affinity"] == "text" and x["stored_type"] == "text"           # numbers inserted as text strings stay text
    assert y["mixed_storage"] and set(y["storage_classes"]) >= {"integer", "text"}     # an untyped column storing integers and text
    m = db["tables"]["a1"]["columns"]["m"]
    assert m["declared_affinity"] == "integer" and m["mixed_storage"] and "text" in m["storage_classes"]   # 'n/a' in an INTEGER column
    assert db["tables"]["a1"]["columns"]["z"]["stored_type"] == "real"


def test_without_rowid_empty_tables_twins_and_views(db):
    assert db["tables"]["w"]["columns"]["code"]["stored_type"] == "text"              # sampled without a rowid
    assert db["tables"]["e"]["empty"] and db["tables"]["e"]["rows"] == 0
    assert ["a1", "a2"] in db["twins"]
    assert db["views"]["v1"] == ["a1", "w"]
