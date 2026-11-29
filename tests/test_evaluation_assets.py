import pytest

from core import query_executor
from core.sql_validator import validate_query
from evaluation.cases import CASE_SETS
from tests.conftest import connect


@pytest.mark.parametrize("name,fixture", [("shop", "shop_path"), ("obfuscated", "obf_path"),
                                          ("obfuscated_no_constraints", "obf_bare_path"), ("large", "large_path")])
def test_gold_annotations_match_the_database(request, name, fixture):
    engine, schema = connect(request.getfixturevalue(fixture))
    lower = {t.lower(): t for t in schema.tables}
    for case in CASE_SETS[name]:
        for group in case.tables:
            assert any(t in schema.tables for t in group), (case.question, group)
        for group in case.columns:
            assert any(c.split(".")[0] in schema.tables and c.split(".")[1] in
                       {col["name"] for col in schema.tables[c.split(".")[0]]["columns"]} for c in group), (case.question, group)
        vq = validate_query(case.sql, schema=schema, max_rows=1000)
        assert query_executor.execute_query(engine, vq.sql, 10)["row_count"] >= 1, case.question


def test_live_eval_code_version_tracks_engine_source(tmp_path, monkeypatch):
    # Every live-eval case row records this hash, so a run resumed across code changes shows mixed versions instead of hiding them.
    from evaluation.live_llm import run_live_eval as rle
    for rel, text in (("config.py", "A = 1\n"), ("core/x.py", "def f():\n    return 1\n"), ("evaluation/live_llm/h.py", "B = 2\n")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(text.encode())
    monkeypatch.setattr(rle, "ROOT", str(tmp_path))
    v1 = rle.code_version()
    assert len(v1) == 12 and v1 == rle.code_version()
    (tmp_path / "core/x.py").write_bytes(b"def f():\r\n    return 1\r\n")  # line endings alone do not change the version
    assert rle.code_version() == v1
    (tmp_path / "core/x.py").write_bytes(b"def f():\n    return 2\n")
    assert rle.code_version() != v1


def test_benchmarks_never_answer_from_the_query_cache_unless_asked(tmp_path, monkeypatch):
    """Cycle 5 found a run whose answers came largely from a persistent query cache filled by earlier runs."""
    from config import Config
    from core import llm_engine
    from evaluation.live_llm import run_live_eval, suites as S
    # run() in oracle mode patches process-wide state (the model call, row cap, as-of date); register the originals with
    # monkeypatch so they are restored after this test - otherwise every later test talks to the reference-SQL stub
    monkeypatch.setattr(llm_engine, "_generate", llm_engine._generate)
    for attr in ("MAX_RESULT_ROWS", "AS_OF_DATE", "QUERY_CACHE_ENABLED", "LLM_PROVIDER"):
        monkeypatch.setattr(Config, attr, getattr(Config, attr))
    monkeypatch.setattr(Config, "QUERY_CACHE_ENABLED", True)
    monkeypatch.delenv("DATAPILOT_EVAL_QUERY_CACHE", raising=False)
    res = run_live_eval.run([S.suites()[0]], 11, str(tmp_path / "out"), True, max_questions=2)
    assert Config.QUERY_CACHE_ENABLED is False and res["config"]["QUERY_CACHE_ENABLED"] is False
