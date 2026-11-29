"""Date roles from row-wise lifecycle order (core/planning/date_roles.py), with opaque column names only (messy2, 2026-11-14).
created (always, earliest) <= shipped (always, intermediate) <= delivered (only some rows: the outcome); due = created + 30."""
import random
import sqlite3

import pytest

from config import Config
from core import db_connector
from core.planning import date_roles, date_scope
from core.rag import profiler


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    p = tmp_path_factory.mktemp("dl") / "d.db"
    r = random.Random(7)
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE x1 (id INTEGER PRIMARY KEY, dt1 TEXT, dt2 TEXT, dt3 TEXT);"
                    "CREATE TABLE x2 (id INTEGER PRIMARY KEY, created TEXT, paid_dt TEXT, amt REAL);")
    import datetime as dt
    rows, inv = [], []
    for i in range(1, 801):
        a = dt.date(2024, 1, 1) + dt.timedelta(days=r.randint(0, 300))
        b = a + dt.timedelta(days=r.randint(0, 5))
        d = (b + dt.timedelta(days=r.randint(1, 9))).isoformat() if r.random() < 0.7 else None
        rows.append((i, a.isoformat(), b.isoformat(), d))
        inv.append((i, a.isoformat(), (a + dt.timedelta(days=30)).isoformat(), 10.0))
    c.executemany("INSERT INTO x1 VALUES (?,?,?,?)", rows)
    c.executemany("INSERT INTO x2 VALUES (?,?,?,?)", inv)
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    s = db_connector.introspect_schema(e)
    prof = {t: profiler.profile_table(e, t, s.tables[t], sample_rows=Config.INDEX_SAMPLE_ROWS)["columns"] for t in s.tables}
    date_roles.clear_cache()
    yield e, s, prof
    db_connector.dispose_engine(e)


def _pick(env, table, question):
    e, s, prof = env
    ev = date_scope.DateEvidence(question=question, as_of="2025-06-30")
    ev.profiles = prof
    cands = [c for (t, c) in date_scope.date_columns(s, prof) if t == table]
    return date_scope.resolve_role(table, cands, question, ev, engine=e, schema=s)


@pytest.mark.parametrize("q,col", [("How many were created in 2024?", "dt1"), ("How many were shipped in 2024?", "dt2"),
                                   ("How many were delivered in 2024?", "dt3")])
def test_opaque_lifecycle_dates_are_resolved_from_the_data(env, q, col):
    got = _pick(env, "x1", q)
    assert got["status"] == "resolved" and got["column"] == col, got


def test_a_fixed_offset_date_is_the_due_date_and_its_misleading_name_is_not_trusted(env):
    due = _pick(env, "x2", "How many invoices were due in March 2024?")
    assert due["status"] == "resolved" and due["column"] == "paid_dt", due
    paid = _pick(env, "x2", "How many invoices were paid in March 2024?")
    assert paid["column"] != "paid_dt", paid        # named 'paid' but the data shows a scheduled date: not a payment date
