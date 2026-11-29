"""Regression (2026-11-14): with understanding ON, a hedged name reading ('possibly cargo manifest') was treated as saying nothing and
replaced by the data-kind header ('event / transaction records: ...'), so on schemas whose names carry real words the table lost
the words lexical retrieval matches on (a cargo-weight question no longer found the cargo manifest table). The hedge is noise only
where the schema's names are internal codes; there the data-kind header still replaces it."""
import random
import sqlite3

from config import Config
from core import db_connector
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore
from core.understanding import knowledge


def test_hedged_reading_counts_as_empty_only_when_asked():
    assert knowledge.uninformative("possibly cargo manifest", "cgo_mfst")
    assert not knowledge.uninformative("possibly cargo manifest", "cgo_mfst", hedged_is_empty=False)
    for empty in ("", "unclear ('x' could be: a, b)", "cgo_mfst", "cgo mfst"):
        assert knowledge.uninformative(empty, "cgo_mfst", hedged_is_empty=False)


def _ship(path, opaque=False):
    rnd = random.Random(3)
    n = (lambda real, code: code) if opaque else (lambda real, code: real)
    c = sqlite3.connect(path)
    c.executescript(f"""
    CREATE TABLE {n('prt', 'qz41k')} ({n('prt_id', 'ab12c')} INTEGER PRIMARY KEY, {n('prt_nm', 'tr55w')} TEXT, {n('cntry', 'mm03p')} TEXT);
    CREATE TABLE {n('voy', 'hx20v')} ({n('voy_id', 'jd77s')} INTEGER PRIMARY KEY, {n('dep_prt_id', 'ke31o')} INTEGER,
                                      {n('dep_dt', 'pf18u')} TEXT, {n('frt_amt', 'lw62n')} REAL);
    CREATE TABLE {n('cgo_mfst', 'vb09r')} ({n('mf_id', 'yc84e')} INTEGER PRIMARY KEY, {n('voy_id', 'gn26h')} INTEGER,
                                          {n('cmdty', 'uo47t')} TEXT, {n('wt_t', 'sz93m')} REAL);
    """)
    c.executemany(f"INSERT INTO {n('prt', 'qz41k')} VALUES (?,?,?)", [(i, f"Port {i}", rnd.choice(["Norway", "Spain", "Chile"])) for i in range(1, 21)])
    c.executemany(f"INSERT INTO {n('voy', 'hx20v')} VALUES (?,?,?,?)",
                  [(i, rnd.randint(1, 20), f"2024-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}", round(rnd.uniform(1e4, 9e5), 2)) for i in range(1, 401)])
    c.executemany(f"INSERT INTO {n('cgo_mfst', 'vb09r')} VALUES (?,?,?,?)",
                  [(i, rnd.randint(1, 400), rnd.choice(["GRAIN", "ORE", "OIL"]), round(rnd.uniform(10, 2e4), 1)) for i in range(1, 1201)])
    c.commit()
    c.close()


def _meanings(tmp_path, opaque):
    p = tmp_path / ("o.db" if opaque else "n.db")
    _ship(p, opaque)
    eng = db_connector.connect("sqlite", sqlite_path=str(p))
    schema = db_connector.introspect_schema(eng)
    store = VectorStore(str(tmp_path / ("vo.db" if opaque else "vn.db")))
    mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    mgr.ensure(1, "k", eng, schema, label="x", db_type="sqlite", force=True, wait=True)
    row = store.get_index(1, "k")
    states = store.load_table_states(1, row["id"])
    return store, schema, {t: s["semantics"]["table"].get("meaning") or "" for t, s in states.items()}, eng


def test_named_schema_keeps_the_hedged_name_reading_and_retrieves_the_table(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", True)
    monkeypatch.setattr(Config, "DATA_FIRST_RETRIEVAL", True)
    store, schema, meanings, eng = _meanings(tmp_path, opaque=False)
    m = meanings["cgo_mfst"].lower()   # the name reading ("possibly ... manifest ..."), not the data-kind header
    assert "manifest" in m and not m.startswith("event / transaction"), m
    assert not retriever.names_uninformative(schema)
    r = retriever.build_context(store, 1, "k", schema, "Total cargo weight per commodity on voyages departing from Norway")
    assert "cgo_mfst" in set(r.tables or []) | set(r.connectors or [])
    db_connector.dispose_engine(eng)


def test_opaque_schema_still_gets_the_data_kind_header(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", True)
    monkeypatch.setattr(Config, "DATA_FIRST_RETRIEVAL", True)
    _store, schema, meanings, eng = _meanings(tmp_path, opaque=True)
    assert retriever.names_uninformative(schema)
    assert not any(m.lower().startswith(("possibly", "unclear")) for m in meanings.values()), meanings
    db_connector.dispose_engine(eng)
