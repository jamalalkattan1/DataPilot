"""Regression tests for the general failure patterns found on retired holdout 3 (synthetic schemas written for these tests; no
evaluation data or ground truth is used)."""
import os
import sqlite3
import tempfile

import pytest

from core import db_connector
from core.rag import abbrev, embeddings, financial_columns as F, indexer, lexicon, relationships as R, retriever
from core.rag.vector_store import VectorStore
from evaluation.universal import specgen


def _index(spec, seed=5):
    d = tempfile.mkdtemp()
    p = os.path.join(d, "x.db")
    specgen.build_db(p, spec, seed)
    eng = db_connector.connect("sqlite", sqlite_path=p)
    sch = db_connector.introspect_schema(eng)
    st = VectorStore(os.path.join(d, "v.db"))
    m = indexer.IndexManager(st, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    m.ensure(1, "k", eng, sch, label="x", db_type="sqlite", wait=True)
    idx = st.get_index(1, "k")
    docs = {x["table_name"]: x["payload"] for x in st.get_docs(1, idx["id"], doc_type="table")}
    cols = {(x["table_name"], x["column_name"]): x["payload"] for x in st.get_docs(1, idx["id"], doc_type="column")}
    rels = {(x["payload"]["child_table"], x["payload"]["child_column"], x["payload"]["parent_table"], x["payload"]["parent_column"])
            for x in st.get_docs(1, idx["id"], doc_type="relationship")}
    return st, sch, docs, cols, rels


@pytest.mark.parametrize("name,prof,expected", [
    ("tot_amt", {"value_kind": "amount_text"}, "total_amount"),
    ("PSTDT", {"value_kind": "numeric", "all_integers": True, "min": 20240101, "max": 20241231, "avg": 20240601}, "posting_date"),
    ("PST_DT", {"value_kind": "date_text"}, "posting_date"),
    ("ONB_DT", {"value_kind": "date_text"}, "created_date"),
    ("RegDt", {"value_kind": "date_text"}, "created_date"),
    ("open_dt", {"value_kind": "date"}, "created_date"),
    ("BAL_DUE", {"value_kind": "numeric"}, "outstanding_balance"),
    ("FX_RT", {"value_kind": "numeric"}, "exchange_rate"),
    ("FRT_CHG", {"value_kind": "numeric"}, "monetary_amount"),
    ("lg_bl", {"value_kind": "numeric"}, "ledger_balance"),
    ("FX_TO_USD", {"value_kind": "numeric"}, "exchange_rate"),
    ("ESC_PCT", {"value_kind": "numeric"}, "percentage"),
    ("OUTSTND_AMT", {"value_kind": "numeric"}, "outstanding_balance"),
])
def test_important_column_typing_generalises(name, prof, expected):
    r = F.infer(name, prof)
    assert r and r["fin_type"] == expected and r["fin_state"] in ("high", "medium")


@pytest.mark.parametrize("name", ["CHG_CNT", "CHG_QTY", "SEQ_NO"])
def test_counts_are_not_money(name):
    r = F.infer(name, {"value_kind": "numeric", "all_integers": True})
    assert not r or not r["fin_type"].endswith("amount")


def test_run_together_names_are_segmented_but_english_words_are_not():
    assert lexicon.identifier_tokens("AGTNO") == ["agt", "no"]
    assert lexicon.identifier_tokens("POLREF") == ["pol", "ref"]
    assert lexicon.identifier_tokens("booked_dt") == ["booked", "dt"]
    assert lexicon.identifier_tokens("procedures") == ["procedure"]
    assert abbrev.segment("plntsite") == ("plnt", "site")


def test_relationship_name_evidence_through_abbreviations_and_concepts():
    assert R.name_affinity("Xchg", "OLD_MTR", "Meter_Mst", "MTR_SER")[0] >= 0.3
    assert R.name_affinity("PLCY", "AGTNO", "EMPMST", "EMPNO")[0] >= 0.3
    assert R.name_affinity("WRK", "POLREF", "PLCYMST", "PLCYNO")[0] >= 0.3
    for args in [("svc", "dur_min", "cdr_voice", "cdr_id"), ("svc", "subs_aff", "cdr_sms", "sms_id"), ("pay", "PAYSEQ", "PAYRUN", "RUNID"),
                 ("ou_a", "par_id", "cust_a", "c1"), ("d", "data_gb", "usg_data_dly", "usg_id")]:
        assert R.name_affinity(*args)[0] == 0.0, args


def test_sensitive_identifiers_join_through_digests_and_coincidences_are_rejected():
    spec = {"tables": [
        {"t": "bed_list", "n": 40, "m": [], "c": [("bed_id", "pk"), ("ward_nm", "name")]},
        {"t": "payer_ref", "n": 60, "m": [], "c": [("payer_id", "pk"), ("payer_nm", "name")]},
        {"t": "stays", "n": 900, "m": [], "c": [("stay_id", "pk"), ("BedNo", "int", 1, 40), ("rec_seq", "int", 1, 9)]},
    ]}
    d = tempfile.mkdtemp()
    p = os.path.join(d, "s.db")
    specgen.build_db(p, spec, 3)
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE sim_cards (sim_id INTEGER PRIMARY KEY, imsi TEXT, issued_on TEXT)")
    con.executemany("INSERT INTO sim_cards VALUES (?,?,?)", [(i, f"41601{7700000000 + i * 37:010d}", "2025-01-01") for i in range(1, 301)])
    con.execute("CREATE TABLE sessions (sess_id INTEGER PRIMARY KEY, imsi TEXT, ul_kb INTEGER)")
    imsis = [r[0] for r in con.execute("SELECT imsi FROM sim_cards")]
    con.executemany("INSERT INTO sessions VALUES (?,?,?)", [(i, imsis[i % len(imsis)], i * 7) for i in range(1, 1500)])
    con.commit()
    con.close()
    from core.rag import profiler
    eng = db_connector.connect("sqlite", sqlite_path=p)
    sch = db_connector.introspect_schema(eng)
    profs = {t: profiler.profile_table(eng, t, i) for t, i in sch.tables.items()}
    found = {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"]) for r in R.infer_relationships(eng, sch, profs)}
    assert ("sessions", "imsi", "sim_cards", "imsi") in found
    assert not any(k[:2] == ("stays", "BedNo") and k[2] == "payer_ref" for k in found)
    assert not any(k[:2] == ("stays", "rec_seq") for k in found)


def test_column_only_catalog_reading_is_never_confident_and_type_tables_are_lists():
    spec = {"tables": [
        {"t": "zq_17", "n": 400, "m": [], "c": [("k1", "pk"), ("ccy_cd", "ccy"), ("amt", "amt", 1, 900), ("val_dt", "date", 300)]},
        {"t": "svc_ord_typ", "n": 12, "m": [], "c": [("typ_cd", "pk"), ("typ_desc", "name")]},
    ]}
    _st, _sch, docs, _c, _r = _index(spec)
    assert docs["zq_17"].get("state") not in ("high", "medium") or "possibly" in docs["zq_17"]["meaning"]
    assert "type" in docs["svc_ord_typ"]["meaning"]


def test_other_industry_abbreviation_conventions_are_not_trusted():
    spec = {"tables": [
        {"t": "rm_cat", "n": 8, "m": [], "c": [("cat_cd", "pk"), ("cat_desc", "name"), ("rack_rate", "amt", 50, 500)]},
        {"t": "guest_stay", "n": 300, "m": [], "c": [("stay_id", "pk"), ("cat_cd", "fk", "rm_cat"), ("arr_dt", "date", 200)]},
    ]}
    _st, _sch, docs, _c, _r = _index(spec)
    assert "relationship manager" not in docs["rm_cat"]["meaning"] or docs["rm_cat"].get("state") in ("low", "unknown")


def test_retrieval_covers_acronyms_and_connects_through_bridge_tables():
    spec = {"tables": [
        {"t": "prod_ref", "n": 20, "m": [], "c": [("prod_cd", "pk"), ("prod_desc", "name"), ("LOB", "cat", ["MOTOR", "HOME", "LIFE"])]},
        {"t": "policy_mst", "n": 300, "m": [], "c": [("policy_no", "pk"), ("prod_cd", "fk", "prod_ref"), ("eff_dt", "date", 500)]},
        {"t": "claim_hdr", "n": 600, "m": [], "c": [("claim_no", "pk"), ("policy_no", "fk", "policy_mst"), ("loss_dt", "date", 300)]},
        {"t": "claim_pay", "n": 900, "m": [], "c": [("pay_id", "pk"), ("claim_no", "fk", "claim_hdr"), ("pay_amt", "amt", 10, 5000)]},
        {"t": "agent_mst", "n": 40, "m": [], "c": [("agent_no", "pk"), ("agent_nm", "name")]},
    ]}
    st, sch, _d, _c, _r = _index(spec)
    r = retriever.build_context(st, 1, "k", sch, "What are total claim payments by line of business?")
    got = set(r.tables) | set(r.connectors)
    assert {"claim_pay", "claim_hdr", "policy_mst", "prod_ref"} <= got


def test_derivations_merge_but_compounds_do_not():
    assert abbrev._same_stem("travel", "traveller") and abbrev._same_stem("assignment", "assigned")
    assert not abbrev._same_stem("charge", "chargeback")
    merged = abbrev._merge_synonyms([(1.85, "traveller", "pack", ["x"]), (1.6, "travel", "pack", [])])
    assert [m[1] for m in merged] == ["travel"]


def test_short_prefix_before_a_word_is_split_but_english_prefixes_are_not():
    assert abbrev.segment("tfsettle") == ("tf", "settle")
    assert abbrev.segment("retransfer") == ("retransfer",)
    assert abbrev.segment("inpatient") == ("inpatient",)


def test_ordinary_words_are_not_read_as_other_dictionary_words():
    assert all(w != "donetsk" for w, _d in abbrev.Resolver.__new__(abbrev.Resolver).candidates.__func__(
        type("R", (), {"industry": None})(), "done"))


def test_verb_stem_maps_to_its_business_noun():
    from core.rag import open_semantics as O
    assert O._business_form("settle", None) == "settlement"
    assert O._business_form("rate", None) == "rate"


def test_retrieval_stem_keeps_agent_nouns_apart():
    assert retriever._stem("customer") != retriever._stem("customs")


def test_rate_with_paired_currency_is_money_and_currency_is_not_percentage():
    spec = {"tables": [{"t": "nightly_px", "n": 300, "m": [], "c": [("px_id", "pk"), ("net_rt", "amt", 50, 400), ("rt_ccy", "ccy", ["USD", "EUR"]),
                                                                    ("disc_rt", "pct")]}]}
    _st, _sch, _d, cols, _r = _index(spec)
    assert cols[("nightly_px", "net_rt")]["role"] == "monetary_amount"
    assert cols[("nightly_px", "rt_ccy")]["role"] != "percentage"


def test_identity_columns_of_one_row_are_not_self_references_and_text_is_never_a_key():
    spec = {"tables": [
        {"t": "seg_t", "n": 600, "m": [], "c": [("seg_key", "pk"), ("seg_no", "int", 1, 600), ("descr", "name")]},
        {"t": "seg_type", "n": 40, "m": [], "c": [("typ_id", "pk"), ("descr", "name")]},
    ]}
    _st, _sch, _d, _c, rels = _index(spec)
    assert not any(k[0] == k[2] == "seg_t" for k in rels)
    assert not any(k[1] == "descr" for k in rels)


def test_connector_forest_survives_an_unconnected_top_table():
    spec = {"tables": [
        {"t": "stock_item", "n": 50, "m": [], "c": [("stk_code", "pk"), ("stk_desc", "name"), ("unit_cost", "amt", 1, 90)]},
        {"t": "job_type", "n": 6, "m": [], "c": [("jt_id", "pk"), ("jt_desc", "name")]},
        {"t": "job_hdr", "n": 400, "m": [], "c": [("job_no", "pk"), ("jt_id", "fk", "job_type"), ("opened_dt", "date", 200)]},
        {"t": "job_material", "n": 900, "m": [], "c": [("jm_id", "pk"), ("job_no", "fk", "job_hdr"), ("qty", "int", 1, 9)]},
    ]}
    st, sch, _d, _c, _r = _index(spec)
    r = retriever.build_context(st, 1, "k", sch, "stock item cost of material used per job type")
    got = set(r.tables) | set(r.connectors)
    assert {"job_material", "job_hdr", "job_type"} <= got


def test_wide_table_is_not_read_as_a_reference_list_because_of_one_currency_column():
    spec = {"tables": [{"t": "qq_budget", "n": 300, "m": [], "c": [("bud_id", "pk"), ("site_no", "int", 1, 90), ("fee_amt", "amt", 10, 900),
                                                                   ("bud_ccy", "ccy", ["USD", "EUR"]), ("ovh_pct", "pct"), ("eff_dt", "date", 200)]}]}
    _st, _sch, docs, _c, _r = _index(spec)
    assert "currenc" not in docs["qq_budget"]["meaning"] and "budget" in docs["qq_budget"]["meaning"]


def test_ordinary_english_head_word_is_kept_rather_than_abstaining():
    spec = {"tables": [{"t": "TIMECARD", "n": 300, "m": [], "c": [("tc_id", "pk"), ("work_dt", "date", 200), ("hrs", "int", 1, 9)]}]}
    _st, _sch, docs, _c, _r = _index(spec)
    m = docs["TIMECARD"]["meaning"]
    assert "timecard" in m and not m.startswith("unclear") and docs["TIMECARD"].get("state") not in ("high", "medium")
