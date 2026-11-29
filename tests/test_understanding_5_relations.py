"""Stage 5 - relationships from data with names hidden: identical results under renamed schemas, composite references,
conditional vs plain references, measures never accepted as references."""
import random
import sqlite3

import pytest

from core import db_connector
from core.understanding import pipeline


def build(path, names):
    n = names
    c = sqlite3.connect(path)
    c.execute(f"CREATE TABLE {n['P']} ({n['pk']} INTEGER PRIMARY KEY, {n['pl']} TEXT)")
    c.execute(f"CREATE TABLE {n['H']} ({n['hk']} INTEGER PRIMARY KEY, {n['hp']} INTEGER, {n['hd']} TEXT, {n['ha']} REAL)")
    c.execute(f"CREATE TABLE {n['L']} ({n['lh']} INTEGER, {n['ln']} INTEGER, {n['lq']} INTEGER)")
    c.execute(f"CREATE TABLE {n['S']} ({n['sk']} INTEGER PRIMARY KEY, {n['sh']} INTEGER, {n['sn']} INTEGER, {n['sq']} INTEGER)")
    rnd = random.Random(3)
    c.executemany(f"INSERT INTO {n['P']} VALUES (?,?)", [(i, f"name {i}") for i in range(1, 201)])
    c.executemany(f"INSERT INTO {n['H']} VALUES (?,?,?,?)", [(i, rnd.randint(1, 200), f"2024-01-{1 + i % 28:02d}", round(rnd.uniform(1, 900), 2))
                                                              for i in range(1, 1201)])
    lines = [(h, k, rnd.randint(1, 9)) for h in range(1, 1201) for k in range(1, 1 + h % 3 + 1)]
    c.executemany(f"INSERT INTO {n['L']} VALUES (?,?,?)", lines)
    pick = rnd.sample(lines, 300)
    c.executemany(f"INSERT INTO {n['S']} VALUES (?,?,?,?)", [(i + 1, h, k, q) for i, (h, k, q) in enumerate(pick)])
    c.commit()
    c.close()


NAMES = {"P": "customer", "pk": "customer_id", "pl": "name", "H": "orders", "hk": "order_id", "hp": "customer_id", "hd": "order_date",
         "ha": "amount", "L": "order_line", "lh": "order_id", "ln": "line_no", "lq": "qty", "S": "shipment_line", "sk": "id",
         "sh": "order_id", "sn": "line_no", "sq": "qty"}
MISLEADING = dict(zip(NAMES, ["x1", "x2", "x3", "orders", "x5", "product_id", "x7", "customer_id", "x9", "x10", "x11", "x12", "x13",
                              "x14", "x15", "x16", "x17", "x18"]))


COLS = {"P": ["pk", "pl"], "H": ["hk", "hp", "hd", "ha"], "L": ["lh", "ln", "lq"], "S": ["sk", "sh", "sn", "sq"]}


def rels(km):
    R = km["relations"]
    out = set()
    for r in R["declared"] + R["inferred"]:
        if r.get("data_tier") in ("observed", "strong", "supported"):
            cc = r.get("child_columns") or [r["child_column"]]
            pc = r.get("parent_columns") or [r["parent_column"]]
            out.add((r["child_table"], tuple(cc), r["parent_table"], tuple(pc)))
    return out


@pytest.fixture(scope="module")
def both(tmp_path_factory):
    out = []
    for names in (NAMES, MISLEADING):
        p = tmp_path_factory.mktemp("r") / "r.db"
        build(p, names)
        e = db_connector.connect("sqlite", sqlite_path=str(p))
        km = pipeline.understand(e, db_connector.introspect_schema(e))
        db_connector.dispose_engine(e)
        tinv = {names[t]: t for t in COLS}
        cinv = {(names[t], names[c]): c for t, cs in COLS.items() for c in cs}
        out.append({(tinv[a], tuple(cinv[(a, x)] for x in b), tinv[c], tuple(cinv[(c, x)] for x in d)) for a, b, c, d in rels(km)})
        out.append(km)
    return out


def test_names_are_hidden_misleading_names_change_nothing(both):
    plain, km1, misleading, km2 = both
    assert km1["relations"]["names_hidden"] and plain == misleading


def test_single_and_composite_references(both):
    found = both[0]
    assert ("H", ("hp",), "P", ("pk",)) in found
    assert ("L", ("lh",), "H", ("hk",)) in found
    assert ("S", ("sh", "sn"), "L", ("lh", "ln")) in found


def test_measures_and_dates_are_never_references(both):
    assert not any(c in (("ha",), ("hd",)) for _a, c, _b, _d in both[0])
