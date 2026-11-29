"""Root cause RC-5 (banking_cards_benchmark full run, 2026-11-22): when the context ran over its character budget, the retriever's
FIRST degradation step removed the stored values of every column, and column trimming kept audit columns ahead of a coded column. On
wide enterprise tables (20-33 columns) no question saw VRF_SRC = PAYSLIP / SSC / LETTER or AC_TYP = CUR / SAV / SAL, so the model
guessed codes ('F' in the wrong column), used the wrong column, or asked for a clarification. Generic reproduction: wide tables with audit
columns and a small coded column, and a context budget the full rendering exceeds."""
import os
import random
import sqlite3
import tempfile

from config import Config
from core import db_connector
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore

AUDIT = ["ADD_OPID", "MAINT_OPID", "AUTH_REF", "SEQNO", "VER_NBR", "CRC", "MIGBATCH", "XTRACT_DT", "DT_ADDED", "DT_LST_MAINT",
         "ARCHIVED_IND", "DELETED", "ORIG_SYS", "LOAD_ID", "BATCH_NO", "RSV_1", "RSV_2", "RSV_3"]


def _build():
    rnd = random.Random(11)
    d = tempfile.mkdtemp()
    p = os.path.join(d, "c.db")
    con = sqlite3.connect(p)
    audit = ", ".join(f"{a} VARCHAR(12)" for a in AUDIT)
    con.execute(f"CREATE TABLE EMP_INFO (EMP_ID INTEGER PRIMARY KEY, CUST_NO INTEGER, MTHLY_INCM NUMERIC(15,3), {audit}, VRF_SRC VARCHAR(8))")
    con.execute(f"CREATE TABLE DEP_ACCT (AC_ID INTEGER PRIMARY KEY, CUST_NO INTEGER, LDGR_BAL NUMERIC(15,3), {audit}, AC_TYP CHAR(3))")
    con.execute("CREATE TABLE CUST (CUST_NO INTEGER PRIMARY KEY, FRST_NM VARCHAR(30), GNDR_CD CHAR(1))")
    ph = ", ".join("?" * len(AUDIT))
    for i in range(1, 401):
        con.execute("INSERT INTO CUST VALUES (?,?,?)", (i, f"name{i}", rnd.choice("MF")))
        con.execute(f"INSERT INTO EMP_INFO VALUES (?,?,?,{ph},?)", [i, i, rnd.randint(300, 3000)] +
                    [f"X{rnd.randint(1, 10 ** 6)}" for _ in AUDIT] + [rnd.choice(["PAYSLIP", "SSC", "LETTER", "NONE"])])
        con.execute(f"INSERT INTO DEP_ACCT VALUES (?,?,?,{ph},?)", [i, i, rnd.randint(0, 9000)] +
                    [f"Y{rnd.randint(1, 10 ** 6)}" for _ in AUDIT] + [rnd.choice(["CUR", "SAV", "SAL"])])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    sch = db_connector.introspect_schema(eng)
    st = VectorStore(os.path.join(d, "v.db"))
    m = indexer.IndexManager(st, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    m.ensure(1, "k", eng, sch, label="c", db_type="sqlite", wait=True)
    return st, sch


def _ctx(monkeypatch, question, budget=3400):
    st, sch = _build()
    monkeypatch.setattr(Config, "RAG_CONTEXT_MAX_CHARS", budget)
    return retriever.build_context(st, 1, "k", sch, question)


def test_code_values_the_question_names_survive_a_tight_budget(monkeypatch):
    r = _ctx(monkeypatch, "How many customers have employment information verified by a payslip?")
    assert "EMP_INFO" in r.tables + r.connectors
    assert "PAYSLIP" in r.context


def test_a_coded_column_the_question_names_is_kept_when_columns_are_trimmed(monkeypatch):
    r = _ctx(monkeypatch, "How many savings deposit accounts are there?")
    assert "DEP_ACCT" in r.tables + r.connectors
    assert "AC_TYP" in r.context and "SAV" in r.context


def test_value_word_matching_is_specific():
    w = retriever._question_value_words("How many savings accounts were opened by youth customers?")
    assert retriever._values_named([["CUR", 3], ["SAV", 2]], w)
    assert not retriever._values_named([["CC900", 3], ["CC903", 1]], w)
    assert not retriever._values_named([["Y", 3], ["N", 1]], w)
    assert retriever._is_code_list([["PAYSLIP", 3], ["SSC", 1]]) and not retriever._is_code_list([[f"v{i}", 1] for i in range(13)])
