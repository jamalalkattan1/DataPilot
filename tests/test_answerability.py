"""Questions that ask FOR something the database does not record are declined with the reason (core/answerability.py)."""
import pytest

from core import answerability as A

KNOWN = 1.0
NONE = 0.0


@pytest.mark.parametrize("question, target", [
    ("Which doctor has the best patient reviews?", "patient reviews"),
    ("What is the credit score of each corporate customer?", "credit score"),
    ("How satisfied are customers with delivery speed?", "satisfied"),
    ("Which warehouse zone has the highest temperature?", "temperature"),
    ("Which loan officer approved the most loans?", "loan officer"),
    ("How many patients are allergic to penicillin?", "allergic to penicillin"),
    ("How many orders were placed last month?", ""),
])
def test_target_of_a_question(question, target):
    assert A.target_of(question) == target


@pytest.mark.parametrize("question, evidence, declined", [
    ("Which doctor has the best patient reviews?", {"patient": KNOWN, "reviews": NONE}, True),
    ("Which doctor has the best patient reviews?", {"patient": KNOWN, "reviews": KNOWN}, False),   # a reviews table exists
    ("What is the average customer satisfaction rating per branch?", {"customer": KNOWN, "satisfaction": NONE, "rating": NONE}, True),
    ("Which driver has the best safety record?", {"safety": NONE, "record": NONE}, True),          # generic head: the modifier decides
    ("Which driver has the best safety record?", {"safety": KNOWN, "record": NONE}, False),
    ("What is the average age of our subscribers?", {"age": NONE}, True),                           # short words are checked too
    ("Which loan officer approved the most loans?", {"loan": KNOWN, "officer": NONE}, True),
    ("Which customers have the highest exposure?", {"exposure": NONE}, False),                      # quantity noun: answer + disclose
    ("Which corporate customers have the highest total loan exposure?", {"loan": KNOWN, "exposure": NONE}, False),
    ("What is the total ledger balance by currency?", {"ledger": KNOWN, "balance": KNOWN}, False),
    ("How many customers have active credit cards?", {"active": KNOWN, "credit": KNOWN, "cards": KNOWN}, False),
])
def test_only_an_unexplained_target_is_declined(question, evidence, declined):
    verdict = A.assess(question, evidence)
    assert bool(verdict) is declined
    if verdict:
        assert verdict["missing"] and "does not appear to record" in verdict["reason"]


@pytest.mark.parametrize("question, target", [
    ("Which inspector is the friendliest?", "friendliest"),          # qualitative superlative: the quality asked about
    ("Which tenant is the noisiest neighbour?", "noisiest"),
    ("Which customer is the oldest?", "customer"),                   # measurable (age / dates): only the subject is checked
    ("Which branch is the busiest?", "branch"),
])
def test_superlative_targets(question, target):
    assert A.target_of(question) == target


@pytest.mark.parametrize("question, evidence", [
    ("What is the percentage of loans that are overdue?", {"percentage": NONE}),
    ("What was the growth rate of the total amount of loans?", {"growth": NONE, "rate": NONE}),
    ("What is the distribution of deposit accounts by customer segment?", {"distribution": NONE}),
    ("Which element is the least numerous in non-carcinogenic molecules?", {"numerous": NONE}),
    ("What was the gas consumption peak month for SME customers?", {"gas": KNOWN, "peak": NONE, "month": NONE}),
])
def test_computed_measures_are_answered_not_declined(question, evidence):
    assert A.assess(question, evidence) is None


def test_generic_heads_defer_to_the_word_that_carries_the_meaning():
    assert A.assess("What is the blood type distribution of our patients?", {"blood": NONE, "type": KNOWN, "distribution": NONE})
    assert A.assess("What is the blood type distribution of our patients?", {"blood": KNOWN, "type": KNOWN}) is None
    assert A.assess("What is the average customer satisfaction rating per branch?", {"customer": KNOWN, "satisfaction": 0.35})


def test_module_patterns_contain_word_boundaries_not_control_characters():
    import inspect
    assert "\x08" not in inspect.getsource(A)


def test_terms_the_organisation_defined_and_stored_values_are_not_missing():
    q = "Which doctor has the best patient reviews?"
    assert A.assess(q, {"patient": KNOWN, "reviews": NONE}, defined_terms={"patient reviews"}) is None
    assert A.assess("How many patients are allergic to penicillin?", {"allergic": NONE, "penicillin": NONE},
                    value_words={"allergic", "penicillin"}) is None


def test_the_pipeline_declines_with_the_reason_before_generating(manager, shop_path):
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import text_to_sql
    engine, schema = build_index(manager, shop_path)
    state = SessionStub(engine, schema)
    state.connection_key = "k"
    llm = FakeLLM(lambda q, c: "SELECT customer_id FROM customers")
    out = text_to_sql.run_question(user_id=1, state=state, question="Which customers have the best credit score?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "clarification" and "does not appear to record" in out.clarification and llm.calls == []
    assert "Business terms" in out.clarification
    out = text_to_sql.run_question(user_id=1, state=state, question="Which customers spent the most money last year?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "ok" and llm.calls == ["rag_sql"]


def test_post_modified_quantity_is_answered_not_declined():
    """Regression (dev D30): 'quantity on hand' asks for a quantity; 'hand' is a post-modifier, not the target's head."""
    from core import answerability
    assert answerability.assess("What was the average quantity on hand per warehouse on the most recent stock snapshot?", {}) is None
    assert answerability.assess("What is the credit score of each corporate customer?", {})["missing"] == ["score"]
