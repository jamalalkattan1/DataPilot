import pytest

from config import Config
from core import db_connector, query_executor, text_to_sql
from core.rag import embeddings
from core.rag.vector_store import VectorStore
from tests.conftest import FakeLLM, SessionStub, build_index

GOOD_SPEND = ("SELECT c.first_name, SUM(p.amount) AS total FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
              "JOIN payments p ON p.order_id = o.order_id WHERE o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' "
              "GROUP BY c.customer_id ORDER BY total DESC")
Q = "Which customers spent the most money last year?"


def run(manager, engine, schema, llm, question=Q, **kw):
    return text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=question, history=[],
                                    manager=manager, llm=llm, **kw)


# I1 (DATE_SCOPE_CHECKS): with the flag on, a question naming a period answered from a table with a single date column carries
# exactly one disclosure that the column's business meaning was not verified (I1_SPEC rev. 3, section 3.2); nothing else changes.
ONLY_DATE_NOTE = ("Date note: 'last year' was applied to orders.order_date, the only date column of orders; its business meaning "
                  "was not verified. Range from 2025-01-01 (inclusive), to 2026-01-01 (exclusive).")


@pytest.mark.parametrize("date_scope", [False, True], ids=["date_scope_off", "date_scope_on"])
def test_rag_context_is_retrieved_before_generation_and_used(manager, shop_path, monkeypatch, date_scope):
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", date_scope)
    monkeypatch.setattr(Config, "AS_OF_DATE", "2026-06-30")     # "last year" = 2025, the range GOOD_SPEND filters
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, ctx: GOOD_SPEND)
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and out.result["row_count"] > 0 and out.attempts == 1
    assert llm.calls == ["rag_sql"] and out.rag["used"] and {"customers", "orders"} <= set(out.rag["tables"])
    ctx = llm.contexts[0]
    assert "TABLE customers" in ctx and "VERIFIED foreign key: orders.customer_id = customers.customer_id" in ctx
    assert out.sql.endswith(f"LIMIT {Config.MAX_RESULT_ROWS}") and out.usage["calls"] == 1
    assert out.warnings == ([ONLY_DATE_NOTE] if date_scope else []), out.warnings
    assert out.timings_ms["retrieval"] >= 0 and out.narration


@pytest.mark.parametrize("date_scope", [False, True], ids=["date_scope_off", "date_scope_on"])
def test_no_date_disclosure_without_a_period_in_the_question(manager, shop_path, monkeypatch, date_scope):
    """The I1 disclosure appears only when the question names a period: same SQL, no period -> no warning in either mode."""
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", date_scope)
    engine, schema = build_index(manager, shop_path)
    sql = GOOD_SPEND.replace("WHERE o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01' ", "")
    out = run(manager, engine, schema, FakeLLM(lambda q, ctx: sql), question="Which customers spent the most money?")
    assert out.status == "ok" and out.warnings == [], out.warnings


def test_context_excludes_unrelated_tables_in_large_database(manager, large_path):
    engine, schema = build_index(manager, large_path)
    llm = FakeLLM(lambda q, ctx: GOOD_SPEND)
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and len(llm.contexts[0]) < 0.25 * len(schema.schema_text)
    assert "cfg_" not in llm.contexts[0] and "log_" not in llm.contexts[0]


def test_insufficient_evidence_asks_instead_of_generating(manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM()
    out = run(manager, engine, schema, llm, question="xyzzy plugh quux")
    assert out.status == "clarification" and "couldn't find" in out.clarification and llm.calls == []


def test_llm_can_request_clarification(manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    out = run(manager, engine, schema, FakeLLM(lambda q, c: "CLARIFICATION: Do you mean billing city or shipping city?"),
              question="which city has the most orders")
    assert out.status == "clarification" and "shipping city" in out.clarification and out.result is None


@pytest.mark.parametrize("bad", ["DROP TABLE customers", "DELETE FROM orders", "SELECT 1; DELETE FROM orders",
                                 "UPDATE customers SET city = 'x'", "SELECT pg_sleep(5)"])
def test_unsafe_sql_is_blocked_and_never_repaired(manager, fresh_db, bad):
    engine, schema = build_index(manager, fresh_db)
    llm = FakeLLM(lambda q, c: bad, repair_fn=lambda *a: pytest.fail("unsafe SQL must not be repaired"))
    out = run(manager, engine, schema, llm)
    assert out.status == "blocked" and out.http_status == 400 and out.result is None
    assert query_executor.execute_query(engine, "SELECT COUNT(*) n FROM customers")["rows"][0]["n"] == 60


def test_unknown_column_triggers_one_sanitised_repair(manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    errors = []

    def repair(question, context, failed, error):
        errors.append(error)
        return GOOD_SPEND

    llm = FakeLLM(lambda q, c: GOOD_SPEND.replace("p.amount", "p.amt"), repair_fn=repair)
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and out.attempts == 2 and llm.calls == ["rag_sql", "repair"]
    assert "amt" in errors[0] and shop_path not in errors[0] and "sqlite:" not in errors[0]


def test_repair_is_bounded(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "SQL_MAX_REPAIR_ATTEMPTS", 1)
    llm = FakeLLM(lambda q, c: "SELECT nope FROM customers", repair_fn=lambda *a: "SELECT nope2 FROM customers")
    out = run(manager, engine, schema, llm)
    assert out.status == "blocked" and llm.calls.count("repair") == 1 and "unknown or ambiguous column" in out.error


def test_repair_commentary_is_not_shown_as_a_clarification(manager, shop_path):
    # Seen live with a 3 B local model: the repair reply used the clarification channel to explain the SQL error.
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, c: "SELECT nope FROM customers",
                  repair_fn=lambda *a: "CLARIFICATION: The error indicates that the column 'nope' is not recognized in the query.")
    out = run(manager, engine, schema, llm)
    assert out.status == "error" and not out.clarification and "could not produce a valid query" in out.error


def test_a_real_question_from_the_repair_step_is_still_a_clarification(manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, c: "SELECT nope FROM customers",
                  repair_fn=lambda *a: "CLARIFICATION: Do you mean money paid by card or the order totals?")
    out = run(manager, engine, schema, llm)
    assert out.status == "clarification" and out.clarification.startswith("Do you mean")


def test_join_without_matching_values_is_rejected(manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    bad = "SELECT c.first_name FROM customers c JOIN orders o ON o.status = c.city"
    llm = FakeLLM(lambda q, c: bad, repair_fn=lambda *a: "SELECT first_name FROM customers")
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and out.attempts == 2


def test_join_not_backed_by_fk_is_allowed_with_warning(manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    sql = "SELECT c.first_name, o.status FROM customers c JOIN orders o ON o.order_id = c.customer_id"
    # cycle 3: a join between differently named columns with no known relationship gets one repair round; when the model keeps
    # it, the answer is still given (not refused) and flagged for review
    out = run(manager, engine, schema, FakeLLM(lambda q, c: sql, repair_fn=lambda *a: sql))
    assert out.status == "ok" and any("not a declared foreign key" in w for w in out.warnings)
    assert any(w.startswith("Check this answer") for w in out.warnings)


def test_inferred_relationship_use_is_flagged(manager, obf_bare_path):
    engine, schema = build_index(manager, obf_bare_path)
    sql = ("SELECT c.CST_NM, SUM(o.AMT_01) t FROM TBL_CST_MST c JOIN TBL_ORD_HDR o ON o.CST_NO = c.CST_NO "
           "GROUP BY c.CST_NM ORDER BY t DESC")
    out = run(manager, engine, schema, FakeLLM(lambda q, c: sql))
    assert out.status == "ok" and any("inferred (unverified) relationship" in w for w in out.warnings)


def test_database_level_errors_are_reported_safely(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "EXPLAIN_VALIDATION", False)
    monkeypatch.setattr(Config, "SQL_MAX_REPAIR_ATTEMPTS", 0)
    monkeypatch.setattr(query_executor, "execute_query",
                        lambda *a, **k: (_ for _ in ()).throw(query_executor.ExecutionError("connection to /srv/x.db lost")))
    out = run(manager, engine, schema, FakeLLM(lambda q, c: "SELECT 1 FROM customers"))
    assert out.status == "error" and out.http_status == 400 and out.error.startswith("Database error:")


def test_index_not_ready_small_schema_uses_full_schema_with_warning(manager, shop_path, store):
    engine, schema = build_index(manager, shop_path)
    store.update_index(1, store.get_index(1, "k")["id"], status="running")
    llm = FakeLLM(lambda q, c: GOOD_SPEND)
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and llm.calls == ["legacy_sql"] and not out.rag["used"]
    assert any("not ready" in w for w in out.warnings)


def test_index_not_ready_large_schema_returns_status(manager, shop_path, store, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "LEGACY_FULL_SCHEMA_MAX_TABLES", 3)
    row = store.get_index(1, "k")
    store.update_index(1, row["id"], status="running", progress=0.42, message="Embedding")
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=Q, history=[],
                                   manager=_Running(manager), llm=FakeLLM())
    assert out.status == "indexing" and out.http_status == 409 and "42%" in out.error


class _Running:
    def __init__(self, inner):
        self.inner, self.store = inner, inner.store

    def refresh_if_stale(self, user_id, key, engine, schema, **kw):
        return schema, self.inner.public_status(self.store.get_index(user_id, key), schema.fingerprint, user_id, key) | {"state": "running", "progress": 0.42, "message": "Embedding"}

    def status(self, *a, **k):
        return {"state": "running", "progress": 0.42, "message": "Embedding"}


def test_schema_change_blocks_stale_index_use(manager, fresh_db, monkeypatch):
    engine, schema = build_index(manager, fresh_db)
    with engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE customers ADD COLUMN vip INTEGER")
    state = SessionStub(engine, schema)
    llm = FakeLLM(lambda q, c: "SELECT vip FROM customers")
    out = text_to_sql.run_question(user_id=1, state=state, question="customers vip flag", history=[], manager=manager, llm=llm)
    assert state.schema.fingerprint != schema.fingerprint
    assert out.status == "ok"
    assert out.rag.get("index_state") in ("running", "ready")


def test_vector_store_failure_degrades_to_full_schema(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(VectorStore, "search_keywords", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")))
    llm = FakeLLM(lambda q, c: GOOD_SPEND)
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and llm.calls == ["legacy_sql"]
    assert any("Semantic retrieval failed" in w for w in out.warnings)


def test_embedding_outage_at_query_time_still_answers(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(embeddings.LocalHashEmbeddings, "embed_query",
                        lambda self, t: (_ for _ in ()).throw(embeddings.EmbeddingError("down")))
    llm = FakeLLM(lambda q, c: GOOD_SPEND)
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and out.rag["mode"] == "keyword-only" and llm.calls == ["rag_sql"]
    assert any("Semantic (vector) search was unavailable" in w for w in out.warnings)


def test_llm_outage_propagates_for_the_caller_to_report(manager, shop_path):
    engine, schema = build_index(manager, shop_path)

    def down(q, c):
        raise RuntimeError("LLM service unavailable")

    with pytest.raises(RuntimeError, match="unavailable"):
        run(manager, engine, schema, FakeLLM(down))


def test_rag_can_be_disabled_and_legacy_path_is_unchanged(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "RAG_ENABLED", False)
    llm = FakeLLM(lambda q, c: "SELECT first_name FROM customers")
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and llm.calls == ["legacy_sql"] and llm.contexts[0] == schema.schema_text
    assert out.rag == {"used": False}


def test_row_cap_and_read_only_enforced_end_to_end(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "MAX_RESULT_ROWS", 7)
    out = run(manager, engine, schema, FakeLLM(lambda q, c: "SELECT order_id FROM orders"))
    assert out.result["row_count"] == 7


@pytest.mark.parametrize("question,sql,refused", [
    ("How many orders will we get next month?", "SELECT COUNT(*) FROM orders WHERE order_date >= '2999-01-01'", True),
    ("Forecast revenue for next year", "SELECT SUM(amount) FROM payments WHERE 1 = 0", True),
    ("How many orders will we get next month?", "SELECT COUNT(*) FROM orders", False),  # recorded rows: answered
    ("How many orders were placed last month?", "SELECT COUNT(*) FROM orders WHERE order_date >= '2999-01-01'", False),
])
@pytest.mark.parametrize("date_scope", [False, True], ids=["date_scope_off", "date_scope_on"])
def test_a_future_question_without_recorded_data_is_not_answered_as_a_forecast(manager, shop_path, monkeypatch, question, sql,
                                                                                refused, date_scope):
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import text_to_sql
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", date_scope)
    monkeypatch.setattr(Config, "AS_OF_DATE", "2025-12-15")
    engine, schema = build_index(manager, shop_path)
    # I1: with the flag on, "last month" filtered from 2999-01-01 is a date-boundary finding; the repair answers with the period
    # the question names (last month before 2025-12-15 = November 2025). The forecast decision itself must not change.
    repaired = "SELECT COUNT(*) FROM orders WHERE order_date >= '2025-11-01' AND order_date < '2025-12-01'"
    llm = FakeLLM(lambda q, c: sql, repair_fn=lambda q, c, failed, err: repaired)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=question, history=[], manager=manager,
                                   llm=llm)
    assert (out.status == "clarification" and "does not forecast" in out.clarification) is refused
    boundary = date_scope and "last month" in question and "2999" in sql
    assert ("repair" in llm.calls) is boundary
    if boundary:
        assert out.status == "ok" and out.sql.startswith(repaired) and out.result["rows"][0][next(iter(out.result["rows"][0]))] > 0


def test_a_business_term_the_database_does_not_define_is_disclosed(manager, shop_path, monkeypatch):
    from config import Config
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import business_rules, text_to_sql
    engine, schema = build_index(manager, shop_path)
    state = SessionStub(engine, schema)
    state.connection_key = "k"
    llm = FakeLLM(lambda q, c: "SELECT customer_id, SUM(amount) FROM payments p JOIN orders o ON o.order_id = p.order_id GROUP BY customer_id")
    out = text_to_sql.run_question(user_id=1, state=state, question="Which customers have the highest exposure?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "ok" and any("Not defined in this database: 'exposure'" in w for w in out.warnings), out.warnings
    business_rules.get_store().upsert("user:1", "k", "exposure", "total paid amount per customer", ["payments"], 1, kind="term")
    out = text_to_sql.run_question(user_id=1, state=state, question="Which customers have the highest exposure?", history=[],
                                   manager=manager, llm=llm)
    assert not any("Not defined" in w for w in out.warnings)


def test_question_time_limit_stops_further_candidates_and_repairs(manager, shop_path, monkeypatch):
    from config import Config
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "QUESTION_DEADLINE_SECONDS", 0.0)
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 5)
    llm = FakeLLM(lambda q, c: GOOD_SPEND)
    out = run(manager, engine, schema, llm)
    assert out.status == "ok" and llm.calls.count("rag_sql") == 1        # no further candidates after the limit
    assert any("time limit" in w for w in out.warnings)
    repairs = []
    llm = FakeLLM(lambda q, c: GOOD_SPEND.replace("p.amount", "p.amt"), repair_fn=lambda *a: repairs.append(1) or GOOD_SPEND)
    out = run(manager, engine, schema, llm)
    assert out.status != "ok" and repairs == [] and any("time limit" in w for w in out.warnings)


def test_narration_is_told_when_the_result_was_cut_off(manager, shop_path, monkeypatch):
    from config import Config
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "MAX_RESULT_ROWS", 7)
    llm = FakeLLM(lambda q, c: "SELECT order_id FROM orders")
    out = run(manager, engine, schema, llm, question="List the orders")
    assert out.result["truncated"] and llm.narrated_truncated is True


def test_narration_prompt_asks_for_business_words_exact_numbers_and_at_least_n(monkeypatch):
    from core import llm_engine
    seen = []
    monkeypatch.setattr(llm_engine, "_generate", lambda p: seen.append(p) or "ok")
    llm_engine.generate_narration("Which loans are overdue?", ["ln_id"], [{"ln_id": 1}], 500, truncated=True)
    llm_engine.generate_narration("Total balance?", ["total"], [{"total": 29492730.66}], 1)
    assert "In 1-4 plain sentences" in seen[0] and "Never mention SQL, tables, column names" in seen[0]
    assert 'say "at least 500"' in seen[0] and "The result is complete." in seen[1] and "exactly as they are written" in seen[1]


def test_a_forecast_question_gets_the_plain_statement_not_the_models_rewording(manager, shop_path):
    engine, schema = build_index(manager, shop_path)
    out = run(manager, engine, schema, FakeLLM(lambda q, c: "CLARIFICATION: What data only covers recorded history?"),
              question="What will next year's revenue be?")
    assert out.status == "clarification" and "does not forecast" in out.clarification
