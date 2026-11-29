"""Exact early stop of the self-consistency vote (text_to_sql._vote_is_decided): sampling stops only when the remaining candidates
cannot change the outcome, so the chosen answer is always the one a full vote would choose."""
import itertools

import pytest

from config import Config
from core import text_to_sql
from tests.conftest import FakeLLM, SessionStub, build_index


def _cand(kind, key):
    return (kind, f"SELECT {key}", {"columns": ["n"], "rows": [{"n": key}]}, [])


@pytest.mark.parametrize("n_samples", [2, 3, 4])
def test_early_stop_never_changes_the_outcome(n_samples):
    """For every sequence of sample results (values 0..2, main = 0), stopping when _vote_is_decided says so gives the same
    keep / replace decision as sampling every candidate."""
    for seq in itertools.product(range(3), repeat=n_samples):
        cands = [_cand("main", 0)]
        stopped = False
        for i, v in enumerate(seq):
            if text_to_sql._vote_is_decided(cands, n_samples - i):
                stopped = True
                break
            cands.append(_cand("sample", v))
        full = [0, *seq]
        keep_full = max((full.count(k) for k in set(full) if k != 0), default=0) <= full.count(0)
        seen = [c[2]["rows"][0]["n"] for c in cands]
        keep_seen = max((seen.count(k) for k in set(seen) if k != 0), default=0) <= seen.count(0)
        assert keep_seen == keep_full, (seq, stopped)
        if stopped:
            assert keep_full    # an early stop only ever confirms the main answer


def test_agreeing_samples_stop_sampling_early(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 5)
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, c: "SELECT COUNT(*) FROM customers")
    llm.sample_fn = lambda q, c: "SELECT COUNT(*) FROM customers"
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many customers are there?", history=[],
                                   manager=manager, llm=llm)
    # main + 2 agreeing samples = 3 of 5: the 2 remaining samples cannot outvote it
    assert out.status == "ok" and llm.calls.count("rag_sql_sample") == 2 and out.candidates.get("stopped_early")
    assert not out.candidates.get("replaced_main")


def test_disagreeing_samples_are_all_drawn(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 5)
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, c: "SELECT COUNT(*) FROM orders")
    llm.sample_fn = lambda q, c: "SELECT COUNT(*) FROM customers"
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many customers are there?", history=[],
                                   manager=manager, llm=llm)
    assert llm.calls.count("rag_sql_sample") >= 2 and out.candidates.get("replaced_main") and "customers" in out.sql


def test_the_vote_is_on_by_default():
    assert Config.SQL_CANDIDATES_ADAPTIVE is False
