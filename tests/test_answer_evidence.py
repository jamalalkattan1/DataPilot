"""Answer-evidence record (core/answer_evidence.py, ANSWER_EVIDENCE_CAPTURE; observability only, off by default).
Proves: identical answers with capture off and on (SQL, execution, warnings, results, attempts, model calls) on the main paths;
capture completeness; failure handling (a broken recorder never affects the answer); no result rows / credentials in the
record; per-request and per-tenant isolation; role-restricted columns never listed."""
import json
import threading

import pytest

from config import Config
from core import answer_evidence, text_to_sql
from core.rbac import Principal
from tests.conftest import FakeLLM, SessionStub, build_index

GOOD = ("SELECT c.first_name, SUM(p.amount) AS total FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
        "JOIN payments p ON p.order_id = o.order_id WHERE o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' "
        "GROUP BY c.customer_id ORDER BY total DESC")
Q = "Which customers spent the most money last year?"


def _run(manager, engine, schema, llm, question=Q, user_id=1, **kw):
    return text_to_sql.run_question(user_id=user_id, state=SessionStub(engine, schema), question=question, history=[],
                                    manager=manager, llm=llm, narrate=False, **kw)


def _visible(out):
    """Every user-visible / scored field of a PipelineResult except timings and the evidence record itself."""
    res = out.result or {}
    return {"status": out.status, "http": out.http_status, "sql": out.sql, "raw_sql": out.raw_sql, "error": out.error,
            "clarification": out.clarification, "warnings": list(out.warnings), "attempts": out.attempts,
            "rows": res.get("rows"), "columns": res.get("columns"), "row_count": res.get("row_count"),
            "narration": out.narration, "summary": out.summary, "candidates": out.candidates, "cache": out.cache,
            "rag": {k: v for k, v in (out.rag or {}).items() if k != "timings"}}


SCENARIOS = {
    "ok": (Q, lambda q, c: GOOD, None),
    "execution_error_then_repair": ("How many customers are there?", lambda q, c: "SELECT COUNT(*) FROM customers_typo",
                                    lambda q, c, sql, err: "SELECT COUNT(*) FROM customers"),
    "soft_finding_then_repair": ("How many orders are there?", lambda q, c: "SELECT COUNT(*) FROM orders WHERE order_date >= '2024-01-01'",
                                 lambda q, c, sql, err: "SELECT COUNT(*) FROM orders"),
    "model_clarification": ("Which ones are the best?", lambda q, c: "CLARIFICATION: Which measure defines the best customers?", None),
    "blocked_write": ("Delete all orders", lambda q, c: "DELETE FROM orders", lambda q, c, sql, err: "DELETE FROM orders"),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_capture_changes_nothing(manager, shop_path, monkeypatch, name):
    monkeypatch.setattr(Config, "AS_OF_DATE", "2026-06-30")
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, shop_path)
    q, gen, rep = SCENARIOS[name]
    outs, calls = [], []
    for flag in (False, True):
        monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", flag)
        llm = FakeLLM(gen, rep)
        out = _run(manager, engine, schema, llm, q)
        outs.append(out)
        calls.append(list(llm.calls))
        assert answer_evidence.current() is None                       # the record never outlives the request
    assert _visible(outs[0]) == _visible(outs[1]), name
    assert calls[0] == calls[1], name                                    # same model calls: no extra prompts, no extra repairs
    assert outs[0].evidence == {} and outs[1].evidence["final"]["status"] == outs[1].status


def test_record_is_complete_for_a_repaired_answer(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, shop_path)
    q, gen, rep = SCENARIOS["execution_error_then_repair"]
    out = _run(manager, engine, schema, FakeLLM(gen, rep), q)
    ev = out.evidence
    assert ev["schema_version"] == 1 and ev["retrieval"]["used"] and ev["retrieval"]["tables"]
    assert isinstance(ev["retrieval"]["columns"], dict) and "relationships" in ev["retrieval"]
    a0, a1 = ev["attempts"][0], ev["attempts"][1]
    assert a0["origin"] == "initial" and a0["outcome"] in ("fixable", "execution_error") and a0["rejected_at"] and a0["exception"]
    assert a1["origin"] == "repair" and a1["outcome"] == "executed" and a1["row_count"] == out.result["row_count"]
    assert a1["validated_sql"] == out.sql and a1["result_fingerprint"] and a1["columns"] == [str(c) for c in out.result["columns"]]
    assert ev["repairs"] and ev["repairs"][0]["error"]
    assert ev["final"]["status"] == "ok" and ev["final"]["attempts"] == out.attempts == 2
    assert set(ev["signals"]) >= {"retrieval", "selection", "joins", "aggregation_grouping", "business_rules", "date_time",
                                  "execution", "final_answer"}
    assert ev["signals"]["business_rules"]["enforcement"] == "not_implemented"
    assert ev["availability"]["not_exposed_by_the_pipeline"]


def test_every_warning_has_a_source(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, shop_path)
    q, gen, rep = SCENARIOS["soft_finding_then_repair"]
    out = _run(manager, engine, schema, FakeLLM(gen, rep), q)
    assert [w["text"] for w in out.evidence["warnings"]] == [w[:600] for w in out.warnings]
    assert all(w["source"] and w["how"] in ("instrumented", "derived") for w in out.evidence["warnings"])
    assert out.evidence["attempts"][0]["outcome"] == "soft_finding"
    assert "ungrounded_filter" in out.evidence["attempts"][0]["finding_sources_derived"]


def test_a_failing_recorder_never_affects_the_answer(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", False)
    ref = _visible(_run(manager, engine, schema, FakeLLM(lambda q, c: GOOD)))
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)

    def boom(self, *a, **k):
        raise RuntimeError("recorder bug")
    for name in ("retrieval", "attempt_begin", "attempt_ok", "mark", "tag", "joins"):
        monkeypatch.setattr(answer_evidence.Recorder, name, answer_evidence._guard(boom))
    out = _run(manager, engine, schema, FakeLLM(lambda q, c: GOOD))
    assert _visible(out) == ref and out.evidence["recorder_errors"]
    monkeypatch.setattr(answer_evidence.Recorder, "export", lambda self, o: (_ for _ in ()).throw(RuntimeError("export bug")))
    out2 = _run(manager, engine, schema, FakeLLM(lambda q, c: GOOD))
    assert _visible(out2) == ref and out2.evidence == {}
    monkeypatch.setattr(answer_evidence, "start", lambda **k: None)
    assert _visible(_run(manager, engine, schema, FakeLLM(lambda q, c: GOOD))) == ref


def test_no_result_rows_or_credentials_in_the_record(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)
    monkeypatch.setattr(Config, "AS_OF_DATE", "2026-06-30")
    engine, schema = build_index(manager, shop_path)
    out = _run(manager, engine, schema, FakeLLM(lambda q, c: GOOD))
    blob = json.dumps(out.evidence, default=str)
    names = {r.get("first_name") if isinstance(r, dict) else r[0] for r in out.result["rows"]}
    assert names and not any(n and f'"{n}"' in blob for n in names)       # row values never recorded
    assert all(set(h) == {"table", "column", "value_sha256"} for h in out.evidence["retrieval"].get("value_hits", []))
    assert answer_evidence._safe("postgresql://admin:S3cret@db.local/app failed") .count("S3cret") == 0


def test_isolation_between_concurrent_requests_and_tenants(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, shop_path)
    results, start = {}, threading.Barrier(2)

    def worker(uid, q, sql):
        start.wait()
        results[uid] = _run(manager, engine, schema, FakeLLM(lambda qq, c: sql), q, user_id=uid)
    t1 = threading.Thread(target=worker, args=(1, "How many customers are there?", "SELECT COUNT(*) FROM customers"))
    t2 = threading.Thread(target=worker, args=(2, "How many orders are there?", "SELECT COUNT(*) FROM orders"))
    t1.start(); t2.start(); t1.join(); t2.join()
    e1, e2 = results[1].evidence, results[2].evidence
    assert e1["user_id"] == 1 and e2["user_id"] == 2 and e1["tenant"] != e2["tenant"]
    assert "customers" in e1["question"] and "orders" in e2["question"]
    assert "customers" in e1["final"]["sql"].lower() and "orders" in e2["final"]["sql"].lower()
    assert answer_evidence.current() is None


def test_role_restricted_columns_are_never_listed(manager, shop_path, monkeypatch):
    from core import data_protection as dp
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    engine, schema = build_index(manager, shop_path)
    principal = Principal(user_id=1, tenant_id=7, roles=("r",), role_ids=(1,), permissions=frozenset(("query:run", "query:detail")),
                          clearance="public")
    prot = dp.ProtectionContext(principal, [], schema)
    out = _run(manager, engine, schema, FakeLLM(lambda q, c: "SELECT COUNT(*) FROM customers"), "How many customers are there?",
               protection=prot)
    visible = {(t.lower(), c["name"].lower()) for t, info in prot.visible_schema().tables.items() for c in info["columns"]}
    listed = {(t.lower(), c.lower()) for t, cs in out.evidence["retrieval"].get("columns", {}).items() for c in cs}
    assert listed <= visible and out.evidence["tenant"] == "7"
