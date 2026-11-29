"""Over-abstention by DataPilot's own gates (banking full run, 2026-11-22).

RC-11 'closing balance' on a statement's CLS_BAL was refused as an unknown balance kind: the kinds known were ledger / available /
      current only. A period balance (closing, opening, previous ...) is accepted when the question names it and the column's
      abbreviation spells it; an unstated kind still asks.
RC-12 'total current balance owed' was declined on 'owed' (a 4-letter participle was not read as one) and 'highest mid exchange
      rate ever recorded' on 'ever' (a trailing adverb)."""
import pytest

from core import answerability as A
from core import financial_checks as C
from core.rag import financial_columns as F

ALT = F.infer("CLS_BAL")["fin_alternatives"]


@pytest.mark.parametrize("question, column, kind", [
    ("What is the average closing balance on statements?", "CLS_BAL", "closing"),
    ("Total opening balance per cycle", "OPN_BAL", "opening"),
    ("Average previous balance", "PRV_BAL", "previous"),
    ("Sum of the available balance", "AV_BL", "available"),          # the existing rule still works
])
def test_a_named_balance_kind_the_column_spells_is_accepted(question, column, kind):
    assert C._stated_balance_kind(question, column, ALT) == kind


@pytest.mark.parametrize("question, column", [
    ("What is the average balance?", "CLS_BAL"),                       # no kind stated: ask
    ("What is the closing balance?", "OPN_BAL"),                       # the column does not spell the stated kind
    ("closing balance and opening balance", "CLS_BAL"),               # two kinds stated, only one fits -> still exactly one
])
def test_unstated_or_mismatched_kinds_are_not_guessed(question, column):
    got = C._stated_balance_kind(question, column, ALT)
    assert got in (None, "closing") and (got is None or "closing" in question and column == "CLS_BAL")


@pytest.mark.parametrize("question", [
    "What is the total current balance owed across all credit card accounts?",
    "What is the total amount owed by customers?",
])
def test_owed_is_not_a_missing_term(question):
    assert A.assess(question, {"balance": 1.0, "amount": 1.0, "customer": 1.0}) is None


def test_a_trailing_adverb_is_not_the_recorded_thing():
    q = "What is the highest mid exchange rate ever recorded for the US dollar?"
    assert A.target_of(q).split()[-1] != "ever" or A.assess(q, {"exchange": 1.0, "mid": 1.0}) is None
    assert A.assess(q, {"exchange": 1.0, "mid": 1.0}) is None


def test_a_really_missing_term_is_still_declined():
    assert A.assess("What is the average carbon footprint of customers?", {}) is not None
    assert A.assess("What is the average carbon footprint ever measured for customers?", {}) is not None
