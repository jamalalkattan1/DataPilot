"""Company metadata vs data evidence: a documented column meaning that contradicts what the column's values show is kept, and the
conflict is shown next to it (neither source silently wins); agreeing or unverifiable documentation is shown as it is."""
import pytest

from config import Config
from core import doc_import
from core.rag import retriever
from tests.conftest import build_index

DATA_AMOUNT = {"role": "monetary_amount", "meaning": "monetary amount", "source": "data", "confidence": 0.9}


@pytest.mark.parametrize("definition,payload,conflict", [
    ("Documentation: date the payment was made", DATA_AMOUNT, True),
    ("Documentation: amount paid, in euros", DATA_AMOUNT, False),
    ("Documentation: the date and amount of the payment", DATA_AMOUNT, False),       # mentions the data's kind too
    ("Documentation: paid by the customer", DATA_AMOUNT, False),                     # states no kind of value
    ("Documentation: date the payment was made", {**DATA_AMOUNT, "source": "heuristic"}, False),   # name reading is no evidence
    ("Documentation: date the payment was made", {**DATA_AMOUNT, "confidence": 0.5}, False),
    ("Documentation: total price", {"role": "date", "meaning": "date", "source": "data", "confidence": 0.95}, True),
])
def test_definition_conflict_rule(definition, payload, conflict):
    assert bool(retriever.definition_conflict(definition, payload)) is conflict


def test_conflicting_documentation_is_kept_and_flagged_in_the_context(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "DATA_UNDERSTANDING", True)
    engine, schema = build_index(manager, shop_path)
    rows = doc_import.parse_rows("table,column,description\npayments,amount,date the payment was made\n"
                                 "payments,method,how the customer paid (card or transfer)\n")
    res = doc_import.import_rows(manager.store, 1, "k", schema, rows)
    assert res["imported"] == 2
    manager.ensure(1, "k", engine, schema, label="sqlite:test", db_type="sqlite", force=True, wait=True)
    r = retriever.build_context(manager.store, 1, "k", schema, "What is the total payment amount by method?")
    line = next(x for x in r.context.splitlines() if "payments.amount" in x and "Documentation" in x)
    assert "date the payment was made" in line and "CONFLICT" in line and "monetary amount" in line
    other = next(x for x in r.context.splitlines() if "payments.method" in x and "Documentation" in x)
    assert "CONFLICT" not in other
