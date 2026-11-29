"""Root cause RC-4 (banking_cards_benchmark full run, 2026-11-22): the local model answered "Unknown" as the meaning of 8 of 100
tables (CBK_MSTR, SWT_RVRS_Q, BL_DD_MNDT, ...). The placeholder was stored as the table's reading ("possibly Unknown"), displaced the
rule-based reading and was reported as an adopted model reading. A placeholder names nothing: it must be treated as an abstention."""
from core.rag import semantics


def _heuristic(meaning="possibly switch reversal queue", uncertain=True):
    return {"table": {"meaning": meaning, "kind": "transaction", "confidence": 0.35, "uncertain": uncertain, "evidence": ["name"],
                      "source": "heuristic", "state": "low"},
            "columns": {"RVRS_AMT": {"meaning": "monetary amount", "role": "monetary_amount", "confidence": 0.4, "uncertain": True,
                                     "source": "heuristic", "evidence": ["name"]}}}


def _batch():
    return {"SWT_RVRS_Q": [{"columns": [{"name": "RVRS_AMT"}, {"name": "RVRS_ID"}]}]}


def _model(meaning, col_meaning="reversed amount", description="Table contains reversal records with various details."):
    return {"tables": [{"table": "SWT_RVRS_Q", "meaning": meaning, "description": description, "kind": "transaction",
                        "confidence": 0.8, "columns": [{"column": "RVRS_AMT", "meaning": col_meaning, "role": "monetary_amount",
                                                        "confidence": 0.8}]}]}


def test_placeholder_words_are_recognised():
    for t in ["Unknown", "unknown", "possibly Unknown", "N/A", "Unknown table", "unclear", "not known", "", "?", "None"]:
        assert semantics.is_placeholder_meaning(t), t
    for t in ["Reversal queue", "Unknown-caller log", "Card authorisation reversals", "Chargeback master", "None-payment events"]:
        assert not semantics.is_placeholder_meaning(t), t


def test_unknown_table_meaning_is_an_abstention_not_a_reading():
    ai = semantics._validate_llm_result(_model("Unknown"), _batch())["SWT_RVRS_Q"]
    assert ai["table"]["meaning"] == "" and ai["table"]["abstained"] is True
    merged = semantics.merge_semantics(_heuristic(), ai)["table"]
    assert "unknown" not in merged["meaning"].lower()
    assert merged["meaning"] == "possibly switch reversal queue" and merged["source"] == "heuristic"
    # the model's informative description is still used, and the abstention is visible
    assert merged["description"].startswith("Table contains reversal records")
    assert merged.get("ai_abstained") is True


def test_informative_reading_is_unchanged():
    ai = semantics._validate_llm_result(_model("Authorisation reversal queue"), _batch())["SWT_RVRS_Q"]
    assert ai["table"]["abstained"] is False
    merged = semantics.merge_semantics(_heuristic(), ai)["table"]
    assert merged["source"] == "ai_inferred" and "reversal" in merged["meaning"].lower()
    assert not merged.get("ai_abstained")


def test_placeholder_column_meaning_does_not_replace_the_rule_based_one():
    ai = semantics._validate_llm_result(_model("Authorisation reversal queue", col_meaning="Unknown"), _batch())["SWT_RVRS_Q"]
    merged = semantics.merge_semantics(_heuristic(), ai)["columns"]["RVRS_AMT"]
    assert merged["meaning"] == "monetary amount" and merged["source"] == "heuristic"
