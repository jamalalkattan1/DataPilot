"""Stage 4 - cross-column analysis on opaque names: composite keys, FDs, date order, status-date links, sequences, derived."""
import sqlite3

import pytest

from core import db_connector
from core.understanding import pipeline


@pytest.fixture
def km(tmp_path):
    p = tmp_path / "c.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE h (a INTEGER, b TEXT, d1 TEXT, d2 TEXT, s TEXT, g INTEGER, gl TEXT)")
    c.execute("CREATE TABLE l (x INTEGER, y INTEGER, q INTEGER, pr REAL, tot REAL, ds REAL, net REAL)")
    rows, lines = [], []
    for i in range(1, 401):
        st = ["OPEN", "SHIPPED", "DONE", "CANCELLED"][i % 4]
        d2 = None if st in ("OPEN", "CANCELLED") else f"2024-{1 + i % 12:02d}-{1 + i % 20 + 5:02d}"
        rows.append((i, f"r{i}", f"2024-{1 + i % 12:02d}-{1 + i % 20:02d}", d2, st, i % 13, f"grp{i % 13}"))
        for k in range(1, 1 + i % 4 + 1):
            q, pr, ds = 1 + (i + k) % 7, round(2.5 + (i * k) % 40, 2), [0.0, 0.1, 0.25][k % 3]
            lines.append((i, k, q, pr, round(q * pr, 2), ds, round(q * pr * (1 - ds), 2)))
    c.executemany("INSERT INTO h VALUES (?,?,?,?,?,?,?)", rows)
    c.executemany("INSERT INTO l VALUES (?,?,?,?,?,?,?)", lines)
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    yield pipeline.understand(e, db_connector.introspect_schema(e))["crosscol"]
    db_connector.dispose_engine(e)


def test_single_and_composite_keys(km):
    assert ["a"] in [k["value"] for k in km["h"]["keys"]]
    assert ["x", "y"] in [sorted(k["value"]) for k in km["l"]["keys"]]


def test_functional_dependency_code_to_label(km):
    assert ("g", "gl") in {(f["lhs"], f["rhs"]) for f in km["h"]["functional_dependencies"]}


def test_date_order_and_status_link(km):
    o = [d for d in km["h"]["date_order"] if {d["first"], d["second"]} == {"d1", "d2"}][0]
    assert o["first"] == "d1" and o["in_order"] == o["rows_compared"]
    link = [x for x in km["h"]["category_date_links"] if x["date"] == "d2"][0]
    assert link["filled_for"] == ["DONE", "SHIPPED"] and link["empty_for"] == ["CANCELLED", "OPEN"]


def test_sequence_and_derived(km):
    assert {"column": "y", "within": "x"}.items() <= km["l"]["sequences"][0].items()
    forms = {d["value"] for d in km["l"]["derived"]}
    assert "tot = q * pr" in forms or "tot = pr * q" in forms
    assert any(f.startswith("net = ") and "(1 - ds)" in f for f in forms)
