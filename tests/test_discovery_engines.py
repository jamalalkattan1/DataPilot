"""Relationship Discovery Engine and Temporal Semantics Engine (core/discovery): evidence sources, classes, ambiguity, integration.
Databases are built in the tests; no evaluation database is used."""
import datetime as dt
import random
import sqlite3

import pytest
from sqlalchemy import create_engine

from config import Config
from core import db_connector
from core.discovery import relationships_engine as R, service, stats as st, temporal_engine as T


def _db(tmp_path, name, ddl_rows):
    p = tmp_path / f"{name}.db"
    con = sqlite3.connect(p)
    for ddl, rows in ddl_rows:
        con.execute(ddl)
        if rows:
            n = len(rows[0])
            con.executemany(f"INSERT INTO {ddl.split()[2]} VALUES ({', '.join('?' * n)})", rows)
    con.commit()
    con.close()
    eng = create_engine(f"sqlite:///{p.as_posix()}")
    return eng, db_connector.introspect_schema(eng)


def _found(eng, schema, **kw):
    return {(r["child_table"], tuple(r.get("child_columns") or [r["child_column"]]), r["parent_table"]): r
            for r in R.discover(eng, schema, **kw)}


D0 = dt.date(2022, 1, 1)


def _shop(tmp_path, declare_keys=True, names=True):
    rnd = random.Random(7)
    pk = (lambda cols: f", PRIMARY KEY ({cols})") if declare_keys else (lambda cols: "")
    n = (lambda a, b: a) if names else (lambda a, b: b)
    cust = [(i, rnd.choice(["n", "s"]), (D0 + dt.timedelta(days=i)).isoformat()) for i in range(1, 201)]
    orders, lines, rets = [], [], []
    for i in range(1, 1201):
        c = rnd.randint(1, 200)
        placed = dt.date.fromisoformat(cust[c - 1][2]) + dt.timedelta(days=rnd.randint(0, 300))
        st_ = rnd.choice(["new", "paid", "shipped"])
        paid = (placed + dt.timedelta(days=1)).isoformat() if st_ in ("paid", "shipped") else None
        shipped = (placed + dt.timedelta(days=3)).isoformat() if st_ == "shipped" else None
        orders.append((i, c, st_, placed.isoformat(), paid, shipped, rnd.randint(1, 40)))
        for ln in range(1, rnd.randint(1, 3) + 1):
            lines.append((i, ln, rnd.randint(1, 5), round(rnd.uniform(1, 99), 2)))
    for i in range(1, 151):
        o, ln = rnd.choice(lines)[:2]
        rets.append((i, o, ln))
    return _db(tmp_path, f"shop{int(declare_keys)}{int(names)}", [
        (f"CREATE TABLE {n('customer', 't1')} ({n('customer_id', 'c1')} INTEGER, {n('region', 'c2')} TEXT, "
         f"{n('signup_date', 'c3')} TEXT{pk(n('customer_id', 'c1'))})", cust),
        (f"CREATE TABLE {n('orders', 't2')} ({n('order_id', 'c1')} INTEGER, {n('customer_ref', 'c2')} INTEGER, {n('status', 'c3')} TEXT, "
         f"{n('placed_at', 'c4')} TEXT, {n('paid_at', 'c5')} TEXT, {n('shipped_at', 'c6')} TEXT, {n('rating', 'c7')} INTEGER"
         f"{pk(n('order_id', 'c1'))})", orders),
        (f"CREATE TABLE {n('order_line', 't3')} ({n('order_ref', 'c1')} INTEGER, {n('line_no', 'c2')} INTEGER, {n('qty', 'c3')} INTEGER, "
         f"{n('price', 'c4')} REAL{pk(n('order_ref', 'c1') + ', ' + n('line_no', 'c2'))})", lines),
        (f"CREATE TABLE {n('return_request', 't4')} ({n('return_id', 'c1')} INTEGER, {n('order_ref', 'c2')} INTEGER, "
         f"{n('line_ref', 'c3')} INTEGER{pk(n('return_id', 'c1'))})", rets),
    ])


@pytest.mark.parametrize("declare_keys", [True, False])
@pytest.mark.parametrize("names", [True, False])
def test_references_composite_and_decoys(tmp_path, declare_keys, names):
    eng, schema = _shop(tmp_path, declare_keys, names)
    f = _found(eng, schema)
    t = (lambda a, b: a) if names else (lambda a, b: b)
    ref = f[(t("orders", "t2"), (t("customer_ref", "c2"),), t("customer", "t1"))]
    assert ref["engine_class"] in ("confirmed", "probable")
    comp = f[(t("return_request", "t4"), (t("order_ref", "c2"), t("line_ref", "c3")), t("order_line", "t3"))]
    assert comp["engine_class"] == "confirmed" and comp["type"] == "composite" and comp["extra_pairs"] == [[t("line_ref", "c3"), t("line_no", "c2")]]
    # the composite owns its second column (no single-column reading of it); its first column may keep its own single reference,
    # which is the implied one to the parent's first-column parent (orders), never to another table
    assert not any(k[0] == t("return_request", "t4") and k[1] == (t("line_ref", "c3"),) for k in f)
    assert all(k[2] == t("orders", "t2") for k in f if k[0] == t("return_request", "t4") and k[1] == (t("order_ref", "c2"),))
    # line numbers and small attributes (rating 1..40, qty 1..5) are not references to a key
    assert not any(k[1] in ((t("line_no", "c2"),), (t("qty", "c3"),)) and k[0] == t("order_line", "t3") and
                   f[k]["engine_class"] in ("confirmed", "probable") for k in f)
    assert not any(k[1] == (t("rating", "c7"),) and f[k]["engine_class"] in ("confirmed", "probable") for k in f)
    assert all(r["kind"] == "inferred" for r in f.values())


def test_self_reference_and_identity_copy(tmp_path):
    rnd = random.Random(3)
    rows = []
    for i in range(1, 301):
        rows.append((i, rows[rnd.randrange(len(rows))][0] if rows and rnd.random() < 0.8 else None, i,
                     (D0 + dt.timedelta(days=i)).isoformat()))
    eng, schema = _db(tmp_path, "emp", [("CREATE TABLE employee (emp_id INTEGER PRIMARY KEY, manager_ref INTEGER, copy_id INTEGER, hired TEXT)", rows)])
    f = _found(eng, schema)
    assert f[("employee", ("manager_ref",), "employee")]["engine_class"] in ("confirmed", "probable")
    assert f[("employee", ("manager_ref",), "employee")]["provenance"]["mode"] == "self-reference"
    # a column equal to the row's own key is a copy, never a self-reference
    assert ("employee", ("copy_id",), "employee") not in f or f[("employee", ("copy_id",), "employee")]["engine_class"] == "rejected"


def test_equal_dense_parents_are_ambiguous_not_guessed(tmp_path):
    rnd = random.Random(5)
    a = [(i, rnd.choice("xy")) for i in range(1, 101)]
    b = [(i, rnd.choice("pq")) for i in range(1, 101)]
    child = [(i, rnd.randint(1, 100)) for i in range(1, 2001)]
    eng, schema = _db(tmp_path, "amb", [("CREATE TABLE t1 (c1 INTEGER PRIMARY KEY, c2 TEXT)", a),
                                        ("CREATE TABLE t2 (c1 INTEGER PRIMARY KEY, c2 TEXT)", b),
                                        ("CREATE TABLE t3 (c1 INTEGER PRIMARY KEY, c2 INTEGER)", child)])
    recs = [r for r in R.discover(eng, schema) if r["child_table"] == "t3" and r["child_column"] == "c2"]
    assert recs and all(r["engine_class"] == "ambiguous" for r in recs)
    assert {r["parent_table"] for r in recs} == {"t1", "t2"}


def test_distribution_rejects_values_in_a_narrow_part_of_the_key_range(tmp_path):
    parent = [(i,) for i in range(1, 1001)]
    child = [(i, (i % 30) + 1) for i in range(1, 501)]          # 1..30 inside keys 1..1000
    eng, schema = _db(tmp_path, "ks", [("CREATE TABLE p (k INTEGER PRIMARY KEY)", parent), ("CREATE TABLE c (id INTEGER PRIMARY KEY, v INTEGER)", child)])
    recs = [r for r in R.discover(eng, schema) if (r["child_table"], r["child_column"]) == ("c", "v")]
    # never a join path: rejected against p (narrow range); against its own table's keys at most unestablished (cycles, no hierarchy)
    assert recs and all(r["engine_class"] in ("rejected", "unestablished") for r in recs)
    assert all(r["engine_class"] == "rejected" for r in recs if r["parent_table"] == "p")


def test_ks_and_saturation_helpers():
    assert R._ks_uniform([i / 99 for i in range(100)]) < 0.05
    assert R._ks_uniform([i / 999 for i in range(100)]) > 0.8


def test_engines_are_sqlite_only():
    class E:
        class dialect:
            name = "postgresql"
    assert R.discover(E(), None) == [] and T.analyse(E(), None) == {} and service.analysis(E(), None) == {}


def _lifecycle_db(tmp_path, misleading=False):
    rnd = random.Random(11)
    rows = []
    for i in range(1, 1501):
        placed = D0 + dt.timedelta(days=i // 2)
        s = rnd.choice(["new", "paid", "shipped", "cancelled"])
        paid = placed + dt.timedelta(days=1) if s in ("paid", "shipped") else None
        ship = placed + dt.timedelta(days=4) if s == "shipped" else None
        canc = placed + dt.timedelta(days=2) if s == "cancelled" else None
        upd = max(x for x in (placed, paid, ship, canc) if x) + dt.timedelta(days=rnd.randint(0, 5))
        upd = min(upd, D0 + dt.timedelta(days=750))
        due = placed + dt.timedelta(days=30)
        birth = dt.date(1950, 1, 1) + dt.timedelta(days=rnd.randint(0, 15000))
        rows.append((i, s, placed.isoformat(), paid and paid.isoformat(), ship and ship.isoformat(), canc and canc.isoformat(),
                     upd.isoformat(), due.isoformat(), birth.isoformat()))
    cols = ["placed_at", "paid_at", "shipped_at", "cancelled_at", "updated_at", "due_on", "birth_date"]
    phys = cols[1:] + cols[:1] if misleading else cols
    eng, schema = _db(tmp_path, f"life{int(misleading)}", [(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, " + ", ".join(f"{c} TEXT" for c in phys) + ")", rows)])
    return eng, schema, dict(zip(cols, phys))


@pytest.mark.parametrize("misleading", [False, True])
def test_temporal_roles_from_data(tmp_path, misleading):
    eng, schema, m = _lifecycle_db(tmp_path, misleading)
    a = T.analyse(eng, schema)["orders"]
    roles = {c: r["role"] for c, r in a["columns"].items()}
    assert roles[m["placed_at"]] == "creation" and a["creation"] == m["placed_at"]
    assert roles[m["updated_at"]] == "modification"
    assert roles[m["due_on"]] == "due"
    assert roles[m["birth_date"]] == "static"
    for c, word in (("paid_at", "paid"), ("shipped_at", "shipped"), ("cancelled_at", "cancelled")):
        assert roles[m[c]] == "lifecycle" and word in a["columns"][m[c]]["event_words"]
    assert a["names_reliable"] is (not misleading)     # permuted names contradict the data and are dropped
    q = lambda text: T.resolve(text, "orders", {"orders": a})  # noqa: E731
    assert q("How many orders were paid in 2023?")["column"] == m["paid_at"]
    assert q("How many orders were shipped in 2023?")["column"] == m["shipped_at"]
    assert q("How many orders were there in 2023?")["column"] == m["placed_at"]
    assert q("How many orders were due in March 2023?")["column"] == m["due_on"]
    r = q("How many orders were refunded in 2023?")
    assert r["column"] is None and r["status"] in ("none", "unknown")
    r = q("How many orders were archived in 2023?")
    assert r["column"] is None and r["intent"] == "event"


def test_validity_pair_and_as_of(tmp_path):
    rows = []
    for i in range(1, 801):
        issued = D0 + dt.timedelta(days=i)
        start = issued + dt.timedelta(days=i % 10)
        rows.append((i, issued.isoformat(), start.isoformat(), (start + dt.timedelta(days=365)).isoformat()))
    eng, schema = _db(tmp_path, "pol", [("CREATE TABLE p (id INTEGER PRIMARY KEY, a TEXT, b TEXT, c TEXT)", rows)])
    a = T.analyse(eng, schema)["p"]
    assert {c: r["role"] for c, r in a["columns"].items()} == {"a": "creation", "b": "validity_start", "c": "validity_end"}
    r = T.resolve("How many policies were in effect on 2023-06-30?", "p", {"p": a})
    assert r["status"] == "resolved" and r["column"] == ["b", "c"]


def test_same_day_creation_candidates_are_ambiguous(tmp_path):
    rnd = random.Random(2)
    rows = []
    for i in range(1, 501):
        base = D0 + dt.timedelta(days=i)
        a, b = base + dt.timedelta(days=rnd.randint(0, 3)), base + dt.timedelta(days=rnd.randint(0, 3))
        rows.append((i, a.isoformat(), b.isoformat()))
    eng, schema = _db(tmp_path, "tie", [("CREATE TABLE x (id INTEGER PRIMARY KEY, d1 TEXT, d2 TEXT)", rows)])
    a = T.analyse(eng, schema)["x"]
    r = T.resolve("How many x were there in 2023?", "x", {"x": a})
    assert r["status"] == "ambiguous" and r["column"] is None


def test_merge_replaces_only_evaluated_columns():
    legacy = [{"kind": "inferred", "child_table": "c", "child_column": "a", "parent_table": "p", "parent_column": "k", "confidence": 0.8,
               "containment": 1.0, "evidence": []},
              {"kind": "inferred", "child_table": "c", "child_column": "b", "parent_table": "q", "parent_column": "k", "confidence": 0.8,
               "containment": 1.0, "evidence": []},
              {"kind": "verified", "child_table": "c", "child_column": "a", "parent_table": "p", "parent_column": "k"}]
    amb_rec = {"kind": "inferred", "child_table": "c", "child_column": "a", "parent_table": "p2", "parent_column": "k", "confidence": 0.4,
               "containment": 1.0, "evidence": [], "engine_class": "ambiguous", "provenance": {"mode": "reference"}}
    out = service.merge(legacy, [amb_rec])
    keys = {(r["kind"], r["child_column"], r["parent_table"]) for r in out}
    # an ambiguous decision adds no join path; the existing record stays, marked ambiguous and without financial use
    assert ("inferred", "a", "p2") not in keys and ("inferred", "a", "p") in keys
    assert ("inferred", "b", "q") in keys and ("verified", "a", "p") in keys
    kept = next(r for r in out if r["kind"] == "inferred" and r["child_column"] == "a")
    assert kept["tier"] == "candidate" and kept["financial_use_allowed"] is False and kept["ambiguous"] and "p2.k" in kept["alternatives"]
    strong_rec = dict(amb_rec, parent_table="p3", engine_class="confirmed")
    out = service.merge(legacy, [strong_rec])
    keys = {(r["kind"], r["child_column"], r["parent_table"]) for r in out}
    assert ("inferred", "a", "p3") in keys and ("inferred", "a", "p") not in keys and ("verified", "a", "p") in keys
    invalid_rec = dict(amb_rec, engine_class="rejected", evidence=["contradicted"])
    out = service.merge(legacy, [invalid_rec])
    assert not [r for r in out if r["kind"] == "inferred" and r["child_column"] == "a"]     # a weak existing record is dropped


def test_prompt_section_shows_roles_not_values_and_respects_visibility(tmp_path):
    eng, schema, m = _lifecycle_db(tmp_path)
    service.clear_cache()
    visible = {("orders", c["name"]) for c in schema.tables["orders"]["columns"] if c["name"] != "paid_at"}
    text = service.prompt_section(eng, schema, "How many orders were shipped in 2023?", ["orders"], visible)
    assert "orders.shipped_at" in text and "paid_at" not in text
    assert "2022-" not in text and "shipped," not in text      # no dates or status values from the data
    text = service.prompt_section(eng, schema, "How many orders were refunded in 2023?", ["orders"], None)
    assert "No date column is known to record the event" in text


def test_date_scope_uses_engine_only_when_flag_on(tmp_path, monkeypatch):
    from core.planning import date_scope
    eng, schema, m = _lifecycle_db(tmp_path, misleading=True)
    service.clear_cache()
    cands = [c["name"] for c in schema.tables["orders"]["columns"] if c["name"] not in ("id", "status")]
    monkeypatch.setattr(Config, "TEMPORAL_ENGINE", True)
    r = date_scope.resolve_role("orders", cands, "How many orders were shipped in 2023?", None, engine=eng, schema=schema)
    assert r["status"] == "resolved" and r["column"] == m["shipped_at"] and "discovery engine" in r["evidence"]
    assert "suggests otherwise" in r["evidence"]          # misleading names: the status link wins and the conflict is stated
    r = date_scope.resolve_role("orders", cands, "How many orders were refunded in 2023?", None, engine=eng, schema=schema)
    assert r["status"] == "unresolved"
    # a period question without an event word is left to the existing resolution (ambiguity handling)
    r = date_scope.resolve_role("orders", cands, "How many orders were there in 2023?", None, engine=eng, schema=schema)
    assert "discovery engine" not in str(r.get("evidence"))
    monkeypatch.setattr(Config, "TEMPORAL_ENGINE", False)
    r = date_scope.resolve_role("orders", cands, "How many orders were shipped in 2023?", None, engine=eng, schema=schema)
    assert "discovery engine" not in str(r.get("evidence"))


def test_flags_default_off():
    import config as cfg
    src = open(cfg.__file__, encoding="utf-8").read()
    assert 'DISCOVERY_ENGINE = _env_bool("DISCOVERY_ENGINE", False)' in src
    assert 'TEMPORAL_ENGINE = _env_bool("TEMPORAL_ENGINE", False)' in src


def test_stats_reads_are_read_only(tmp_path):
    eng, schema, _ = _lifecycle_db(tmp_path)
    before = (tmp_path / "life0.db").read_bytes()
    T.analyse(eng, schema)
    R.discover(eng, schema)
    assert (tmp_path / "life0.db").read_bytes() == before
    assert st.table_stats(eng, "orders", schema.tables["orders"])["columns"]["placed_at"]["kind"] == "date"


def test_hierarchy_to_earlier_rows_is_a_self_reference(tmp_path):
    rnd = random.Random(9)
    rows = [(i, rnd.randrange(1, i) if i > 1 and rnd.random() < 0.8 else None, rnd.randint(1, 30)) for i in range(1, 61)]
    eng, schema = _db(tmp_path, "hier", [("CREATE TABLE c (id INTEGER PRIMARY KEY, up INTEGER, size INTEGER)", rows)])
    f = _found(eng, schema)
    assert f[("c", ("up",), "c")]["engine_class"] in ("confirmed", "probable")
    assert ("c", ("size",), "c") not in f or f[("c", ("size",), "c")]["engine_class"] not in ("confirmed", "probable")


def test_constant_column_never_forms_a_composite_reference(tmp_path):
    pairs = [(p, t) for p in (1, 2) for t in range(1, 301)]
    lines = [(i, 1) for i in range(1, 301)]          # (line id, quantity always 1) fits (1, track) by coincidence
    eng, schema = _db(tmp_path, "const", [("CREATE TABLE pt (p INTEGER, t INTEGER, PRIMARY KEY (p, t))", pairs),
                                          ("CREATE TABLE line (id INTEGER PRIMARY KEY, qty INTEGER)", lines)])
    assert not [r for r in R.discover(eng, schema) if r.get("type") == "composite"]


def test_text_with_spaces_is_not_an_alternate_key(tmp_path):
    cust = [(i, f"{i} Main Street") for i in range(1, 101)]
    inv = [(i, f"{(i % 100) + 1} Main Street") for i in range(1, 401)]
    eng, schema = _db(tmp_path, "addr", [("CREATE TABLE cust (id INTEGER PRIMARY KEY, address TEXT)", cust),
                                         ("CREATE TABLE inv (id INTEGER PRIMARY KEY, billing_address TEXT)", inv)])
    assert not [r for r in R.discover(eng, schema) if r["child_column"] == "billing_address"]


def test_fixed_interval_date_is_due(tmp_path):
    rows = [(i, (D0 + dt.timedelta(days=i)).isoformat(), (D0 + dt.timedelta(days=i + 5)).isoformat()) for i in range(1, 400)]
    eng, schema = _db(tmp_path, "due", [("CREATE TABLE s (id INTEGER PRIMARY KEY, a TEXT, b TEXT)", rows)])
    a = T.analyse(eng, schema)["s"]
    assert a["columns"]["a"]["role"] == "creation" and a["columns"]["b"]["role"] == "due"


def test_irregular_event_participle_is_an_event_not_a_period(tmp_path):
    eng, schema, m = _lifecycle_db(tmp_path)
    a = T.analyse(eng, schema)["orders"]
    r = T.resolve("How many orders were lost in 2023?", "orders", {"orders": a})
    assert r["intent"] == "event" and r["column"] is None
    assert T.resolve("How many orders were sold in 2023?", "orders", {"orders": a})["column"] == m["placed_at"]


# ------------------------------------------------------------------------------------------------ Root Cause A additions
def test_specificity_dense_integers_give_no_evidence_sparse_and_codes_do():
    assert R._specificity(set(range(1, 51)), set(range(1, 301))) == 0.0                       # dense 1..N: coincidence is certain
    sparse = set(range(1000, 100000, 97))
    assert R._specificity(set(list(sorted(sparse))[:60]), sparse) < -6                        # sparse ids: not by chance
    codes = {f"{i:014d}" for i in range(10_000_000, 10_000_400, 7)}
    assert R._specificity(codes, codes | {f"{i:014d}" for i in range(5)}) == float("-inf")    # long distinct codes


def _codes_db(tmp_path, names=True):
    n = (lambda a, b: a) if names else (lambda a, b: b)
    base = [(f"{i:014d}", f"s{i}") for i in range(10_000_000, 10_000_000 + 3000, 3)]
    ext = [(c, i) for i, (c, _x) in enumerate(base) if i % 2 == 0]           # extension: half of the schools
    sat = [(c, i) for i, (c, _x) in enumerate(base) if i % 7 == 0]           # scores for some schools
    return _db(tmp_path, f"codes{int(names)}", [
        (f"CREATE TABLE {n('school', 't1')} ({n('code', 'c1')} TEXT PRIMARY KEY, {n('label', 'c2')} TEXT)", base),
        (f"CREATE TABLE {n('meal_stats', 't2')} ({n('code', 'c1')} TEXT PRIMARY KEY, {n('meals', 'c2')} INTEGER)", ext),
        (f"CREATE TABLE {n('scores', 't3')} ({n('cds', 'c1')} TEXT PRIMARY KEY, {n('score', 'c2')} INTEGER)", sat)])


@pytest.mark.parametrize("names", [True, False])
def test_shared_text_code_keys_are_found_without_names_and_go_to_the_root(tmp_path, names):
    eng, schema = _codes_db(tmp_path, names)
    f = _found(eng, schema)
    t = (lambda a, b: a) if names else (lambda a, b: b)
    ext = f[(t("meal_stats", "t2"), (t("code", "c1"),), t("school", "t1"))]
    sat = f[(t("scores", "t3"), (t("cds", "c1"),), t("school", "t1"))]       # root, not the extension it is also contained in
    assert ext["engine_class"] == sat["engine_class"] == "confirmed"
    assert "specific containment" in sat["engine_evidence"]["sources"]
    assert not any(k[0] == t("scores", "t3") and k[2] == t("meal_stats", "t2") and v["engine_class"] in ("confirmed", "probable")
                   for k, v in f.items())


def test_validation_records_cardinality_and_downgrades_orphans(tmp_path):
    # sparse, offset parent keys (a specific containment: established from the data) - dense 1..N keys would be 'unestablished'
    parent = [(100_000 + 37 * i,) for i in range(1, 201)]
    child = [(i, 100_000 + 37 * ((i % 200) + 1)) for i in range(1, 2001)] + [(3000 + i, 999) for i in range(30)]   # 30 orphan rows
    eng, schema = _db(tmp_path, "val", [("CREATE TABLE p (k INTEGER PRIMARY KEY)", parent),
                                        ("CREATE TABLE c (id INTEGER PRIMARY KEY, pk INTEGER)", child)])
    rec = next(r for r in R.discover(eng, schema) if (r["child_table"], r["child_column"]) == ("c", "pk"))
    v = rec["validation"]
    assert v["orphan_rows"] == 30 and v["parent_duplicate_keys"] == 0 and v["max_child_rows_per_parent"] == 10
    assert rec["cardinality"] == "many-to-one" and v["join_multiplies_child_rows"] is False


def test_vetting_drops_an_existing_record_the_data_contradicts(tmp_path):
    eng, schema, _m = _lifecycle_db(tmp_path)
    con = sqlite3.connect(tmp_path / "life0.db")
    con.execute("CREATE TABLE big (bid INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO big VALUES (?)", [(i,) for i in range(1, 3001)])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=str(tmp_path / "life0.db"))
    schema = db_connector.introspect_schema(eng)
    service.clear_cache()
    legacy_rec = {"kind": "inferred", "child_table": "orders", "child_column": "id", "parent_table": "big", "parent_column": "bid",
                  "confidence": 0.7, "containment": 1.0, "evidence": [], "tier": "weak", "provenance": {"algorithm": "value-evidence-v2"}}
    narrow = dict(legacy_rec, child_column="id")
    out = service.vet_existing(eng, schema, [narrow])
    # orders.id is 1..1500 inside big.bid 1..3000: contained, but only the lower half - not a sample of big's keys
    assert out == []


def test_partial_composite_join_is_a_certain_finding():
    from core import text_to_sql as T2
    rec = {"kind": "inferred", "child_table": "ret", "child_column": "ord", "parent_table": "line", "parent_column": "ord",
           "child_columns": ["ord", "ln"], "parent_columns": ["ord", "no"], "confidence": 0.9}
    joins = [{"left_table": "ret", "left_column": "ord", "right_table": "line", "right_column": "ord"}]

    class S:
        tables = {}
    with pytest.raises(T2.CertainFinding):
        T2._check_joins(None, S(), joins, [rec], [])
    joins.append({"left_table": "ret", "left_column": "ln", "right_table": "line", "right_column": "no"})
    T2._check_joins(None, S(), joins, [rec], [])


def _poly_db(tmp_path, with_second_parent=True):
    # keys are sparse, offset numbers (references to them are established from the data), so the polymorphic test is what decides
    rnd = random.Random(8)
    oid = lambda i: 700_000 + 13 * i  # noqa: E731
    party = [(oid(i), f"p{i}") for i in range(1, 301)]            # party ids are the first 300 order-id values: a subset of them
    orders = [(oid(i), rnd.randint(1, 300)) for i in range(1, 5001)]
    evt = []
    for i in range(1, 3001):
        kind = rnd.choice(["PARTY", "ORDER"])
        if kind == "PARTY":
            ref = oid(rnd.randint(1, 300))
        else:
            ref = oid(rnd.randint(1, 5000))
        evt.append((i, kind if with_second_parent else ("LOW" if ref <= oid(300) else "HIGH"), ref))
    tables = [("CREATE TABLE ord (oid INTEGER PRIMARY KEY, party_ref INTEGER)", orders),
              ("CREATE TABLE evt (eid INTEGER PRIMARY KEY, k TEXT, ref INTEGER)", evt)]
    if with_second_parent:
        tables.insert(0, ("CREATE TABLE party (pid INTEGER PRIMARY KEY, nm TEXT)", party))
    return _db(tmp_path, f"poly{int(with_second_parent)}", tables)


def test_polymorphic_reference_is_rejected_from_the_data(tmp_path):
    eng, schema = _poly_db(tmp_path, True)
    recs = [r for r in R.discover(eng, schema) if (r["child_table"], r["child_column"]) == ("evt", "ref")]
    assert recs and all(r["engine_class"] not in ("confirmed", "probable") for r in recs)
    assert any("polymorphic" in " ".join(r["evidence"]) for r in recs)


def test_attribute_correlated_with_key_order_is_not_polymorphic(tmp_path):
    # the groups split the key range (LOW / HIGH) but no other table's keys fit a group: an ordinary reference
    eng, schema = _poly_db(tmp_path, False)
    rec = next(r for r in R.discover(eng, schema) if (r["child_table"], r["child_column"]) == ("evt", "ref") and r["parent_table"] == "ord")
    assert rec["engine_class"] in ("confirmed", "probable")
