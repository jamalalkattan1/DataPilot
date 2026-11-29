"""Root cause RC-3 (banking_cards_benchmark pilot, 2026-11-22): the retriever adds a small code table referenced by a selected
table ("lookup") only when it has at most LOOKUP_MAX_COLS = 6 columns. Enterprise code tables carry audit and attribute columns
(17-33 columns for 4-50 rows in that database: response codes, merchant category codes, card networks, governorates), so none of
them could be added and questions asking for their descriptions lost the table. Generic reproduction: an opaque, wide code table
(no name overlap with the question) reached only through the declared reference of the fact table."""
import os
import random
import sqlite3
import tempfile

from core import db_connector
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore


def _build(extra_cols=14, seed=3):
    rnd = random.Random(seed)
    d = tempfile.mkdtemp()
    p = os.path.join(d, "w.db")
    con = sqlite3.connect(p)
    attrs = ", ".join(f"T44_A{i:02d} VARCHAR(8)" for i in range(extra_cols))
    con.execute(f"CREATE TABLE TB0044 (T44_CD CHAR(2) PRIMARY KEY, T44_NM VARCHAR(30), {attrs}, T44_CRTDT DATE, T44_CRTBY VARCHAR(12))")
    codes = ["VI", "MC", "AX", "UP"]
    for i, c in enumerate(codes):
        con.execute(f"INSERT INTO TB0044 VALUES (?, ?, {', '.join('?' * extra_cols)}, ?, ?)",
                    [c, ["Visa", "Mastercard", "Amex", "UnionPay"][i]] + [f"x{rnd.randint(1, 9)}" for _ in range(extra_cols)]
                    + ["2020-01-01", "SYS"])
    con.execute("CREATE TABLE CARD_TXN (TXN_ID INTEGER PRIMARY KEY, TXN_DT DATE, TXN_AMT NUMERIC(15,3), "
                "NTWK_CD CHAR(2) REFERENCES TB0044(T44_CD))")
    con.executemany("INSERT INTO CARD_TXN VALUES (?,?,?,?)",
                    [(i, f"2024-0{rnd.randint(1, 9)}-1{rnd.randint(0, 9)}", round(rnd.uniform(1, 900), 3), rnd.choice(codes))
                     for i in range(1, 501)])
    con.execute("CREATE TABLE CUST_MST (CUST_ID INTEGER PRIMARY KEY, CUST_NM VARCHAR(40))")
    con.executemany("INSERT INTO CUST_MST VALUES (?,?)", [(i, f"customer {i}") for i in range(1, 101)])
    con.commit()
    con.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    sch = db_connector.introspect_schema(eng)
    st = VectorStore(os.path.join(d, "v.db"))
    m = indexer.IndexManager(st, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    m.ensure(1, "k", eng, sch, label="w", db_type="sqlite", wait=True)
    return st, sch


def test_wide_code_table_with_a_label_is_added_as_a_lookup():
    st, sch = _build()
    r = retriever.build_context(st, 1, "k", sch, "How many card transactions were there in 2024 for each card network? Show the network.")
    assert "CARD_TXN" in r.tables + r.connectors
    assert "TB0044" in r.tables + r.connectors
    assert "T44_NM" in r.context


def test_label_detection_needs_a_text_label_column():
    st, sch = _build()
    assert retriever._is_label_table(sch, "TB0044")       # T44_NM: a name
    assert not retriever._is_label_table(sch, "CARD_TXN")  # ids, a date, an amount and a code: no label
