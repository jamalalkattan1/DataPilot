"""Problem 1, Round 5 (G1-G8, 2026-11-17): keys of one entity, wide keys, digit text, role-qualified names, one-value columns,
calibration bounds, strict abbreviations, polymorphic test on dense keys. Databases are built in the tests."""
import random
import sqlite3

from sqlalchemy import create_engine

from core import db_connector
from core.discovery import relationships_engine as R, stats as st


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


# G7
def test_abbreviation_is_strict():
    assert not R._abbrev("origin", "original")          # a long plain prefix is another word
    assert R._abbrev("orig", "original") and R._abbrev("mngr", "manager") and R._abbrev("prnt", "parent")
    assert R._abbrev("lnkd", "linked") and R._abbrev("accnt", "account") and R._abbrev("rf", "ref")
    assert not R._abbrev("mona", "manager") and not R._abbrev("x", "xylophone")
    assert not R._self_reference_name("flight", "origin_ref")


# G4
def test_role_qualified_names():
    for col, table in (("eye_colour_id", "colour"), ("preferred_genre", "genre"), ("winning_aircraft", "aircraft"),
                       ("home_team_ref", "team")):
        assert R._role_qualified(col, table), (col, table)
    for col, table in (("order_count", "order"), ("team_size", "team"), ("customer_age", "customer")):
        assert not R._role_qualified(col, table), (col, table)


# G6
def _pend(n_est, n_named):
    out = []
    for i in range(n_est):
        e = {"pos": ["specific containment"] + (["name agreement"] if i < n_named else []), "neg": [], "score": 1.0,
             "_pv": {1, 2}, "name": (0.8 if i < n_named else 0.0, "x")}
        out.append(("t", "attr_1" if i >= n_named else f"thing_{i}_ref", {}, [e]))
    return out


def test_calibration_uses_bounds_not_ratios():
    assert R._name_calibration(_pend(9, 0))["state"] == "uncalibrated"     # names systematically absent on data-proven references
    assert R._name_calibration(_pend(3, 1))["state"] != "uncalibrated"     # 1 of 3 is not evidence that names lie
    assert R._name_calibration(_pend(9, 9))["state"] == "calibrated"
    lo, hi = R._wilson(1, 3)
    assert lo < 0.34 < hi and hi > 0.5


# G3
def test_digit_text_is_compared_with_integer_keys(tmp_path):
    rnd = random.Random(1)
    ids = sorted(rnd.sample(range(100_000, 900_000), 300))
    eng, schema = _db(tmp_path, "dt", [("CREATE TABLE p (k INTEGER PRIMARY KEY, nm TEXT)", [(k, "x") for k in ids]),
                                       ("CREATE TABLE c (id INTEGER PRIMARY KEY, ref TEXT, code TEXT)",
                                        [(i, str(rnd.choice(ids)), f"{rnd.randint(1, 999):05d}") for i in range(1, 2001)])])
    s = st.all_stats(eng, schema)["c"]["columns"]
    assert s["ref"]["kind"] == "integer" and s["ref"]["stored_as_text"]
    assert s["code"]["kind"] == "text"                                    # zero-padded codes stay text
    r = _by(R.discover(eng, schema), "c", "ref")
    assert r and r[0]["engine_class"] == "confirmed" and r[0]["parent_table"] == "p"


# G1
def test_extension_key_goes_to_the_root(tmp_path):
    rnd = random.Random(2)
    films = [(i, f"f{i}") for i in range(1, 801)]
    cat = [(i, rnd.randint(1, 16)) for i in range(1, 601)]                 # film_category keyed by film_id, a subset of films
    inv = [(i, rnd.randint(1, 600)) for i in range(1, 3001)]
    eng, schema = _db(tmp_path, "ext", [("CREATE TABLE film (film_id INTEGER PRIMARY KEY, title TEXT)", films),
                                        ("CREATE TABLE film_category (film_id INTEGER PRIMARY KEY, category_id INTEGER)", cat),
                                        ("CREATE TABLE inventory (inventory_id INTEGER PRIMARY KEY, film_id INTEGER)", inv)])
    r = [x for x in _by(R.discover(eng, schema), "inventory", "film_id") if x["engine_class"] in ("confirmed", "probable")]
    assert r and r[0]["parent_table"] == "film"


def test_a_larger_dense_key_that_names_the_parent_is_not_its_root(tmp_path):
    # regression (Round 5 -> 5b): trips.trip_id 1..800 lies inside trip_legs.leg_id 1..3000 by numbering alone; trip_legs is not
    # an extension of trips (different key column), so a reference to trip_id must not move to trip_legs.leg_id
    rnd = random.Random(6)
    trips = [(i, (rnd.randint(1, 50))) for i in range(1, 801)]
    legs = [(i, rnd.randint(1, 800)) for i in range(1, 3001)]
    pings = [(i, rnd.randint(1, 800)) for i in range(1, 4001)]
    eng, schema = _db(tmp_path, "dense", [("CREATE TABLE trips (trip_id INTEGER PRIMARY KEY, driver INTEGER)", trips),
                                          ("CREATE TABLE trip_legs (leg_id INTEGER PRIMARY KEY, trip_id INTEGER)", legs),
                                          ("CREATE TABLE tracking_pings (ping_id INTEGER PRIMARY KEY, trip_id INTEGER)", pings)])
    recs = R.discover(eng, schema)
    for t in ("trip_legs", "tracking_pings"):
        r = [x for x in _by(recs, t, "trip_id") if x["engine_class"] in ("confirmed", "probable")]
        assert r and (r[0]["parent_table"], r[0]["parent_column"]) == ("trips", "trip_id"), (t, r[:1])


def test_stronger_name_decides_between_keys_of_one_table(tmp_path):
    rnd = random.Random(3)
    players = [(f"p{i:05d}x", f"b{i:05d}x" if i % 7 else f"p{i:05d}x", f"n{i}") for i in range(1, 501)]
    child = [(i, rnd.choice(players)[0]) for i in range(1, 2001)]
    eng, schema = _db(tmp_path, "keys", [("CREATE TABLE player (player_id TEXT PRIMARY KEY, bbref_id TEXT UNIQUE, nm TEXT)", players),
                                         ("CREATE TABLE batting (id INTEGER PRIMARY KEY, player_id TEXT)", child)])
    r = [x for x in _by(R.discover(eng, schema), "batting", "player_id") if x["engine_class"] in ("confirmed", "probable")]
    assert r and r[0]["parent_column"] == "player_id"


# G2
def test_four_column_reference(tmp_path):
    rnd = random.Random(4)
    sections = sorted({(f"C{rnd.randint(100, 999)}", rnd.randint(1, 3), rnd.choice(["Fall", "Spring"]), rnd.randint(2001, 2010))
                       for _ in range(300)})
    takes = [(i, *rnd.choice(sections), rnd.choice("ABC")) for i in range(1, 3001)]
    eng, schema = _db(tmp_path, "wide", [
        ("CREATE TABLE section (course_id TEXT, sec_id INTEGER, semester TEXT, year INTEGER, PRIMARY KEY (course_id, sec_id, semester, year))",
         [s + () for s in sections]),
        ("CREATE TABLE takes (id INTEGER PRIMARY KEY, course_id TEXT, sec_id INTEGER, semester TEXT, year INTEGER, grade TEXT)", takes)])
    comp = [r for r in R.discover(eng, schema) if r.get("child_columns") and len(r["child_columns"]) == 4]
    assert comp and comp[0]["engine_class"] == "confirmed" and comp[0]["parent_table"] == "section"


# G5
def test_one_value_column_needs_a_name_and_is_only_probable(tmp_path):
    eng, schema = _db(tmp_path, "one", [("CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, nm TEXT)", [(1, "a"), (2, "b"), (3, "c")]),
                                        ("CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER, flag INTEGER)",
                                         [(10, 2, 1), (11, 2, 1)])])
    recs = R.discover(eng, schema)
    r = _by(recs, "orders", "customer_id")
    assert r and r[0]["engine_class"] == "probable" and r[0]["parent_table"] == "customers"
    assert not [x for x in _by(recs, "orders", "flag") if x["engine_class"] in ("confirmed", "probable")]


# G8
def test_type_column_with_dense_keys_is_not_polymorphic(tmp_path):
    rnd = random.Random(5)
    acct = [(i, "a") for i in range(1, 2001)]
    client = [(i, "c") for i in range(1, 801)]                             # a smaller dense key that contains small account ids
    trans = []
    for i in range(1, 6001):
        kind = rnd.choice(["IN", "OUT"])
        trans.append((i, kind, rnd.randint(1, 700) if kind == "IN" else rnd.randint(1, 2000)))
    eng, schema = _db(tmp_path, "poly", [("CREATE TABLE account (account_id INTEGER PRIMARY KEY, x TEXT)", acct),
                                         ("CREATE TABLE client (client_id INTEGER PRIMARY KEY, y TEXT)", client),
                                         ("CREATE TABLE trans (trans_id INTEGER PRIMARY KEY, type TEXT, account_id INTEGER)", trans)])
    r = [x for x in _by(R.discover(eng, schema), "trans", "account_id") if x["parent_table"] == "account"]
    assert r and not any("polymorphic" in e for e in r[0]["evidence"])


def test_association_over_dense_keys_does_not_capture_the_references(tmp_path):
    # regression (Round 1 R-A5 -> 5c): acct_hldr (acct_id, cust_id) over dense 1..n ids is an association; an account's own
    # (acct_id, cust_id) pair is found there, but its cust_id must stay a reference to customers, not a composite into acct_hldr
    rnd = random.Random(7)
    cust = [(i, f"c{i}") for i in range(1, 451)]
    acct = [(i, rnd.randint(1, 450)) for i in range(1, 961)]
    hldr = sorted({(a, c) for a, c in acct} | {(rnd.randint(1, 960), rnd.randint(1, 450)) for _ in range(200)})
    card = [(i, *rnd.choice(acct)) for i in range(1, 481)]
    eng, schema = _db(tmp_path, "assoc", [("CREATE TABLE cust (cust_id INTEGER PRIMARY KEY, nm TEXT)", cust),
                                          ("CREATE TABLE acct (acct_id INTEGER PRIMARY KEY, cust_id INTEGER)", acct),
                                          ("CREATE TABLE hldr (acct_id INTEGER, cust_id INTEGER, PRIMARY KEY (acct_id, cust_id))", hldr),
                                          ("CREATE TABLE card (card_id INTEGER PRIMARY KEY, acct_id INTEGER, cust_id INTEGER)", card)])
    recs = R.discover(eng, schema)
    assert not [r for r in recs if r.get("child_columns") and r["parent_table"] == "hldr" and r["engine_class"] == "confirmed"]
    for t in ("acct", "card"):
        r = [x for x in _by(recs, t, "cust_id") if x["engine_class"] in ("confirmed", "probable")]
        assert r and r[0]["parent_table"] == "cust", (t, r[:1])
