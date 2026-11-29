import pytest

from config import Config
from core import db_connector
from core.rag import embeddings, retriever
from tests.conftest import build_index, connect

Q_SPEND = "Which customers spent the most money last year?"


def _included(r):
    return set(r.tables) | set(r.connectors)


def _joins(r):
    return {(a, b, c, d): kind for a, b, c, d, kind in r.relationships_included}


def test_spending_question_on_shop(manager, shop_path, store):
    engine, schema = build_index(manager, shop_path)
    r = retriever.build_context(store, 1, "k", schema, Q_SPEND)
    assert not r.insufficient and {"customers", "orders"} <= _included(r) and ({"payments", "order_items"} & _included(r))
    assert _joins(r)[("orders", "customer_id", "customers", "customer_id")] == "verified"
    assert "amount" in r.columns_included.get("payments", ["amount"])
    assert r.analysis["intent"] == "ranking" and r.analysis["temporal"]


@pytest.mark.parametrize("fixture,kind", [("obf_path", "verified"), ("obf_bare_path", "inferred")])
def test_poorly_named_schema_retrieval_and_join_kind(request, manager, store, fixture, kind):
    engine, schema = build_index(manager, request.getfixturevalue(fixture))
    r = retriever.build_context(store, 1, "k", schema, Q_SPEND)
    assert {"TBL_CST_MST", "TBL_ORD_HDR"} <= _included(r)
    assert {"AMT_01", "DT_02", "CST_NO"} <= set(r.columns_included["TBL_ORD_HDR"])
    assert _joins(r)[("TBL_ORD_HDR", "CST_NO", "TBL_CST_MST", "CST_NO")] == kind
    if kind == "inferred":
        assert "INFERRED" in r.context and "not a declared foreign key" in r.context and r.inferred_relationships_used
    else:
        assert "VERIFIED foreign key: TBL_ORD_HDR.CST_NO = TBL_CST_MST.CST_NO" in r.context


@pytest.mark.parametrize("question,expected", [
    ("What is the average salary per department?", {"TBL_EMP_MST", "TBL_DPT_MST"}),
    ("top 5 products by quantity sold", {"TBL_PRD_MST", "TBL_ORD_DTL"}),
    ("revenue by product category", {"TBL_CAT_MST", "TBL_PRD_MST", "TBL_ORD_DTL"}),
])
def test_multi_table_questions_get_complete_join_paths(manager, obf_bare_path, store, question, expected):
    engine, schema = build_index(manager, obf_bare_path)
    r = retriever.build_context(store, 1, "k", schema, question)
    assert expected <= _included(r)
    path_tables = {t for a, _, b, _, _ in r.relationships_included for t in (a, b)}
    assert expected <= path_tables


def test_unclear_columns_are_flagged_in_context(manager, obf_bare_path, store):
    engine, schema = build_index(manager, obf_bare_path)
    r = retriever.build_context(store, 1, "k", schema, "show me the X17 values")
    assert "TBL_MISC_01" in _included(r) and "unclear meaning" in r.context


def test_large_database_context_is_small_and_correct(manager, large_path, store):
    engine, schema = build_index(manager, large_path)
    assert len(schema.tables) > 120
    r = retriever.build_context(store, 1, "k", schema, Q_SPEND)
    assert {"customers", "orders"} <= _included(r)
    assert len(r.context) < 0.25 * len(schema.schema_text)
    assert not [t for t in _included(r) if t.split("_")[-1].isdigit()]


def test_similar_table_names_are_flagged_as_ambiguous(manager, large_path, store):
    engine, schema = build_index(manager, large_path)
    r = retriever.build_context(store, 1, "k", schema, "show customers")
    assert "customers" in r.tables
    if "customers_archive" in r.tables:
        assert "look similar" in r.context


def test_nonsense_question_asks_for_clarification(manager, shop_path, store):
    engine, schema = build_index(manager, shop_path)
    r = retriever.build_context(store, 1, "k", schema, "xyzzy plugh quux")
    assert r.insufficient and "couldn't find" in r.clarification and r.context == ""


def test_llm_query_expansion_rescues_weak_retrieval(manager, shop_path, store, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "RAG_LLM_QUERY_EXPANSION", True)
    r = retriever.build_context(store, 1, "k", schema, "zork blorp", analyzer=lambda q, h: {
        "intent": "lookup", "concepts": ["customer"], "search_terms": ["email", "city"]})
    assert not r.insufficient and "customers" in r.tables and r.analysis["llm_used"]


def test_keyword_only_mode_when_vector_service_fails(manager, shop_path, store, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(embeddings.LocalHashEmbeddings, "embed_query",
                        lambda self, t: (_ for _ in ()).throw(embeddings.EmbeddingError("down")))
    r = retriever.build_context(store, 1, "k", schema, Q_SPEND)
    assert r.mode == "keyword-only" and {"customers", "orders"} <= _included(r)
    assert any("Semantic (vector) search was unavailable" in w for w in r.warnings)


def test_stale_knowledge_about_removed_objects_is_never_used(manager, fresh_db, store):
    engine, schema = build_index(manager, fresh_db)
    with engine.begin() as c:
        c.exec_driver_sql("DROP TABLE shipments")
    live = db_connector.introspect_schema(engine)
    r = retriever.build_context(store, 1, "k", live, "which carrier shipped the order")
    assert "shipments" not in _included(r) and "shipments" not in r.context


def test_follow_up_keeps_tables_from_previous_sql(manager, shop_path, store):
    engine, schema = build_index(manager, shop_path)
    history = [{"role": "user", "content": "average salary per department"}]
    r = retriever.build_context(store, 1, "k", schema, "only for hires after 2020", history,
                                previous_sql="SELECT d.department_name FROM employees e JOIN departments d ON d.department_id = e.department_id")
    assert {"employees", "departments"} <= _included(r)


def test_context_respects_budget_and_hides_credentials(manager, large_path, store, monkeypatch):
    engine, schema = build_index(manager, large_path)
    monkeypatch.setattr(Config, "RAG_CONTEXT_MAX_CHARS", 2500)
    r = retriever.build_context(store, 1, "k", schema, Q_SPEND)
    assert len(r.context) <= 2600
    assert large_path not in r.context and "sqlite:///" not in r.context and "@example.com" not in r.context


def test_other_users_index_is_unreachable(manager, shop_path, store):
    engine, schema = build_index(manager, shop_path, user_id=1)
    with pytest.raises(Exception):
        retriever.build_context(store, 2, "k", schema, Q_SPEND)


@pytest.fixture()
def solar_path(tmp_path):
    import sqlite3
    p = tmp_path / "solar.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE SITE_REG (site_id INTEGER PRIMARY KEY, site_nm TEXT, gov TEXT);
        CREATE TABLE INV_UNIT (inv_id INTEGER PRIMARY KEY, site_id INTEGER, mfr TEXT, rated_kw INTEGER);
        CREATE TABLE MNT_EVT (evt_id INTEGER PRIMARY KEY, inv_id INTEGER, evt_dt TEXT, dwn_hrs INTEGER);
        CREATE TABLE WX_OBS (obs_id INTEGER PRIMARY KEY, site_id INTEGER, obs_dt TEXT, irr_wm2 INTEGER);
    """)
    con.executemany("INSERT INTO SITE_REG VALUES (?,?,?)", [(i, f"site {i}", ["MAAN", "AQABA"][i % 2]) for i in range(1, 6)])
    con.executemany("INSERT INTO INV_UNIT VALUES (?,?,?,?)", [(i, 1 + i % 5, ["SMA", "ABB"][i % 2], 100 * i) for i in range(1, 21)])
    con.executemany("INSERT INTO MNT_EVT VALUES (?,?,?,?)", [(i, 1 + i % 20, "2025-01-01", i % 9) for i in range(1, 81)])
    con.executemany("INSERT INTO WX_OBS VALUES (?,?,?,?)", [(i, 1 + i % 5, "2025-01-01", i % 900) for i in range(1, 61)])
    con.commit()
    con.close()
    return str(p)


def test_question_words_abbreviated_by_identifiers_are_found(manager, solar_path, store):
    """downtime -> MNT_EVT.dwn_hrs (column), inverter -> INV_UNIT (table name): found instead of a 'couldn't find anything' refusal."""
    engine, schema = build_index(manager, solar_path)
    r = retriever.build_context(store, 1, "k", schema, "Total downtime hours per inverter manufacturer")
    assert not r.insufficient and {"MNT_EVT", "INV_UNIT"} <= _included(r)


def test_abbreviation_hits_skip_words_the_schema_already_contains(manager, solar_path, store):
    engine, schema = build_index(manager, solar_path)
    an = retriever.analyze_heuristic("Total downtime per inverter")
    hits = retriever._abbreviation_hits(schema, an)
    assert hits["INV_UNIT"][retriever._stem("inverter")] == retriever.ABBREV_TABLE_WEIGHT
    assert hits["MNT_EVT"][retriever._stem("downtime")] == retriever.ABBREV_COLUMN_WEIGHT
    bags = {t: {} for t in schema.tables}
    bags["WX_OBS"][retriever._stem("inverter")] = 1.0  # some table's own vocabulary already says 'inverter'
    assert retriever._stem("inverter") not in retriever._abbreviation_hits(schema, an, bags).get("INV_UNIT", {})


def test_value_linking_finds_the_table_of_a_named_value(manager, tmp_path, store):
    import sqlite3
    from core.rag import value_linking
    p = tmp_path / "club.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE member (member_id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT, link_to_major INTEGER);
        CREATE TABLE major (major_id INTEGER PRIMARY KEY, major_name TEXT, department TEXT);
        CREATE TABLE event (event_id INTEGER PRIMARY KEY, event_name TEXT, type TEXT);
        INSERT INTO major VALUES (1, 'Physics', 'Science'); INSERT INTO member VALUES (1, 'Brent', 'Thomason', 1);
        INSERT INTO event VALUES (1, 'Women''s Soccer', 'Game');
    """)
    con.commit()
    con.close()
    engine, schema = build_index(manager, str(p))
    q = "What was Brent Thomason's major?"
    hits = value_linking.link_values(engine, schema, q)
    assert {(h["table"], h["column"]) for h in hits} >= {("member", "first_name"), ("member", "last_name")}
    r = retriever.build_context(store, 1, "k", schema, q, value_hits=hits)
    assert {"member", "major"} <= _included(r) and "member.first_name = 'Brent'" in r.context
    assert value_linking.link_values(engine, schema, "Did anyone attend the 'Women's Soccer' event?")[0]["table"] == "event"
    assert value_linking.candidate_values("How many projects were started in 2024 at 8:00?") == []
    # data protection: a column the user may not see is never probed
    assert value_linking.link_values(engine, schema, q, visible_columns={"major.major_name"}) == []


def test_imported_documentation_reaches_retrieval(manager, tmp_path, store):
    import sqlite3
    from core import doc_import
    p = tmp_path / "fin.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE district (district_id INTEGER PRIMARY KEY, A2 TEXT, A11 INTEGER);
        CREATE TABLE account (account_id INTEGER PRIMARY KEY, district_id INTEGER REFERENCES district(district_id), frequency TEXT);
        INSERT INTO district VALUES (1, 'Praha', 12000); INSERT INTO account VALUES (1, 1, 'monthly');
    """)
    con.commit()
    con.close()
    engine, schema = build_index(manager, str(p))
    csv_text = ("original_column_name,column_name,column_description,data_format,value_description\n"
                "A2,district_name,district_name,text,\nA11,average salary,average salary,integer,\nA99,x,y,int,\n")
    res = doc_import.import_rows(store, 1, "k", schema, doc_import.parse_rows(csv_text, table="district"))
    assert res["imported"] == 2 and res["rejected"] == ["district.A99"]
    build_index(manager, str(p), force=True)
    r = retriever.build_context(store, 1, "k", schema, "Which district has the highest average salary?")
    assert "district" in r.tables and "average salary" in r.context


def test_candidate_document_memo_is_scoped_to_the_owner(manager, shop_path, store):
    import pytest
    from core.rag.vector_store import VectorStoreError
    engine, schema = build_index(manager, shop_path)
    index = store.get_index(1, "k")
    keys = [d["object_key"] for d in store.get_docs(1, index["id"], doc_type="table")][:3]
    assert retriever._docs_by_key(store, 1, index, keys)  # the owner reads (and fills the memo)
    with pytest.raises(VectorStoreError):  # another user asking for the same index id gets nothing from the memo
        retriever._docs_by_key(store, 2, index, keys)



def test_weighted_lru_keeps_many_small_entries_and_bounds_large_ones():
    from core.rag.lru import WeightedLRU
    evicted = []
    c = WeightedLRU(100, on_evict=evicted.append)
    for i in range(50):
        c.put(i, f"v{i}", 2)            # 50 small indexes fit together (weight 100)
    assert len(c) == 50 and c.get(0) == "v0"
    c.put("big", "B", 60)               # a large index evicts the least recently used entries only
    assert c.get("big") == "B" and c.get(0) == "v0" and c.get(1) is None and evicted
    c.put("huge", "H", 1000)            # heavier than the budget: not cached
    assert c.get("huge") is None and c.stats()["weight"] <= 100
