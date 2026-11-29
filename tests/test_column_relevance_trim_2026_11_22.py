"""RC-7 (banking full run, 2026-11-22): when a wide table must be trimmed to fit the context, the columns kept were chosen by a fixed
role order (keys, amounts and dates first; statuses, categories and flags last) and every table was cut to the same width. Questions
filter on exactly those last columns (gender for 'female', document type for 'passport', a lock flag for 'locked'), and the
best-ranked table lost them as early as a low-ranked one: in 76 of 119 missed required columns the table was in the context but
the column was not shown.
  RC-7a: columns are ranked by closeness to the question first; the role order only breaks near-ties.
  RC-7b: lower-ranked tables give up their columns first; the best-ranked CORE_CONTEXT_TABLES are trimmed last."""
import sqlite3

import pytest

from core.rag import retriever
from tests.conftest import build_index

AMOUNTS = [f"amt_{i:02d}" for i in range(24)]
DATES = [f"dt_{i:02d}" for i in range(12)]


def _schema():
    cols = [{"name": "party_id", "type": "INTEGER", "primary_key": True}] + \
           [{"name": n, "type": "REAL", "primary_key": False} for n in AMOUNTS] + \
           [{"name": n, "type": "TEXT", "primary_key": False} for n in DATES] + \
           [{"name": n, "type": "TEXT", "primary_key": False} for n in ("gender_cd", "locked_flag", "segment_cd")]

    class S:
        tables = {t: {"kind": "table", "columns": [dict(c) for c in cols], "foreign_keys": []} for t in ("party", "other1", "other2")}
    return S()


def _docs(schema):
    role = {**{n: "monetary_amount" for n in AMOUNTS}, **{n: "date" for n in DATES},
            "gender_cd": "category", "locked_flag": "flag", "segment_cd": "category", "party_id": "identifier"}
    return [{"table_name": t, "doc_type": "column", "column_name": c["name"], "payload": {"role": role[c["name"]]}}
            for t in schema.tables for c in schema.tables[t]["columns"]]


def _render(schema, selected, budget, relevance):
    graph = retriever.Graph(schema, [])
    _text, _u, shown, _k = retriever._render(schema, list(schema.tables), selected, _docs(schema), {}, [], [], budget, graph,
                                             column_relevance=relevance)
    return shown


def test_role_order_alone_cuts_the_filter_column_first():
    schema = _schema()
    shown = _render(schema, ["party"], 2500, {})
    assert "gender_cd" not in shown["party"] and "amt_00" in shown["party"]       # the old behaviour, kept without a question vector


def test_the_column_closest_to_the_question_survives_trimming():
    schema = _schema()
    rel = {"party": {**{c["name"]: 0.05 for c in schema.tables["party"]["columns"]}, "gender_cd": 0.6}}
    shown = _render(schema, ["party"], 2500, rel)
    assert len(shown["party"]) < 40 and "gender_cd" in shown["party"] and "party_id" in shown["party"]


def test_role_order_still_breaks_near_ties():
    schema = _schema()
    rel = {"party": {c["name"]: 0.2 for c in schema.tables["party"]["columns"]}}
    shown = _render(schema, ["party"], 2500, rel)
    assert "amt_00" in shown["party"] and "gender_cd" not in shown["party"]


def test_best_ranked_table_keeps_its_columns_longer_than_low_ranked_ones(monkeypatch):
    schema = _schema()
    monkeypatch.setattr(retriever, "CORE_CONTEXT_TABLES", 1)
    shown = _render(schema, ["party", "other1", "other2"], 1500, {})
    assert len(shown["party"]) > len(shown["other1"]) and len(shown["other1"]) == len(shown["other2"])


def test_equal_trimming_when_every_table_is_core(monkeypatch):
    schema = _schema()
    monkeypatch.setattr(retriever, "CORE_CONTEXT_TABLES", 3)
    shown = _render(schema, ["party", "other1", "other2"], 1500, {})
    assert len(shown["party"]) == len(shown["other1"]) == len(shown["other2"])


@pytest.fixture()
def wide_path(tmp_path):
    p = tmp_path / "wide.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE party (party_id INTEGER PRIMARY KEY, " + ", ".join(f"{n} REAL" for n in AMOUNTS) + ", "
                + ", ".join(f"{n} TEXT" for n in DATES) + ", gender_cd TEXT, locked_flag TEXT, segment_cd TEXT)")
    n = 1 + len(AMOUNTS) + len(DATES) + 3
    con.executemany(f"INSERT INTO party VALUES ({','.join('?' * n)})",
                    [(i, *[float(i)] * len(AMOUNTS), *["2025-01-01"] * len(DATES), "FM"[i % 2], "YN"[i % 3 == 0], ("MASS", "PRIV")[i % 2])
                     for i in range(1, 121)])
    con.commit()
    con.close()
    return str(p)


def test_column_relevance_covers_only_the_context_tables(manager, store, wide_path):
    build_index(manager, wide_path)
    idx = store.get_index(1, "k")
    from core.rag import embeddings
    qv = embeddings.provider_from_id(idx["embedder_id"]).embed_query("gender")
    rel = retriever._column_relevance(store, 1, idx["id"], qv, ["party"])
    assert set(rel) == {"party"} and max(rel["party"], key=rel["party"].get) == "gender_cd"
    assert retriever._column_relevance(store, 1, idx["id"], None, ["party"]) == {}
    assert retriever._column_relevance(store, 1, idx["id"], qv, ["nope"]) == {}
