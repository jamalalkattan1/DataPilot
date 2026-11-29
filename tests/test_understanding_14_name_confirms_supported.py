"""Regression (2026-11-14, dev D08 / D27): a reference the data fully supports (every child row has a parent) but cannot call
"strong" - a 4-value currency lookup, a small integer key range - stayed unapproved for financial use even when the column names its
parent table (`bill.ccy` -> table `ccy`, `plan.loc` -> `loc.loc_id`), so money questions were declined. Stage 10 now confirms any
data-supported reference whose name links it to the parent; a column with no name link stays unapproved, and opaque names
confirm nothing."""
import random
import sqlite3

import pytest

from config import Config
from core import db_connector
from core.rag import embeddings, indexer
from core.rag.vector_store import VectorStore
from core.understanding import names


def test_column_names_parent_table():
    assert names._names_parent_table("ccy", "ccy")
    assert names._names_parent_table("loc", "loc")
    assert not names._names_parent_table("qty", "loc")
    assert not names._names_parent_table("id", "loc")


def _db(path, opaque):
    rnd = random.Random(7)
    n = (lambda real, code: code) if opaque else (lambda real, code: real)
    c = sqlite3.connect(path)
    c.executescript(f"""
    CREATE TABLE {n('ccy', 'qa11z')} ({n('cd', 'wb22y')} TEXT PRIMARY KEY, {n('lbl', 'ec33x')} TEXT);
    CREATE TABLE {n('loc', 'rd44w')} ({n('loc_id', 'tf55v')} INTEGER PRIMARY KEY, {n('nm', 'yg66u')} TEXT);
    CREATE TABLE {n('bill', 'uh77t')} ({n('bill_id', 'ij88s')} INTEGER PRIMARY KEY, {n('ccy', 'ok99r')} TEXT, {n('amt', 'pl10q')} REAL,
                                       {n('loc', 'az21p')} INTEGER, {n('qty', 'sx32o')} INTEGER);
    """)
    c.executemany(f"INSERT INTO {n('ccy', 'qa11z')} VALUES (?,?)", [(k, k.title()) for k in ("EUR", "USD", "GBP", "SEK")])
    c.executemany(f"INSERT INTO {n('loc', 'rd44w')} VALUES (?,?)", [(i, f"Site {i}") for i in range(1, 26)])
    c.executemany(f"INSERT INTO {n('bill', 'uh77t')} VALUES (?,?,?,?,?)",
                  [(i, rnd.choice(["EUR", "USD", "GBP", "SEK"]), round(rnd.uniform(10, 5000), 2), rnd.randint(1, 25), rnd.randint(1, 25))
                   for i in range(1, 3001)])
    c.commit()
    c.close()


@pytest.mark.parametrize("opaque", [False, True])
def test_name_confirms_a_data_supported_reference(tmp_path, monkeypatch, opaque):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", True)
    p = tmp_path / "b.db"
    _db(p, opaque)
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    schema = db_connector.introspect_schema(eng)
    mgr = indexer.IndexManager(VectorStore(str(tmp_path / "v.db")), provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    mgr.ensure(1, "k", eng, schema, label="x", db_type="sqlite", force=True, wait=True)
    approved = {}
    for r in mgr.summary(1, "k")["inferred_relationships"]:
        k = (r["child_table"], r["child_column"], r["parent_table"])
        approved[k] = approved.get(k, False) or bool(r.get("financial_use_allowed"))
    db_connector.dispose_engine(eng)
    if opaque:
        # no name evidence: nothing is confirmed by names
        assert not approved.get(("uh77t", "ok99r", "qa11z")) and not approved.get(("uh77t", "az21p", "rd44w"))
    else:
        assert approved.get(("bill", "ccy", "ccy")) is True
        assert approved.get(("bill", "loc", "loc")) is True
        assert not approved.get(("bill", "qty", "loc"))   # same values, but nothing links 'qty' to loc
