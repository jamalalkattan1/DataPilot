"""2026-11-19: question shapes the answerability pre-check declined although they ask for something the data does hold.
Each case failed before the fix (the head was mis-read). Must-decline cases stay declined."""
import pytest

from core import answerability as A

NO_EVIDENCE: dict = {}


@pytest.mark.parametrize("question", [
    "What is the total settled value per crop?",                      # 'value' is the head; 'settled' only qualifies it
    "Which buyer country received the largest total shipped net tonnage?",   # a unit of measure is a quantity
    "Which storage site received the highest total accepted tonnage of canola?",
    "How many members own more than 2 parcels?",                       # a counting threshold, not a possessed attribute
    "How many customers own at least 3 cars?",
])
def test_measures_units_and_thresholds_are_attempted(question):
    assert A.assess(question, NO_EVIDENCE) is None


def test_a_trailing_participle_is_not_the_head():
    q = "What is the average inspection score given by each agronomist?"
    v = A.assess(q, NO_EVIDENCE)
    assert v is not None and v["missing"] == ["score"]               # the head is checked, not 'given'
    assert A.assess(q, {"score": 1.0}) is None                        # and a 'score' column explains it


@pytest.mark.parametrize("question, missing", [
    ("Which contractor has the best reputation among clients?", "reputation"),
    ("What is the email address of each member?", "address"),
    ("What is the credit rating of each buyer?", "credit"),
    ("What salary does each staff member earn?", "salary"),
    ("What is the carbon footprint of each region?", "footprint"),
    ("Which project manager is the most experienced?", "experienced"),  # a one-word -ed target is kept
])
def test_unrecorded_attributes_are_still_declined(question, missing):
    v = A.assess(question, NO_EVIDENCE)
    assert v is not None and v["missing"] == [missing]


def test_a_measurement_head_is_checked_through_its_modifier():
    # 2026-11-20: stripping 'recorded' left 'reading' as the head, and the question was declined although an odometer column exists
    q = "What is the highest odometer reading recorded for each make?"
    assert A.assess(q, {"odometer": 0.9}) is None                       # the measured thing is in the data: attempted
    v = A.assess("What is the highest blood pressure reading recorded for each patient?", NO_EVIDENCE)
    assert v is not None and v["missing"] == ["pressure"]              # nothing recorded: still declined, on the modifier
