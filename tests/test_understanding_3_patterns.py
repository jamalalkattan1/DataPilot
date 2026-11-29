"""Stage 3 - data pattern discovery: value shapes and types from values only (opaque column names), dirty data, variants."""
import sqlite3

import pytest

from core import db_connector
from core.understanding import pipeline
from core.understanding.patterns import column_patterns, shape


@pytest.fixture
def km(tmp_path):
    p = tmp_path / "p.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t1 (c1 INTEGER PRIMARY KEY, c2 TEXT, c3 TEXT, c4 TEXT, c5 REAL, c6 TEXT, c7 TEXT, c8 INTEGER, c9 TEXT)")
    rows = []
    for i in range(1, 801):
        c3 = f"2024-{1 + i % 12:02d}-{1 + i % 28:02d}" if i % 5 else f"{1 + i % 28:02d}/{1 + i % 12:02d}/2024"   # 20% d/m/Y
        c4 = ["Retail", "retail", "RETAIL ", "Wholesale", "Online"][i % 5]
        c6 = None if i % 9 == 0 else ("N/A" if i % 31 == 0 else f"C{i:06d}")
        rows.append((i, f"u{i}@ex{i % 7}.com", c3, c4, round(10 + i * 1.37, 2), c6, ["Y", "N"][i % 2], 2015 + i % 9, f"  pad{i}" if i % 50 == 0 else f"x{i}"))
    c.executemany("INSERT INTO t1 VALUES (?,?,?,?,?,?,?,?,?)", rows)
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    yield pipeline.understand(e, db_connector.introspect_schema(e))
    db_connector.dispose_engine(e)


def vt(km, col):
    return km["patterns"]["t1"][col]["value_type"]["value"]


def test_value_types_come_from_values_not_names(km):
    assert vt(km, "c2") == "email" and vt(km, "c3") == "date" and vt(km, "c4") == "category"
    assert vt(km, "c5") == "amount" and vt(km, "c6") == "code" and vt(km, "c7") == "boolean" and vt(km, "c8") == "year"


def test_dirty_data_is_reported(km):
    p3, p4, p6 = (km["patterns"]["t1"][c] for c in ("c3", "c4", "c6"))
    assert any("inconsistent formats" in i for i in p3["issues"])
    assert "retail" in p4["category_variants"] and len(p4["category_variants"]["retail"]) == 3
    assert "N/A" in p6["sentinels"]
    assert any("whitespace" in i for i in km["patterns"]["t1"]["c9"]["issues"])


def test_sensitive_columns_keep_no_values():
    r = column_patterns(["a@b.com", "c@d.org"] * 10, {"sensitive": True})
    assert "examples" not in r and r["value_type"]["value"] == "email"


def test_shapes():
    assert shape("2024-01-31T10:00:00Z") == "iso_datetime" and shape("SKU-0042") == "prefixed_code"
    assert shape("+48 600 100 200") == "phone" and shape("12.5%") == "percentage" and shape("$1,200.50") == "currency_amount"
