"""Optimization phase after RC-26 (2026-11-27).

OPT-1 compact context: the SQL prompt sat at its 14,000-character budget on nearly every banking question (mean 12,939), so the
retriever cut every table to 8 columns and dropped every stored value: the model never saw ACCT_STS = ACTV / CLSD / DLQ / FRZN /
CHGOFF and guessed codes ('C') or used another table's status column. The compact form spends no characters on lengths, per-column
confidences, surrogate-key ranges or long relationship labels, and every shown status / type / flag column keeps its short code list.

OPT-2 contrastive second reading: generic or colliding table readings ('possibly Account' for two different tables) are selected and
read again side by side. OPT-3: the deterministic financial label ('monetary amount', 'created date') no longer replaces the model's
specific column wording; the financial TYPE stays in fin_type."""
import os
import random
import sqlite3
import tempfile

from config import Config
from core import db_connector
from core.rag import embeddings, indexer, reading_refine, retriever, semantics
from core.rag.vector_store import VectorStore

AUDIT = ["ADD_OPID", "MAINT_OPID", "AUTH_REF", "SEQNO", "VER_NBR", "CRC", "MIGBATCH", "XTRACT_DT", "DT_ADDED", "DT_LST_MAINT",
         "ARCHIVED_IND", "DELETED", "ORIG_SYS", "LOAD_ID", "BATCH_NO", "RSV_1", "RSV_2", "RSV_3"]


def _build():
    rnd = random.Random(7)
    d = tempfile.mkdtemp()
    p = os.path.join(d, "c.db")
    con = sqlite3.connect(p)
    audit = ", ".join(f"{a} VARCHAR(12)" for a in AUDIT)
    con.execute("CREATE TABLE CUST (CUST_NO INTEGER PRIMARY KEY, FRST_NM VARCHAR(30), GNDR_CD CHAR(1))")
    con.execute(f"CREATE TABLE CR_ACCT (CRA_ID INTEGER PRIMARY KEY, CUST_NO INTEGER REFERENCES CUST(CUST_NO), CR_LMT_AMT NUMERIC(15,3),"
                f" {audit}, ACCT_STS VARCHAR(6))")
    con.execute(f"CREATE TABLE CRD_MST (CRD_ID INTEGER PRIMARY KEY, CRA_ID INTEGER REFERENCES CR_ACCT(CRA_ID), {audit}, CRD_STS CHAR(1))")
    ph = ", ".join("?" * len(AUDIT))
    for i in range(1, 301):
        con.execute("INSERT INTO CUST VALUES (?,?,?)", (i, f"name{i}", rnd.choice("MF")))
        con.execute(f"INSERT INTO CR_ACCT VALUES (?,?,?,{ph},?)", [5000000 + i, i, rnd.randint(500, 9000)] +
                    [f"X{rnd.randint(1, 10 ** 6)}" for _ in AUDIT] + [rnd.choice(["ACTV", "CLSD", "DLQ", "FRZN", "CHGOFF"])])
        con.execute(f"INSERT INTO CRD_MST VALUES (?,?,{ph},?)", [7000000 + i, 5000000 + i] +
                    [f"Y{rnd.randint(1, 10 ** 6)}" for _ in AUDIT] + [rnd.choice("AECLF")])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    sch = db_connector.introspect_schema(eng)
    st = VectorStore(os.path.join(d, "v.db"))
    m = indexer.IndexManager(st, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    m.ensure(1, "k", eng, sch, label="c", db_type="sqlite", wait=True)
    return st, sch


def test_short_types_and_numbers():
    assert retriever._short_type("NUMERIC(15, 3)") == "num"
    assert retriever._short_type("VARCHAR(6)") == "text"
    assert retriever._short_type("TIMESTAMP") == "timestamp"
    assert retriever._short_type("INTEGER") == "int"
    assert retriever._short_type("DATE") == "date"
    assert retriever._num(5000001.0) == 5000001 and retriever._num(2.5) == 2.5 and retriever._num("2026-01-01") == "2026-01-01"


def test_compact_relationship_labels_keep_their_meaning(monkeypatch):
    monkeypatch.setattr(Config, "RAG_COMPACT_CONTEXT", True)
    rel = {"kind": "inferred", "child_table": "A", "child_column": "x", "parent_table": "B", "parent_column": "y", "confidence": 0.88,
           "containment": 1.0, "join_path": True}
    text = retriever._rel_text({**rel, "tier": "strong"})
    assert "A.x = B.y" in text and ("INFERRED (not a declared foreign key" in text or text.startswith("HYPOTHESIS"))
    assert retriever._rel_text({"kind": "verified", **{k: rel[k] for k in ("child_table", "child_column", "parent_table",
                                                                          "parent_column")}}) == "VERIFIED foreign key: A.x = B.y"


def test_status_codes_survive_a_tight_budget_in_the_compact_form(monkeypatch):
    st, sch = _build()
    monkeypatch.setattr(Config, "RAG_CONTEXT_MAX_CHARS", 2600)
    monkeypatch.setattr(Config, "RAG_COMPACT_CONTEXT", True)
    r = retriever.build_context(st, 1, "k", sch, "How many credit accounts have been charged off?")
    assert "CR_ACCT" in r.tables + r.connectors
    assert "CHGOFF" in r.context                                   # the stored code the filter needs, though the question names no code
    assert "range 5000001" not in r.context                         # a surrogate key's range is not shown
    monkeypatch.setattr(Config, "RAG_COMPACT_CONTEXT", False)
    old = retriever.build_context(st, 1, "k", sch, "How many credit accounts have been charged off?")
    assert len(r.context) <= Config.RAG_CONTEXT_MAX_CHARS + 200 and "CHGOFF" not in old.context  # what the old form lost


def test_generic_and_colliding_readings_are_selected_for_a_second_reading():
    readings = {"CM_CRACCT": "possibly Account", "DP_ACMST": "possibly Account", "CIF_MAST": "possibly Customer",
                "RC_COLL_ACT": "possibly Action", "BL_FEE_TXN": "possibly Fee Transaction", "MR_MAST": "possibly Merchant"}
    groups = reading_refine.select(readings)
    assert ["CM_CRACCT", "DP_ACMST"] in groups                       # the two 'Account' tables are read side by side
    assert ["RC_COLL_ACT"] in groups                                 # a reading made only of shape words
    flat = {t for g in groups for t in g}
    assert "CIF_MAST" not in flat and "MR_MAST" not in flat and "BL_FEE_TXN" not in flat
    every = {t for g in reading_refine.select(readings, every=True) for t in g}
    assert every == set(readings)                                    # 'every' checks each table once
    assert sum(len(g) for g in reading_refine.select(readings, every=True)) == len(readings)


def test_refined_readings_are_adopted_with_their_uncertainty(monkeypatch):
    merged = {"A_ACCT": {"table": {"meaning": "possibly Account", "uncertain": True, "source": "ai_inferred", "evidence": []},
                         "columns": {}},
              "B_ACCT": {"table": {"meaning": "Account", "uncertain": False, "source": "ai_inferred", "evidence": []}, "columns": {}},
              "V": {"table": {"meaning": "Vendor", "uncertain": False, "source": "verified", "evidence": []}, "columns": {}}}
    monkeypatch.setattr(Config, "SEMANTIC_REFINE", "every")
    monkeypatch.setattr(reading_refine, "refine", lambda *a, **k: {"A_ACCT": "credit card account", "B_ACCT": "deposit account",
                                                                   "V": "something else"})

    class S:
        tables = {}
    semantics._refine_readings(S(), {}, merged, [], {"A_ACCT": {}, "B_ACCT": {}, "V": {}})
    assert merged["A_ACCT"]["table"]["meaning"] == "possibly credit card account"
    assert merged["A_ACCT"]["table"]["first_reading"] == "possibly Account"
    assert merged["B_ACCT"]["table"]["meaning"] == "deposit account"
    assert merged["V"]["table"]["meaning"] == "Vendor"                # a verified reading is never replaced
    monkeypatch.setattr(Config, "SEMANTIC_REFINE", "off")
    m2 = {"A_ACCT": {"table": {"meaning": "possibly Account", "uncertain": True, "source": "ai_inferred", "evidence": []}, "columns": {}}}
    semantics._refine_readings(S(), {}, m2, [], {"A_ACCT": {}})
    assert m2["A_ACCT"]["table"]["meaning"] == "possibly Account"


def test_the_models_specific_column_wording_is_kept_beside_the_financial_type():
    assert semantics._specific_meaning("Credit Limit", "monetary amount") == "Credit Limit"
    assert semantics._specific_meaning("Dispensed", "monetary amount") == "Dispensed (monetary amount)"
    assert semantics._specific_meaning("", "monetary amount") == "monetary amount"
    heur = {"table": {"meaning": "x", "uncertain": True, "source": "heuristic", "evidence": []},
            "columns": {"CR_LMT_AMT": {"meaning": "monetary amount", "role": "monetary_amount", "confidence": 0.7, "uncertain": False,
                                       "source": "heuristic", "evidence": [], "fin_type": "monetary_amount", "fin_state": "high"}}}
    ai = {"table": {"meaning": "", "abstained": True}, "columns": {
        "CR_LMT_AMT": {"meaning": "credit limit amount", "role": "monetary_amount", "confidence": 0.9, "source": "ai_inferred",
                       "evidence": [], "uncertain": False}}}
    col = semantics.merge_semantics(heur, ai)["columns"]["CR_LMT_AMT"]
    assert col["meaning"] == "credit limit amount" and col["fin_type"] == "monetary_amount" and col["fin_state"] == "high"


def test_refocus_renders_only_the_linked_tables_with_their_full_columns(monkeypatch):
    st, sch = _build()
    monkeypatch.setattr(Config, "RAG_CONTEXT_MAX_CHARS", 2600)
    monkeypatch.setattr(Config, "RAG_COMPACT_CONTEXT", True)
    r = retriever.build_context(st, 1, "k", sch, "How many credit accounts have been charged off?")
    assert retriever.refocus(r, []) is None and retriever.refocus(r, ["NOT_A_TABLE"]) is None
    f = retriever.refocus(r, ["cr_acct"])                            # names are matched case-insensitively
    assert f is not None and "TABLE CR_ACCT" in f.context and "TABLE CUST " not in f.context
    assert set(f.columns_included["CR_ACCT"]) >= {"ACCT_STS", "CR_LMT_AMT", "CUST_NO"}
    assert len(f.columns_included["CR_ACCT"]) >= len(r.columns_included.get("CR_ACCT", []))
    assert "CHGOFF" in f.context
    assert set(f.tables + f.connectors) <= set(r.tables + r.connectors)   # never a table the retrieval did not return


def test_only_short_code_lists_are_read():
    from core.rag import code_glossary as G
    assert G.is_coded(["ACTV", "CLSD", "DLQ", "FRZN", "CHGOFF"])
    assert G.is_coded(["A", "E", "C", "L"])
    assert not G.is_coded(["Y", "N"])                                  # a flag reads itself
    assert not G.is_coded(["1", "2", "3"])                             # numbers
    assert not G.is_coded(["JOD", "USD"], {"fin_type": "currency_code"})
    assert not G.is_coded(["Travel", "Medical", "Business"])          # plain words need no reading
    assert not G.is_coded(["X"]) and not G.is_coded([str(i) + "A" for i in range(20)])


def test_code_readings_are_validated_against_the_stored_codes(monkeypatch):
    from core import llm_engine
    from core.rag import code_glossary as G

    class Sch:
        tables = {"APPL": {"columns": [{"name": "APPL_STS"}, {"name": "NOTE"}]}}
    profiles = {"APPL": {"columns": {"APPL_STS": {"top_values": [["APR", 9], ["DCL", 5], ["WDN", 2]]},
                                     "NOTE": {"top_values": [["Travel", 3], ["Medical", 2]]}}}}
    merged = {"APPL": {"table": {"meaning": "card application"}, "columns": {"APPL_STS": {"meaning": "application status"}}}}
    seen = {}

    def fake(prompt, max_tokens=None):
        seen["prompt"] = prompt
        return {"APPL.APPL_STS": {"APR": "approved", "DCL": "declined", "WDN": "?", "XYZ": "invented"}, "APPL.NOTE": {"Travel": "x"}}
    monkeypatch.setattr(llm_engine, "generate_json", fake)
    got = G.read_codes(Sch(), profiles, merged, ["APPL"], "card")
    assert got == {"APPL": {"APPL_STS": {"APR": "approved", "DCL": "declined"}}}   # '?' and codes never stored are dropped
    assert "APPL.APPL_STS (application status): APR, DCL, WDN" in seen["prompt"] and "NOTE" not in seen["prompt"]


def test_the_context_names_how_other_tables_refer_to_a_table(monkeypatch):
    class G:
        edges = {"ACCT": [("CARD", 1.0, {"parent_table": "ACCT", "child_table": "CARD", "child_column": "CR_ACCT_ID"}),
                          ("PAY", 1.0, {"parent_table": "ACCT", "child_table": "PAY", "child_column": "CR_ACCT_ID"}),
                          ("FEE", 1.0, {"parent_table": "ACCT", "child_table": "FEE", "child_column": "ACC_REF"})],
                 "CARD": [("X", 1.0, {"parent_table": "CARD", "child_table": "X", "child_column": "CRD_ID"}),
                          ("Y", 1.0, {"parent_table": "CARD", "child_table": "Y", "child_column": "CRD_ID"})]}
    assert retriever._referenced_as(G(), "ACCT", {"primary_key": ["CRA_ID"]}) == ("CR_ACCT_ID", 2)
    assert retriever._referenced_as(G(), "CARD", {"primary_key": ["CRD_ID"]}) is None      # the key's own name says nothing new
    assert retriever._referenced_as(G(), "NONE", {"primary_key": []}) is None


def test_a_selected_table_without_a_retrieval_score_does_not_crash_the_ambiguity_notes():
    # DEV1 (2026-11-28): a table added by a cover rule had no score and build_context raised KeyError('TB0012')
    class G:
        rel_by_pair = {}
    notes = retriever._ambiguity_notes(["TB_ORD_HDR", "TB_ORD_HDR_X"], {"TB_ORD_HDR": 1.0}, G())
    assert notes == []                                               # the unscored one counts as 0, below half of 1.0
    notes = retriever._ambiguity_notes(["TB_ORD_HDR_X", "TB_ORD_HDR"], {"TB_ORD_HDR": 1.0}, G())
    assert len(notes) == 1 and "look similar" in notes[0]
