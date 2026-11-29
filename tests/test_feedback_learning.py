import pytest

from core import feedback, text_to_sql
from core.feedback import ConflictError, FeedbackStore, analyze_root_cause
from tests.conftest import FakeLLM, SessionStub, build_index, connect

Q = "Which customers spent the most money last year?"
PARAPHRASE = "who are the top spending clients in the previous year"
GOOD = ("SELECT c.first_name, SUM(p.amount) AS total FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
        "JOIN payments p ON p.order_id = o.order_id WHERE o.status <> 'cancelled' GROUP BY c.customer_id ORDER BY total DESC")
BAD = "SELECT first_name FROM customers"


@pytest.fixture()
def fstore(tmp_path):
    return FeedbackStore(str(tmp_path / "fb.db"))


@pytest.fixture()
def schema(shop_path):
    return connect(shop_path)[1]


def _learn(fstore, schema, user=1, key="k", question=Q, sql=GOOD):
    fb = fstore.submit(user, key, question=question, sql=BAD, rating="incorrect", corrected_sql=sql, schema=schema)
    return fstore.confirm(user, fb["id"], schema=schema)


def test_root_cause_names_the_difference():
    assert analyze_root_cause(BAD, GOOD)["category"] == "wrong_table"
    assert analyze_root_cause("SELECT amount FROM payments", "SELECT SUM(amount) FROM payments")["category"] == "wrong_aggregation"
    assert analyze_root_cause("SELECT * FROM orders WHERE status='a'", "SELECT * FROM orders WHERE status='b'")["category"] == "wrong_filter"


def test_unsafe_corrected_sql_is_rejected(fstore, schema):
    with pytest.raises(ValueError, match="safety validator"):
        fstore.submit(1, "k", question=Q, sql=BAD, rating="incorrect", corrected_sql="DELETE FROM orders", schema=schema)


def test_unknown_rating_is_rejected(fstore):
    with pytest.raises(ValueError):
        fstore.submit(1, "k", question=Q, sql=BAD, rating="great")


def test_nothing_is_learned_before_confirmation(fstore, schema):
    fstore.submit(1, "k", question=Q, sql=BAD, rating="incorrect", corrected_sql=GOOD, schema=schema)
    assert fstore.lookup(1, "k", Q, schema=schema)["examples"] == []
    assert fstore.metrics(1, "k")["feedback_by_status"] == {"open": 1}


def test_confirmed_correction_survives_restart_and_matches_paraphrase(tmp_path, schema):
    path = str(tmp_path / "restart.db")
    mem = _learn(FeedbackStore(path), schema)
    reopened = FeedbackStore(path)
    found = reopened.lookup(1, "k", PARAPHRASE, schema=schema)
    assert [e["id"] for e in found["examples"]] == [mem["id"]]
    assert found["examples"][0]["provenance"]["confirmed_by_user"] == 1


def test_unrelated_question_does_not_match(fstore, schema):
    _learn(fstore, schema)
    assert fstore.lookup(1, "k", "How many employees work in each department?", schema=schema)["examples"] == []


def test_corrections_are_isolated_by_user_and_database(fstore, schema):
    mem = _learn(fstore, schema, user=1, key="bank_a")
    assert fstore.lookup(2, "bank_a", Q, schema=schema)["examples"] == []
    assert fstore.lookup(1, "bank_b", Q, schema=schema)["examples"] == []
    assert fstore.get_memory(2, mem["id"]) is None
    assert fstore.reverse(2, mem["id"]) is False
    assert fstore.lookup(1, "bank_a", Q, schema=schema)["examples"]


def test_contradiction_requires_explicit_replacement_and_keeps_history(fstore, schema):
    first = _learn(fstore, schema)
    other = GOOD.replace("<> 'cancelled'", "= 'delivered'")
    fb = fstore.submit(1, "k", question=Q, sql=GOOD, rating="partial", corrected_sql=other, schema=schema)
    with pytest.raises(ConflictError):
        fstore.confirm(1, fb["id"], schema=schema)
    second = fstore.confirm(1, fb["id"], schema=schema, replace_conflict=True)
    assert second["version"] == 2 and fstore.get_memory(1, first["id"])["status"] == "superseded"
    assert [e["id"] for e in fstore.lookup(1, "k", Q, schema=schema)["examples"]] == [second["id"]]
    assert [h["action"] for h in fstore.history(1, second["id"])] == ["created", "superseded", "created"]


def test_reversed_correction_is_no_longer_applied(fstore, schema):
    mem = _learn(fstore, schema)
    assert fstore.reverse(1, mem["id"], "wrong rule")
    assert fstore.lookup(1, "k", Q, schema=schema)["examples"] == []
    assert fstore.get_memory(1, mem["id"])["status"] == "reversed"


def test_update_creates_new_version(fstore, schema):
    mem = _learn(fstore, schema)
    new = fstore.update(1, mem["id"], payload={"question": Q, "sql": GOOD + " LIMIT 5"}, schema=schema)
    assert new["version"] == 2 and fstore.get_memory(1, mem["id"])["status"] == "superseded"


def test_stale_example_is_not_offered_when_schema_changed(fstore, schema):
    _learn(fstore, schema)
    schema.tables.pop("payments")
    assert fstore.lookup(1, "k", Q, schema=schema)["examples"] == []


def test_terminology_and_notes_are_scoped_and_rendered(fstore, schema):
    fb = fstore.submit(1, "k", question="active customers", sql="", rating="incorrect", comment="'active' is unclear")
    fstore.confirm(1, fb["id"], schema=schema, kind="terminology", subject="active customer",
                   definition="a customer with at least one order in the last 90 days")
    found = fstore.lookup(1, "k", "how many active customers do we have", schema=schema)
    assert "90 days" in fstore.render_prompt_section(found)
    assert fstore.lookup(1, "other", "how many active customers do we have", schema=schema)["notes"] == []


def test_comment_secrets_are_redacted(fstore):
    fb = fstore.submit(1, "k", question=Q, sql=BAD, rating="incorrect", comment="password=hunter2 mysql://u:pw@host/db")
    assert "hunter2" not in fb["comment"] and "pw@host" not in fb["comment"]


def test_pipeline_uses_confirmed_example_after_restart(manager, shop_path, tmp_path):
    engine, schema = build_index(manager, shop_path)
    live = lambda q, ctx: GOOD if "Verified SQL" in ctx else BAD

    def ask(question):
        llm = FakeLLM(live)
        return text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=question, history=[],
                                        manager=manager, llm=llm)

    before = ask(PARAPHRASE)
    assert before.status == "ok" and "SUM" not in before.sql.upper()
    _learn(feedback.get_store(), schema)
    feedback._STORE = None
    after = ask(PARAPHRASE)
    assert "SUM" in after.sql.upper() and after.rag.get("learned")
    other_user = text_to_sql.run_question(user_id=2, state=SessionStub(engine, schema), question=PARAPHRASE, history=[],
                                          manager=manager, llm=FakeLLM(live))
    assert "SUM" not in other_user.sql.upper()


def test_rejected_relationship_is_excluded_from_retrieval(fstore):
    fstore.add_memory(1, "k", kind="relationship_reject", subject="a.x=b.y",
                      payload={"child_table": "a", "child_column": "x", "parent_table": "b", "parent_column": "y"})
    ov = fstore.relationship_overrides(1, "k")
    assert ("a", "x", "b", "y") in ov["reject"]
    assert fstore.relationship_overrides(2, "k")["reject"] == set()
