"""Date-role selection from data evidence (core/planning/date_roles.py + date_scope.resolve_role with an engine).
Local-integration tests on small synthetic SQLite databases (real SQLite). Benchmark: internal research notes (not published)"""
import datetime as dt
import random
import sqlite3

import pytest

from core import db_connector
from core.planning import date_roles, date_scope as ds
from core.rag import profiler


def _db(path, names):
    rnd = random.Random(5)
    c = sqlite3.connect(path)
    c.execute(f'CREATE TABLE ord (id INTEGER PRIMARY KEY, "{names["status"]}" TEXT, "{names["placed"]}" DATETIME, '
              f'"{names["shipped"]}" DATETIME, "{names["delivered"]}" DATETIME, "{names["updated"]}" DATETIME)')
    t0 = dt.datetime(2024, 1, 1)
    rows = []
    for i in range(1, 401):
        p = t0 + dt.timedelta(days=rnd.randint(0, 500), hours=rnd.randint(0, 23))
        st = rnd.choice(["NEW", "SHIPPED", "DELIVERED", "DELIVERED"])
        s = p + dt.timedelta(days=2) if st in ("SHIPPED", "DELIVERED") else None
        d = s + dt.timedelta(days=3) if st == "DELIVERED" else None
        u = max(x for x in (p, s, d) if x) + dt.timedelta(hours=5)
        f = lambda x: x and x.strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        rows.append((i, st, f(p), f(s), f(d), f(u)))
    c.executemany("INSERT INTO ord VALUES (?, ?, ?, ?, ?, ?)", rows)
    c.commit()
    c.close()


def _ctx(path):
    date_roles.clear_cache()
    e = db_connector.connect("sqlite", sqlite_path=str(path))
    s = db_connector.introspect_schema(e)
    prof = {t: profiler.profile_table(e, t, s.tables[t])["columns"] for t in s.tables}
    return e, s, prof


def _pick(e, s, prof, q):
    cands = ds.role_candidates(s, prof, "ord")
    r = ds.resolve_role("ord", cands, q, ds.DateEvidence(question=q, profiles=prof), engine=e, schema=s)
    return r


OPAQUE = {"status": "c7", "placed": "d4", "shipped": "d1", "delivered": "d3", "updated": "d2"}
MISLEADING = {"status": "status", "placed": "delivered_at", "shipped": "updated_at", "delivered": "placed_at", "updated": "shipped_at"}


@pytest.mark.parametrize("q,expected", [("How many orders were delivered in May 2024?", "d3"),
                                        ("How many orders were shipped in May 2024?", "d1"),
                                        ("How many orders were created in May 2024?", "d4"),
                                        ("How many orders were updated in May 2024?", "d2")])
def test_opaque_names_are_resolved_from_status_links_and_temporal_order(tmp_path, q, expected):
    _db(tmp_path / "o.db", OPAQUE)
    e, s, prof = _ctx(tmp_path / "o.db")
    r = _pick(e, s, prof, q)
    assert r["status"] == "resolved" and r["column"] == expected and r["evidence"].startswith("data evidence")


def test_no_event_word_with_several_dates_asks(tmp_path):
    _db(tmp_path / "o.db", OPAQUE)
    e, s, prof = _ctx(tmp_path / "o.db")
    assert _pick(e, s, prof, "How many orders were there in May 2024?")["status"] == "unresolved"


def test_a_status_link_outweighs_a_misleading_name_and_says_so(tmp_path):
    _db(tmp_path / "m.db", MISLEADING)
    e, s, prof = _ctx(tmp_path / "m.db")
    r = _pick(e, s, prof, "How many orders were delivered in May 2024?")
    assert r["column"] == "placed_at" and "suggests otherwise" in r["evidence"]       # placed_at really holds deliveries


def test_order_evidence_never_silently_overrides_a_contradicting_name(tmp_path):
    _db(tmp_path / "m.db", MISLEADING)
    e, s, prof = _ctx(tmp_path / "m.db")
    r = _pick(e, s, prof, "How many orders were created in May 2024?")
    assert r["status"] == "unresolved" and "disagree" in r["evidence"]


def test_without_an_engine_behaviour_is_the_previous_one(tmp_path):
    _db(tmp_path / "o.db", OPAQUE)
    e, s, prof = _ctx(tmp_path / "o.db")
    cands = ds.role_candidates(s, prof, "ord")
    q = "How many orders were delivered in May 2024?"
    assert ds.resolve_role("ord", cands, q, ds.DateEvidence(question=q, profiles=prof))["status"] == "unresolved"


def test_vocabulary_is_generic_and_states_are_not_events():
    assert date_roles.question_classes("orders placed and paid") == ["creation", "payment"]
    assert date_roles.question_classes("how many open tickets and active members") == []
    assert date_roles.value_classes("DELIVERED") == {"delivery"} and date_roles.value_classes("NEW") == set()


def test_non_iso_text_dates_are_role_candidates(tmp_path):
    p = tmp_path / "t.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE ord (id INTEGER PRIMARY KEY, paid TEXT)")
    c.executemany("INSERT INTO ord VALUES (?, ?)", [(i, f"{(i % 28) + 1:02d}/03/2025") for i in range(1, 60)])
    c.commit()
    c.close()
    e, s, prof = _ctx(p)
    assert "paid" in ds.role_candidates(s, prof, "ord")
    assert ("ord", "paid") not in ds.date_columns(s, prof)      # still excluded from window reading (not ISO-comparable)
