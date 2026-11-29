"""5.8 value sketches (core/rag/profiler.py, VALUE_SKETCHES; off by default): exact bounded categorical domains for tables larger than
the row sample. Research: internal research notes (not published)"""
import sqlite3

import pytest

from config import Config
from core import db_connector
from core.rag import profiler


@pytest.fixture(scope="module")
def ordered(tmp_path_factory):
    p = tmp_path_factory.mktemp("vs") / "o.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, status TEXT, code INTEGER, note TEXT, email TEXT, ratio REAL)")
    rows = []
    for i in range(3000):
        st = "OPEN" if i < 1000 else ["OPEN", "CLOSED", "ESCALATED"][i % 3]
        rows.append((i, st, (i % 2) if i < 1000 else (i % 4), f"free text {i}", f"u{i}@example.com", i / 7))
    rows.append((5000, "REFUNDED", 1, "x", "z@example.com", 0.5))
    c.executemany("INSERT INTO t VALUES (?,?,?,?,?,?)", rows)
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    s = db_connector.introspect_schema(e)
    info = {**s.tables["t"], "row_count": 3001}
    return e, info


def _vals(p):
    return {v[0] for v in p.get("top_values") or []}


def test_off_is_the_first_n_sample(ordered):
    e, info = ordered
    off = profiler.profile_table(e, "t", info, sample_rows=500)
    assert _vals(off["columns"]["status"]) == {"OPEN"} and "domain_exact" not in off["columns"]["status"]
    assert "sketched_columns" not in off


def test_sketch_gives_the_exact_domain_and_frequencies(ordered):
    e, info = ordered
    on = profiler.profile_table(e, "t", info, sample_rows=500, sketches=True)
    st = on["columns"]["status"]
    assert st["domain_exact"] is True and st["distinct_exact"] == 4
    assert dict(map(tuple, st["top_values"])) == {"OPEN": 1666, "CLOSED": 667, "ESCALATED": 667, "REFUNDED": 1}
    assert _vals(on["columns"]["code"]) == {0, 1, 2, 3}


def test_non_categorical_and_sensitive_columns_are_never_sketched(ordered):
    e, info = ordered
    on = profiler.profile_table(e, "t", info, sample_rows=500, sketches=True)
    for col in ("note", "email", "ratio", "id"):
        assert "domain_exact" not in on["columns"][col], col
    assert on["columns"]["email"].get("sensitive") and not on["columns"]["email"].get("top_values")


def test_cost_gate_and_small_tables(ordered):
    e, info = ordered
    assert "sketched_columns" not in profiler.profile_table(e, "t", info, sample_rows=500, sketches=True, sketch_max_rows=1000)
    assert "sketched_columns" not in profiler.profile_table(e, "t", info, sample_rows=5000, sketches=True)   # sampled all rows
    assert profiler.profile_table(e, "t", info, sample_rows=500, sketches=True, sketch_max_columns=1)["sketched_columns"] == 1


def test_values_are_not_collected_when_value_sampling_is_off(ordered):
    e, info = ordered
    on = profiler.profile_table(e, "t", info, sample_rows=500, sketches=True, collect_values=False)
    assert on["columns"]["status"]["domain_exact"] is True and not on["columns"]["status"].get("top_values")


def test_a_domain_larger_than_the_bound_keeps_the_sample(tmp_path):
    p = tmp_path / "w.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE w (id INTEGER PRIMARY KEY, grp TEXT)")
    c.executemany("INSERT INTO w VALUES (?,?)", [(i, "A" if i < 600 else f"G{i % 40}") for i in range(2000)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    info = {**db_connector.introspect_schema(e).tables["w"], "row_count": 2000}
    on = profiler.profile_table(e, "w", info, sample_rows=500, sketches=True)
    off = profiler.profile_table(e, "w", info, sample_rows=500)
    assert on["columns"]["grp"]["domain_exact"] is False and on["columns"]["grp"].get("top_values") == off["columns"]["grp"].get("top_values")


def test_the_flag_is_off_by_default():
    import os
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.py"), encoding="utf-8").read()
    assert 'VALUE_SKETCHES = _env_bool("VALUE_SKETCHES", False)' in src
    assert isinstance(Config.VALUE_SKETCH_MAX_ROWS, int) and isinstance(Config.VALUE_SKETCH_MAX_COLUMNS, int)
