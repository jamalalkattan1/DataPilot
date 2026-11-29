"""Root Cause A re-work (P1-P8, 2026-11-16): the decision rule 'accept only when the data rules out a coincidence', alternate keys,
composite and self-reference tests, bounded profiling, merge rules and join paths at question time.
All databases are built in the tests; no evaluation database is used."""
import datetime as dt
import random
import sqlite3

import pytest
from sqlalchemy import create_engine

from config import Config
from core import db_connector
from core.discovery import relationships_engine as R, service, stats as st

D0 = dt.date(2021, 1, 1)


def _db(tmp_path, name, ddl_rows):
    p = tmp_path / f"{name}.db"
    con = sqlite3.connect(p)
    for ddl, rows in ddl_rows:
        con.execute(ddl)
        if rows:
            con.executemany(f"INSERT INTO {ddl.split()[2]} VALUES ({', '.join('?' * len(rows[0]))})", rows)
    con.commit()
    con.close()
    eng = create_engine(f"sqlite:///{p.as_posix()}")
    return eng, db_connector.introspect_schema(eng)


def _by(recs, t, c):
    return [r for r in recs if r["child_table"] == t and r["child_column"] == c and not r.get("child_columns")]


# ------------------------------------------------------------------ P1: containment alone is not a relationship
def test_measure_with_the_same_statistics_as_a_reference_is_not_established(tmp_path):
    rnd = random.Random(1)
    stations = [(i, f"s{i}") for i in range(1, 61)]                        # dense ids 1..60
    trips = [(i, rnd.randint(1, 60), rnd.randint(1, 60)) for i in range(1, 4001)]   # c2: a reference, c3: a score 1..60
    eng, schema = _db(tmp_path, "m", [("CREATE TABLE t1 (c1 INTEGER PRIMARY KEY, c2 TEXT)", stations),
                                      ("CREATE TABLE t2 (c1 INTEGER PRIMARY KEY, c2 INTEGER, c3 INTEGER)", trips)])
    recs = R.discover(eng, schema)
    # neither can be told from the other by the data: both 'unestablished' (or ambiguous), never a join path
    for c in ("c2", "c3"):
        assert all(r["engine_class"] in ("unestablished", "ambiguous") for r in _by(recs, "t2", c))


def test_specific_containment_establishes_without_names(tmp_path):
    rnd = random.Random(2)
    ids = sorted(rnd.sample(range(400_000, 900_000), 300))                 # sparse, offset keys
    eng, schema = _db(tmp_path, "s", [("CREATE TABLE t1 (c1 INTEGER PRIMARY KEY, c2 TEXT)", [(k, "x") for k in ids]),
                                      ("CREATE TABLE t2 (c1 INTEGER PRIMARY KEY, c2 INTEGER)",
                                       [(i, rnd.choice(ids)) for i in range(1, 3001)])])
    r = _by(R.discover(eng, schema), "t2", "c2")
    assert len(r) == 1 and r[0]["engine_class"] == "confirmed" and "specific containment" in r[0]["engine_evidence"]["sources"]


def test_skewed_reference_with_specific_containment_is_not_vetoed_by_its_distribution(tmp_path):
    rnd = random.Random(3)
    ids = sorted(rnd.sample(range(10_000, 2_000_000), 2000))
    recent = ids[-150:]                                                    # usage concentrated on the newest keys
    eng, schema = _db(tmp_path, "k", [("CREATE TABLE post (pid INTEGER PRIMARY KEY, t TEXT)", [(k, "x") for k in ids]),
                                      ("CREATE TABLE vote (vid INTEGER PRIMARY KEY, x INTEGER)",
                                       [(i, rnd.choice(recent)) for i in range(1, 3001)])])
    r = _by(R.discover(eng, schema), "vote", "x")
    assert r and r[0]["engine_class"] == "confirmed"


def test_values_in_a_narrow_part_of_a_dense_range_are_rejected(tmp_path):
    eng, schema = _db(tmp_path, "n", [("CREATE TABLE p (k INTEGER PRIMARY KEY)", [(i,) for i in range(1, 2001)]),
                                      ("CREATE TABLE c (id TEXT PRIMARY KEY, y INTEGER)", [(f"r{i}", (i % 11) + 1) for i in range(1, 900)])])
    r = [x for x in _by(R.discover(eng, schema), "c", "y") if x["parent_table"] == "p"]
    assert r and r[0]["engine_class"] == "rejected"


def test_temporal_order_from_the_oldest_parents_is_not_evidence(tmp_path):
    # a small measure points to the first (oldest) customers: their dates always precede - the permutation baseline sees that
    rnd = random.Random(4)
    cust = [(i, (D0 + dt.timedelta(days=i)).isoformat()) for i in range(1, 401)]
    orders = []
    for i in range(1, 3001):
        c = rnd.randint(1, 400)
        orders.append((i, c, rnd.randint(1, 30), (D0 + dt.timedelta(days=c + rnd.randint(0, 200))).isoformat()))
    eng, schema = _db(tmp_path, "tp", [("CREATE TABLE t1 (c1 INTEGER PRIMARY KEY, c2 TEXT)", cust),
                                       ("CREATE TABLE t2 (c1 INTEGER PRIMARY KEY, c2 INTEGER, c3 INTEGER, c4 TEXT)", orders)])
    recs = R.discover(eng, schema)
    ref = [r for r in _by(recs, "t2", "c2") if r["parent_table"] == "t1"]
    assert ref and ref[0]["engine_class"] == "confirmed" and "temporal order" in ref[0]["engine_evidence"]["sources"]
    assert not any("temporal order" in r["engine_evidence"]["sources"] for r in _by(recs, "t2", "c3"))
    assert all(r["engine_class"] not in ("confirmed", "probable") for r in _by(recs, "t2", "c3"))


def test_orphan_gap_under_specific_containment_is_probable_not_lost(tmp_path):
    rnd = random.Random(5)
    ids = sorted(rnd.sample(range(500_000, 600_000), 400))
    used = ids[:200]
    orphans = [700_000 + i for i in range(12)]                            # 12 of 212 distinct values (5.7 %) without a parent
    eng, schema = _db(tmp_path, "o", [("CREATE TABLE p (k INTEGER PRIMARY KEY)", [(k,) for k in ids]),
                                      ("CREATE TABLE c (id INTEGER PRIMARY KEY, r INTEGER)",
                                       [(i, rnd.choice(used + orphans)) for i in range(1, 2001)])])
    r = _by(R.discover(eng, schema), "c", "r")
    assert r and r[0]["engine_class"] == "probable" and r[0]["parent_table"] == "p"


# ------------------------------------------------------------------ P3: alternate keys
def test_reference_to_an_alternate_key_is_found_and_preferred_to_a_dense_surrogate(tmp_path):
    rnd = random.Random(6)
    ext = rnd.sample(range(100_000, 999_999), 800)
    player = [(i + 1, ext[i], f"n{i}") for i in range(800)]              # surrogate id 1..800, external number unique
    attrs = [(i, rnd.randint(1, 800)) for i in range(1, 200_001 // 100)]   # an unrelated table with dense ids
    match = [(i, ext[rnd.randrange(800)], ext[rnd.randrange(800)]) for i in range(1, 2001)]
    eng, schema = _db(tmp_path, "alt", [("CREATE TABLE player (id INTEGER PRIMARY KEY, api_id INTEGER, nm TEXT)", player),
                                        ("CREATE TABLE attrs (id INTEGER PRIMARY KEY, x INTEGER)", attrs),
                                        ("CREATE TABLE m (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER)", match)])
    recs = R.discover(eng, schema)
    for c in ("a", "b"):
        r = [x for x in _by(recs, "m", c) if x["engine_class"] in ("confirmed", "probable")]
        assert r and (r[0]["parent_table"], r[0]["parent_column"]) == ("player", "api_id")


def test_copy_of_the_primary_key_is_not_a_second_key(tmp_path):
    eng, schema = _db(tmp_path, "cp", [("CREATE TABLE e (id INTEGER PRIMARY KEY, copy INTEGER)", [(i, i) for i in range(1, 300)])])
    keys = R._keys(eng, schema, st.all_stats(eng, schema))
    assert keys["e"]["single"] == ["id"]


# ------------------------------------------------------------------ P4: composites
def _rooms(tmp_path, name, varying):
    rnd = random.Random(7)
    hotels = [(h, f"h{h}") for h in range(1, 26)]
    rooms, res = [], []
    for h in range(1, 26):
        n = rnd.randint(20, 60) if varying else 40
        for r in range(1, n + 1):
            rooms.append((h, r, rnd.randint(1, 20)))
    for i in range(1, 3001):
        h, r, _c = rnd.choice(rooms)
        res.append((i, h, r))
    return _db(tmp_path, name, [("CREATE TABLE hotel (hid INTEGER PRIMARY KEY, nm TEXT)", hotels),
                                ("CREATE TABLE room (h INTEGER, r INTEGER, cap INTEGER, PRIMARY KEY (h, r))", rooms),
                                ("CREATE TABLE res (id INTEGER PRIMARY KEY, x INTEGER, y INTEGER)", res)])


def test_composite_through_the_keys_own_columns_is_never_built(tmp_path):
    eng, schema = _rooms(tmp_path, "r1", True)
    recs = R.discover(eng, schema)
    assert not [r for r in recs if r.get("child_columns") and r["child_table"] == "room"]
    # the key's own first column is still tested as a single-column reference (it is not consumed by a false composite)
    assert _by(recs, "room", "h")


def test_pair_containment_inside_fixed_size_line_numbers_is_not_specific(tmp_path):
    eng, schema = _rooms(tmp_path, "r2", False)          # every hotel has rooms 1..40: any small pair fits
    comp = [r for r in R.discover(eng, schema) if r.get("child_columns") and r["child_table"] == "res"]
    assert comp and all(r["engine_class"] == "unestablished" for r in comp)


def test_pair_containment_with_varying_group_sizes_is_specific(tmp_path):
    eng, schema = _rooms(tmp_path, "r3", True)           # 20..60 rooms per hotel: pairs beyond a hotel's rooms would not fit
    comp = [r for r in R.discover(eng, schema) if r.get("child_columns") and r["child_table"] == "res"]
    assert comp and comp[0]["engine_class"] == "confirmed" and "specific pair containment" in comp[0]["engine_evidence"]["sources"]
    assert not _by(R.discover(eng, schema), "res", "y")  # the composite owns its second column


def test_pair_specificity_helper():
    grid = {(a, b) for a in range(1, 11) for b in range(1, 6)}
    assert R._pair_specificity({(a, b) for a in range(1, 11) for b in range(1, 4)}, grid) == 0.0
    sparse = {(a, b) for a in range(1, 11) for b in range(10, 500, 37)}
    assert R._pair_specificity({(a, b) for a, b in sparse if b < 200}, sparse) < -6


# ------------------------------------------------------------------ P5: self-references
def test_hierarchy_is_established_small_attribute_and_peer_link_are_not(tmp_path):
    rnd = random.Random(8)
    rows = []
    for i in range(1, 401):
        mgr = None if i <= 3 or rnd.random() < 0.05 else rnd.randint(max(1, i - 30), i - 1)
        rows.append((i, mgr, rnd.randint(1, 11), rnd.randint(1, 400) if rnd.random() < 0.6 else None))
    eng, schema = _db(tmp_path, "h", [("CREATE TABLE d (id INTEGER PRIMARY KEY, up INTEGER, size INTEGER, peer INTEGER)", rows)])
    recs = R.discover(eng, schema)
    # (Problem 1, 2026-11-17) hierarchy structure only supports; the self-reference NAME establishes 'up' (names are used unless
    # the database's data-proven references carry names that say nothing - here there are none to compare with: 'unverified')
    up = _by(recs, "d", "up")[0]
    assert up["engine_class"] == "confirmed" and "name agreement" in up["engine_evidence"]["sources"]
    assert "hierarchy structure" not in up["engine_evidence"]["sources"]
    for c in ("size", "peer"):
        assert all(r["engine_class"] not in ("confirmed", "probable") for r in _by(recs, "d", c))


def test_self_reference_name_words_do_not_waive_the_data():
    # 'up' in a column name is no longer an exemption from the data tests (buildUpPlaySpeed-style measures)
    import inspect
    src = inspect.getsource(R._evidence)
    assert "_self_ref_name" not in src and "named_self" not in src


# ------------------------------------------------------------------ P6 / P7: profiling and line numbers
def test_long_free_text_is_reported_not_counted(tmp_path):
    rows = [(i, "lorem ipsum dolor sit amet " * 4 + str(i), f"C{i:05d}") for i in range(1, 501)]
    eng, schema = _db(tmp_path, "lt", [("CREATE TABLE n (id INTEGER PRIMARY KEY, body TEXT, code TEXT)", rows)])
    report = {}
    s = st.all_stats(eng, schema, report)["n"]
    assert s["columns"]["body"]["long_text"] and s["columns"]["body"]["distinct"] == -1 and not s["columns"]["body"]["unique"]
    assert s["columns"]["code"]["unique"] and s["columns"]["id"]["distinct"] == 500
    assert any(x["column"] == "body" for x in report["columns_not_evaluated"])


def test_complete_association_grid_is_not_a_line_number(tmp_path):
    hero = [(i, f"h{i}") for i in range(1, 201)]
    attr = [(i, f"a{i}") for i in range(1, 7)]
    grid = [(h, a, (h * a) % 100) for h in range(1, 201) for a in range(1, 7)]      # every hero has all 6 attributes
    eng, schema = _db(tmp_path, "g", [("CREATE TABLE hero (id INTEGER PRIMARY KEY, nm TEXT)", hero),
                                      ("CREATE TABLE attribute (id INTEGER PRIMARY KEY, nm TEXT)", attr),
                                      ("CREATE TABLE hero_attribute (hero_id INTEGER, attribute_id INTEGER, v INTEGER)", grid)])
    s = st.all_stats(eng, schema)
    assert "attribute_id" not in R._line_numbers(eng, "hero_attribute", s["hero_attribute"])
    assert _by(R.discover(eng, schema), "hero_attribute", "attribute_id")      # evaluated, not skipped


def test_varying_line_numbers_are_detected_in_one_statement_per_group_column(tmp_path):
    rnd = random.Random(9)
    lines = [(o, ln, rnd.randint(1, 9)) for o in range(1, 301) for ln in range(1, rnd.randint(1, 6) + 1)]
    eng, schema = _db(tmp_path, "ln", [("CREATE TABLE ol (o INTEGER, ln INTEGER, q INTEGER)", lines)])
    s = st.all_stats(eng, schema)
    assert R._line_numbers(eng, "ol", s["ol"]) == {"ln"}


# ------------------------------------------------------------------ P8: merge rules
def _legacy(**kw):
    r = {"kind": "inferred", "child_table": "c", "child_column": "a", "parent_table": "p", "parent_column": "k", "confidence": 0.9,
         "containment": 1.0, "evidence": ["name evidence: identical column name"], "tier": "strong", "provenance": {"mode": "reference"}}
    r.update(kw)
    return r


def test_probable_engine_reading_never_displaces_a_strong_existing_record():
    eng_rec = {"kind": "inferred", "child_table": "c", "child_column": "a", "parent_table": "q", "parent_column": "k",
               "confidence": 0.6, "containment": 1.0, "evidence": [], "engine_class": "probable", "provenance": {"mode": "reference"}}
    out = service.merge([_legacy()], [eng_rec])
    assert [(r["parent_table"], r["tier"]) for r in out if r["kind"] == "inferred"] == [("p", "strong")]


def test_unestablished_engine_reading_keeps_the_existing_record_with_the_doubt_stated():
    eng_rec = {"kind": "inferred", "child_table": "c", "child_column": "a", "parent_table": "p", "parent_column": "k",
               "confidence": 0.3, "containment": 1.0, "evidence": [], "engine_class": "unestablished", "ambiguous": True}
    out = service.merge([_legacy()], [eng_rec])
    kept = [r for r in out if r["kind"] == "inferred"]
    assert len(kept) == 1 and kept[0]["parent_table"] == "p" and any("does not establish" in x for x in kept[0]["risks"])


def test_confirmed_engine_reading_replaces_the_existing_record():
    eng_rec = {"kind": "inferred", "child_table": "c", "child_column": "a", "parent_table": "q", "parent_column": "k",
               "confidence": 0.9, "containment": 1.0, "evidence": [], "engine_class": "confirmed", "provenance": {"mode": "reference"}}
    out = service.merge([_legacy(tier="weak")], [eng_rec])
    assert [(r["parent_table"], r["tier"]) for r in out if r["kind"] == "inferred"] == [("q", "strong")]


# ------------------------------------------------------------------ P2: join paths at question time
def _schema(tables):
    class S:
        pass
    s = S()
    s.tables = tables
    return s


def test_only_established_relationships_are_join_paths(monkeypatch):
    from core.rag import retriever
    monkeypatch.setattr(Config, "JOIN_PATHS_STRONG_ONLY", True)
    cols = lambda *n: {"columns": [{"name": x} for x in n], "foreign_keys": []}  # noqa: E731
    schema = _schema({"a": cols("id", "b_ref"), "b": cols("id"), "c": cols("id", "b_ref")})
    weak = {"kind": "inferred", "child_table": "a", "child_column": "b_ref", "parent_table": "b", "parent_column": "id",
            "confidence": 0.6, "tier": "weak"}
    strong = dict(weak, child_table="c", tier="strong", confidence=0.9)
    g = retriever.Graph(schema, [weak, strong])
    assert frozenset(("c", "b")) in g.rel_by_pair and frozenset(("a", "b")) not in g.rel_by_pair
    assert g.hypotheses == [weak]
    assert retriever._rel_text(weak).startswith("HYPOTHESIS")
    monkeypatch.setattr(Config, "JOIN_PATHS_STRONG_ONLY", False)       # previous behaviour
    g = retriever.Graph(schema, [weak, strong])
    assert frozenset(("a", "b")) in g.rel_by_pair and not g.hypotheses


def test_join_on_a_hypothesis_is_reported(monkeypatch):
    from core import text_to_sql as T2
    monkeypatch.setattr(Config, "JOIN_PATHS_STRONG_ONLY", True)
    weak = {"kind": "inferred", "child_table": "a", "child_column": "b_ref", "parent_table": "b", "parent_column": "id",
            "confidence": 0.6, "tier": "weak", "financial_use_allowed": False}
    joins = [{"left_table": "a", "left_column": "b_ref", "right_table": "b", "right_column": "id"}]
    warnings, hyp = [], []
    unapproved = T2._check_joins(None, _schema({}), joins, [weak], warnings, hyp)
    assert hyp == ["a.b_ref = b.id"] and unapproved == ["a.b_ref = b.id"] and "not established" in warnings[0]


def test_flag_default_on_for_join_paths():
    import config as cfg
    assert 'JOIN_PATHS_STRONG_ONLY = _env_bool("JOIN_PATHS_STRONG_ONLY", True)' in open(cfg.__file__, encoding="utf-8").read()


@pytest.mark.parametrize("flag", [True, False])
def test_declared_and_human_confirmed_are_always_join_paths(monkeypatch, flag):
    from core.rag import retriever
    monkeypatch.setattr(Config, "JOIN_PATHS_STRONG_ONLY", flag)
    assert retriever.is_join_path({"kind": "verified"})
    assert retriever.is_join_path({"kind": "inferred", "human_confirmed": True, "tier": "human_confirmed"})
    assert not retriever.is_join_path({"kind": "inferred", "ambiguous": True, "tier": "strong"})
