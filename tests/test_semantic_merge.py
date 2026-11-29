"""LLM semantic pass: merging must keep the deterministic financial typing, and batches must be sized by the expected answer length
(the answer lists every column) so the JSON is not cut off by the completion-token limit."""
from core import db_connector, llm_engine
from core.rag import semantics


def _heur_col(meaning, fin_type, fin_state, conf=0.7):
    return {"meaning": meaning, "role": "measure", "confidence": conf, "source": "heuristic", "evidence": ["name"], "uncertain": False,
            "fin_type": fin_type, "fin_state": fin_state}


def test_llm_column_reading_does_not_erase_financial_typing():
    heuristic = {"table": {"meaning": "invoices", "confidence": 0.5, "source": "heuristic", "evidence": [], "uncertain": False},
                 "columns": {"inv_amt": _heur_col("monetary amount", "monetary_amount", "high"),
                             "nm": _heur_col("name", None, None, 0.3)}}
    ai = {"table": {"meaning": "invoice headers", "description": "", "kind": "transaction", "confidence": 0.8, "source": "ai_inferred",
                    "evidence": ["LLM"], "uncertain": False},
          "columns": {"inv_amt": {"meaning": "invoice total", "role": "measure", "confidence": 0.9, "source": "ai_inferred",
                                  "evidence": ["LLM"], "uncertain": False},
                      "nm": {"meaning": "customer name", "role": "name", "confidence": 0.9, "source": "ai_inferred", "evidence": ["LLM"],
                             "uncertain": False}}}
    m = semantics.merge_semantics(heuristic, ai)
    col = m["columns"]["inv_amt"]
    # OPT-3 (2026-11-27, deliberate spec change): the financial TYPE is kept (fin_type, fin_state), but the generic label no longer
    # replaces the model's specific wording ("invoice total"); the generic label is used only when the model gives no wording.
    assert col["fin_type"] == "monetary_amount" and col["fin_state"] == "high" and col["meaning"] == "invoice total"
    assert m["columns"]["nm"]["meaning"] == "customer name" and m["table"]["meaning"] == "invoice headers"


def test_semantic_batches_are_bounded_by_expected_output(tmp_path, monkeypatch):
    import sqlite3
    path = str(tmp_path / "w.db")
    con = sqlite3.connect(path)
    for t in range(12):
        con.execute(f"CREATE TABLE t{t} ({', '.join(f'c{i} INTEGER' for i in range(12))})")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)
    calls = []

    def fake_json(prompt, max_tokens=None):
        calls.append(max_tokens)
        return {"tables": []}
    monkeypatch.setattr(llm_engine, "generate_json", fake_json)
    targets = list(schema.tables)
    semantics.build_semantics(schema, {}, targets, {}, use_llm=True)
    per_table = semantics.OUTPUT_TOKENS_PER_TABLE + semantics.OUTPUT_TOKENS_PER_COLUMN * 12
    max_tables = max(1, semantics.OUTPUT_TOKEN_BUDGET // per_table)
    assert len(calls) >= -(-len(targets) // max_tables) and all(mt == semantics.SEMANTIC_MAX_COMPLETION_TOKENS for mt in calls)


def _tables(h_meaning, h_uncertain, ai_meaning, ai_conf=0.9, alternatives=None):
    h = {"meaning": h_meaning, "confidence": 0.4 if h_uncertain else 0.7, "source": "heuristic", "evidence": [], "uncertain": h_uncertain,
         "state": "low" if h_uncertain else "high", "alternatives": alternatives or []}
    a = {"meaning": ai_meaning, "description": "", "kind": "entity", "confidence": ai_conf, "source": "ai_inferred", "evidence": ["LLM"],
         "uncertain": False}
    return semantics.merge_semantics({"table": h, "columns": {}}, {"table": a, "columns": {}})["table"]


def test_uncorroborated_ai_table_reading_is_a_hypothesis_not_a_fact():
    t = _tables("unclear ('pyr' could be: payer, payroll)", True, "Payroll master", alternatives=[])
    assert t["ai_corroborated"] is False and t["uncertain"] is True     # agreeing with an unsure reading is not corroboration
    t = _tables("unclear (name fragment 'pyrmstr' is not a recognised business term)", True, "Payroll master")
    assert t["ai_corroborated"] is False and t["uncertain"] is True and t["meaning"].startswith("possibly ")
    assert t["state"] == "low" and t["confidence"] < semantics.UNCERTAIN_BELOW


def test_corroborated_ai_reading_keeps_its_confidence_and_fresh_state():
    t = _tables("customer records", False, "Customer master records")
    assert t["ai_corroborated"] is True and t["uncertain"] is False and t["state"] == "high"
