"""Stages 9 and 10: the knowledge model reaches the index (documents, relationships, context) with data priority; names only fill
what the data leaves unknown, never override it; composite references keep all their join columns."""
import random
import sqlite3

import pytest

from config import Config
from core import db_connector
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore


def _db(path, names):
    rnd = random.Random(4)
    T, C = names
    c = sqlite3.connect(path)
    c.executescript(f"""
        CREATE TABLE {T['cust']} ({C['ck']} INTEGER PRIMARY KEY, {C['ce']} TEXT, {C['cn']} TEXT);
        CREATE TABLE {T['ord']} ({C['ok']} INTEGER PRIMARY KEY, {C['oc']} INTEGER, {C['od']} TEXT, {C['os']} TEXT);
        CREATE TABLE {T['line']} ({C['lo']} INTEGER, {C['ln']} INTEGER, {C['lq']} INTEGER, {C['lu']} REAL);
        CREATE TABLE {T['ret']} ({C['rk']} INTEGER PRIMARY KEY, {C['ro']} INTEGER, {C['rl']} INTEGER, {C['ra']} REAL);""")
    c.executemany(f"INSERT INTO {T['cust']} VALUES (?,?,?)", [(i, f"u{i}@x{i % 5}.org", f"Person {i}") for i in range(1, 401)])
    c.executemany(f"INSERT INTO {T['ord']} VALUES (?,?,?,?)", [(i, rnd.randint(1, 400), f"2024-{1 + i % 12:02d}-{1 + i % 27:02d}",
                                                                 rnd.choice(["open", "shipped", "delivered", "cancelled"])) for i in range(1, 2001)])
    lines = [(o, k, rnd.randint(1, 9), round(rnd.uniform(1, 200), 2)) for o in range(1, 2001) for k in range(1, 2 + o % 3)]
    c.executemany(f"INSERT INTO {T['line']} VALUES (?,?,?,?)", lines)
    c.executemany(f"INSERT INTO {T['ret']} VALUES (?,?,?,?)", [(i + 1, o, k, round(rnd.uniform(1, 90), 2)) for i, (o, k, _q, _u) in
                                                                enumerate(rnd.sample(lines, 250))])
    c.commit()
    c.close()


OPAQUE = ({"cust": "t_a", "ord": "t_b", "line": "t_c", "ret": "t_d"},
          {k: f"f{i}" for i, k in enumerate(["ck", "ce", "cn", "ok", "oc", "od", "os", "lo", "ln", "lq", "lu", "rk", "ro", "rl", "ra"])})


@pytest.fixture(scope="module")
def built(tmp_path_factory, monkeypatch_module=None):
    d = tmp_path_factory.mktemp("k")
    _db(d / "k.db", OPAQUE)
    old = Config.DATA_UNDERSTANDING
    Config.DATA_UNDERSTANDING = True
    try:
        store = VectorStore(str(d / "vec.db"))
        mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
        eng = db_connector.connect("sqlite", sqlite_path=str(d / "k.db"))
        schema = db_connector.introspect_schema(eng)
        st = mgr.ensure(1, "k", eng, schema, label="sqlite:k", db_type="sqlite", force=True, wait=True)
        row = store.get_index(1, "k")
        states = store.load_table_states(1, row["id"])
        rels = [x["payload"] for x in store.get_docs(1, row["id"], doc_type="relationship")]
        tdocs = {x["table_name"]: x for x in store.get_docs(1, row["id"], doc_type="table")}
        db_connector.dispose_engine(eng)
    finally:
        Config.DATA_UNDERSTANDING = old
    return st, states, rels, tdocs


def test_index_is_ready_and_meanings_come_from_data(built):
    st, states, _r, _d = built
    assert st.get("state") == "ready"
    tab = {t: states[t]["semantics"]["table"] for t in states}
    assert tab["t_b"]["meaning"].startswith("sales order") and tab["t_b"]["source"] == "data"
    assert tab["t_a"]["meaning"].startswith("customer") and tab["t_c"]["meaning"].startswith("order line")
    col = states["t_c"]["semantics"]["columns"]
    assert col["f9"]["role"] == "quantity" and col["f10"]["role"] == "monetary_amount" and col["f7"]["role"] == "foreign_key"


def test_composite_reference_keeps_both_join_columns(built):
    _st, _s, rels, _d = built
    comp = [r for r in rels if r["child_table"] == "t_d" and r["parent_table"] == "t_c"]
    assert comp and comp[0].get("extra_pairs")
    cond = retriever.join_condition(comp[0])
    assert "t_d.f12 = t_c.f7" in cond and "t_d.f13 = t_c.f8" in cond and " AND " in cond


def test_data_rules_are_carried_to_the_context(built):
    _st, _s, _r, tdocs = built
    lines = retriever._data_rule_lines(tdocs["t_c"]["payload"].get("data_rules"))
    assert any(x.startswith("line value = ") for x in lines)


def test_names_never_override_the_data(tmp_path):
    from core.understanding import names
    model = {"tables": {"t": {"concept": "sales order", "columns": {
        "a": {"role": "monetary_amount", "tier": "strong", "meaning": "monetary amount"},
        "b": {"role": "unknown", "tier": "unknown", "meaning": None}}}}}
    states = {"t": {"semantics": {"table": {"meaning": "sales order", "source": "data", "name_reading": "customer"},
                                  "columns": {"a": {"role": "monetary_amount", "meaning": "monetary amount", "name_role": "date",
                                                    "name_reading": "shipping date"},
                                              "b": {"role": "name", "meaning": "customer name", "confidence": 0.8}}}}}
    rep = names.investigate(model, states)
    cols = states["t"]["semantics"]["columns"]
    assert cols["a"]["role"] == "monetary_amount" and any("data kept" in e for e in cols["a"]["evidence"])
    assert cols["b"]["source"] == "name (last resort)" and cols["b"]["confidence"] <= 0.5
    assert {c.get("column") for c in rep["conflicts"]} >= {"a"}
