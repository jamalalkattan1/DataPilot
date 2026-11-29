"""Stage 2 - data profiling: representative (spread) sample, exact counts, distributions, duplicates."""
import sqlite3

import pytest

from core import db_connector
from core.understanding import profiling, structure
from core.understanding.common import Reader


@pytest.fixture
def prof(tmp_path):
    p = tmp_path / "p.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, st TEXT, n INTEGER, opt TEXT)")
    rows = []
    for i in range(1, 6001):
        st = "OLD" if i <= 3000 else ["NEW", "LATE", "LOST"][i % 3]        # time-ordered: the first rows show only OLD
        rows.append((i, st, i % 7, None if i % 4 else "x"))
    c.executemany("INSERT INTO t VALUES (?,?,?,?)", rows)
    c.executemany("INSERT INTO t (st, n, opt) VALUES (?,?,?)", [("OLD", 1, None)] * 0)
    c.execute("CREATE TABLE d (a INTEGER, b TEXT)")
    c.executemany("INSERT INTO d VALUES (?,?)", [(1, "x"), (1, "x"), (2, "y"), (3, "z")])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    s = db_connector.introspect_schema(e)
    r = Reader(e)
    yield profiling.profile(e, s, structure.discover(e, s, r), r)
    db_connector.dispose_engine(e)


def test_the_sample_is_spread_over_the_table_not_its_first_rows(prof):
    vals = {v[0] for v in prof["t"]["columns"]["st"]["top_values"]}
    assert {"OLD", "NEW", "LATE", "LOST"} <= vals


def test_exact_counts_complement_the_sample(prof):
    ex = prof["t"]["columns"]["st"]["exact"]
    assert ex["distinct"] == 4 and ex["non_null"] == 6000 and not ex["unique"]
    assert prof["t"]["columns"]["id"]["exact"]["complete_and_unique"]
    assert prof["t"]["columns"]["opt"]["exact"]["null_fraction"] == 0.75


def test_duplicates_and_distributions(prof):
    assert prof["d"]["duplicate_row_fraction"] == 0.25
    q = prof["t"]["columns"]["n"]["distribution"]["quantiles"]
    assert q["p05"] <= q["p50"] <= q["p95"]
