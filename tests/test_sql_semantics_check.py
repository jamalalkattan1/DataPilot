"""Deterministic checks for executable-but-wrong SQL (core/sql_semantics_check.py)."""
import sqlite3

import pytest

from core import db_connector, sql_semantics_check as chk


@pytest.fixture()
def billing(tmp_path):
    p = tmp_path / "billing.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE inv (inv_id INTEGER PRIMARY KEY, cust_id INTEGER, inv_amt REAL);
        CREATE TABLE pmt (pmt_id INTEGER PRIMARY KEY, inv_id INTEGER, pmt_amt REAL);
        CREATE TABLE cust (cust_id INTEGER PRIMARY KEY, cust_typ TEXT);
        INSERT INTO cust VALUES (1, 'CORP'), (2, 'RETAIL');
        INSERT INTO inv VALUES (10, 1, 100), (11, 2, 50);
        INSERT INTO pmt VALUES (1, 10, 40), (2, 10, 60), (3, 11, 50);
    """)
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    yield engine, db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)


def test_sum_across_a_one_to_many_join_is_a_fan_out(billing):
    engine, schema = billing
    f = chk.fanout_findings("SELECT SUM(i.inv_amt), SUM(p.pmt_amt) FROM inv i JOIN pmt p ON p.inv_id = i.inv_id", schema, engine)
    assert len(f) == 1 and "Fan-out: inv is joined to pmt" in f[0] and "SUM(inv.inv_amt)" in f[0]


def test_join_to_a_unique_key_is_not_a_fan_out(billing):
    engine, schema = billing
    assert chk.fanout_findings("SELECT c.cust_typ, SUM(i.inv_amt) FROM inv i JOIN cust c ON c.cust_id = i.cust_id GROUP BY c.cust_typ",
                               schema, engine) == []
    assert chk.fanout_findings("SELECT (SELECT SUM(inv_amt) FROM inv), (SELECT SUM(pmt_amt) FROM pmt)", schema, engine) == []


def test_fan_out_through_a_chain_of_joins(billing):
    engine, schema = billing
    sql = "SELECT c.cust_typ, SUM(c.cust_id) FROM cust c JOIN inv i ON i.cust_id = c.cust_id JOIN pmt p ON p.inv_id = i.inv_id GROUP BY 1"
    assert chk.fanout_findings(sql, schema, engine)


@pytest.mark.parametrize("sql,question,flagged", [
    ("SELECT * FROM a WHERE sts = 'ACTIVE'", "What is the balance of each account?", True),
    ("SELECT * FROM a WHERE sts = 'ACTIVE'", "Which customers have multiple active accounts?", False),
    ("SELECT * FROM c WHERE cust_typ = 'CORP'", "Which corporate customers have the highest exposure?", False),
    ("SELECT * FROM t WHERE txn_typ = 'INTL_TRANSFER'", "How many international transfers were settled?", False),
    ("SELECT * FROM t WHERE txn_typ IN ('TRANSFER', 'FEE')", "Total completed transfers", True),
    ("SELECT * FROM t WHERE flg = 'Y'", "How many estimated readings are there?", False),
    ("SELECT * FROM i WHERE sts <> 'PAID'", "Which loans have overdue installments?", False),
])
def test_filters_must_be_grounded_in_the_question(sql, question, flagged):
    assert bool(chk.ungrounded_findings(sql, question)) is flagged


def test_a_date_range_needs_a_time_expression_in_the_question():
    sql = "SELECT SUM(x) FROM r WHERE evt_dt >= '2024-03-07' AND evt_dt < '2025-10-27'"
    assert chk.ungrounded_findings(sql, "Total roaming charges by visited network")
    assert not chk.ungrounded_findings(sql, "Total roaming charges since March 2024")
    assert not chk.ungrounded_findings("SELECT 1 FROM i WHERE due_dt < '2025-06-30'", "Which loans have overdue installments?")


def test_sql_inside_a_verbose_reply_is_recovered_and_a_real_clarification_is_kept():
    from core import llm_engine
    reply = ("CLARIFICATION: The error indicates that acc_typ is not in sub_mst. The corrected SQL statement is:\n"
             "```sql\nSELECT b.acc_typ, COUNT(*) FROM sub_mst s JOIN bill_acc b ON b.acc_id = s.acc_id GROUP BY b.acc_typ\n```")
    assert llm_engine.split_clarification(reply) == ("sql", "SELECT b.acc_typ, COUNT(*) FROM sub_mst s JOIN bill_acc b ON b.acc_id = s.acc_id GROUP BY b.acc_typ")
    assert llm_engine.split_clarification("CLARIFICATION: Which region do you mean?") == ("clarification", "Which region do you mean?")


def test_repair_hint_names_the_owning_table_and_the_join(billing):
    _engine, schema = billing
    hint = chk.repair_hints("Unknown column: cust_typ", "SELECT cust_typ, SUM(inv_amt) FROM inv GROUP BY cust_typ", schema,
                            [["inv", "cust_id", "cust", "cust_id", "verified"]])
    assert "cust_typ is in table cust" in hint and "JOIN cust ON inv.cust_id = cust.cust_id" in hint


def test_repair_hint_ranks_the_closest_existing_column_first(billing):
    _engine, schema = billing
    hint = chk.repair_hints("Unknown column: cust_kind", "SELECT cust_kind FROM cust", schema)
    assert hint.startswith("There is no column cust_kind") and "cust.cust_typ" in hint


def test_fan_out_is_still_checked_after_a_repair(manager, shop_path, monkeypatch):
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import text_to_sql, sql_semantics_check
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(sql_semantics_check, "fanout_findings", lambda *a, **k: ["Fan-out: test finding"])
    llm = FakeLLM(lambda q, c: "SELECT customer_id FROM customers", repair_fn=lambda *a: "SELECT customer_id FROM customers")
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="List all customers", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "blocked" and "Fan-out" in out.error  # never a figure known to be inflated


def test_a_join_that_skips_a_table_is_flagged_with_the_known_path(billing):
    _engine, schema = billing
    rels = [["inv", "cust_id", "cust", "cust_id", "inferred"], ["pmt", "inv_id", "inv", "inv_id", "inferred"]]
    bad = [{"left_table": "pmt", "left_column": "inv_id", "right_table": "cust", "right_column": "cust_id"}]
    f = chk.unknown_join_findings(bad, schema, rels)
    assert len(f) == 1 and "does not follow any known relationship" in f[0]
    assert "pmt.inv_id = inv.inv_id" in f[0] and "inv.cust_id = cust.cust_id" in f[0]
    good = [{"left_table": "pmt", "left_column": "inv_id", "right_table": "inv", "right_column": "inv_id"},
            {"left_table": "inv", "left_column": "cust_id", "right_table": "cust", "right_column": "cust_id"}]
    assert chk.unknown_join_findings(good, schema, rels) == []


def test_a_column_shared_by_equijoined_tables_is_qualified(billing):
    _engine, schema = billing
    sql = "SELECT inv_id, SUM(pmt_amt) FROM inv JOIN pmt ON inv.inv_id = pmt.inv_id GROUP BY inv_id"
    fixed = chk.qualify_equijoined_columns(sql, schema)
    assert "inv.inv_id" in fixed.split("FROM")[0] and "GROUP BY inv.inv_id" in fixed
    # a shared name that is NOT the join column stays ambiguous (left to validation and repair)
    other = "SELECT cust_id FROM inv JOIN cust ON inv.inv_id = cust.cust_id"
    assert chk.qualify_equijoined_columns(other, schema) == other


def test_a_failed_repair_of_a_heuristic_finding_falls_back_to_the_first_sql(manager, shop_path):
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import text_to_sql
    engine, schema = build_index(manager, shop_path)
    first = "SELECT customer_id FROM customers WHERE city = 'Zurich'"
    llm = FakeLLM(lambda q, c: first, repair_fn=lambda *a: "CLARIFICATION: The error says the filter in the query is not asked for.")
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="List all customers", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "ok" and "Zurich" in out.sql and any("Check this answer" in w for w in out.warnings)


@pytest.mark.parametrize("samples,expect_replaced", [
    (["SELECT COUNT(*) FROM customers", "SELECT COUNT(*) FROM customers"], True),   # 2 agreeing samples outvote the main answer
    (["SELECT COUNT(*) FROM customers", "SELECT 7"], False),                        # 1 vs 1: the main answer stays
])
def test_self_consistency_vote(manager, shop_path, monkeypatch, samples, expect_replaced):
    from config import Config
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import text_to_sql
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 3)
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, c: "SELECT COUNT(*) FROM orders")
    it = iter(samples)
    llm.sample_fn = lambda q, c: next(it)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many customers are there?", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "ok" and llm.calls.count("rag_sql_sample") == 2
    assert ("customers" in out.sql) is expect_replaced and bool(out.candidates.get("replaced_main")) is expect_replaced


def test_a_finding_triggers_exactly_one_repair_round(manager, shop_path):
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import text_to_sql
    engine, schema = build_index(manager, shop_path)
    first = "SELECT customer_id FROM customers WHERE city = 'Zurich'"
    llm = FakeLLM(lambda q, c: first, repair_fn=lambda question, ctx, failed, error: first)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="List all customers", history=[],
                                   manager=manager, llm=llm)
    assert llm.calls == ["rag_sql", "repair"] and out.status == "ok"  # the repaired SQL is not checked again


def test_repair_hint_for_a_join_on_a_column_the_table_lacks_gives_the_path(billing):
    _engine, schema = billing
    rels = [["inv", "cust_id", "cust", "cust_id", "inferred"], ["pmt", "inv_id", "inv", "inv_id", "inferred"]]
    sql = "SELECT c.cust_typ, SUM(p.pmt_amt) FROM cust c JOIN pmt p ON c.cust_id = p.cust_id GROUP BY c.cust_typ"
    hint = chk.repair_hints("Unknown column: cust_id", sql, schema, rels)
    assert "Table pmt has no column cust_id" in hint and "pmt.inv_id = inv.inv_id" in hint and "inv.cust_id = cust.cust_id" in hint


@pytest.mark.parametrize("sql,flagged", [
    ("SELECT COUNT(DISTINCT ttl_id) FROM hld WHERE sts = 'WAIT' GROUP BY ttl_id HAVING COUNT(hld_id) > 2", True),
    ("SELECT h.ttl_id, COUNT(DISTINCT h.ttl_id) FROM hld h GROUP BY h.ttl_id", True),
    ("SELECT COUNT(*) FROM (SELECT ttl_id FROM hld GROUP BY ttl_id HAVING COUNT(*) > 2) g", False),
    ("SELECT br_id, COUNT(DISTINCT ttl_id) FROM hld GROUP BY br_id", False),
    ("SELECT a.k, COUNT(DISTINCT b.k) FROM a JOIN b ON a.x = b.x GROUP BY a.k", False),
])
def test_count_distinct_of_the_grouping_column_is_flagged(sql, flagged):
    assert bool(chk.degenerate_count_findings(sql)) is flagged


def test_a_total_answered_by_counting_rows_is_flagged_when_a_count_column_exists(tmp_path):
    p = tmp_path / "museum.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE gal (rm_id INTEGER PRIMARY KEY, flr INTEGER);
        CREATE TABLE vis_log (id INTEGER PRIMARY KEY, rm_id INTEGER, vis_n INTEGER, ord_qty INTEGER);
        INSERT INTO gal VALUES (1, 1); INSERT INTO vis_log VALUES (1, 1, 40, 2);
    """)
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    schema = db_connector.introspect_schema(engine)
    rows = "SELECT g.flr, COUNT(*) FROM vis_log v JOIN gal g ON g.rm_id = v.rm_id GROUP BY g.flr"
    assert "SUM(vis_log.vis_n)" in chk.aggregation_choice_findings(rows, "Total visitors per floor", schema)[0]
    assert not chk.aggregation_choice_findings(rows, "How many log entries per floor?", schema)  # no total asked
    assert not chk.aggregation_choice_findings(rows, "Total number of entries per floor", schema)  # no count column named so
    summed = "SELECT g.flr, SUM(v.vis_n) FROM vis_log v JOIN gal g ON g.rm_id = v.rm_id GROUP BY g.flr"
    assert not chk.aggregation_choice_findings(summed, "Total visitors per floor", schema)
    db_connector.dispose_engine(engine)


@pytest.mark.parametrize("sql,question,flagged", [
    ("SELECT roam_chg, vplmn FROM roam_evt", "Total roaming charges by visited network", True),
    ("SELECT vplmn, SUM(roam_chg) FROM roam_evt GROUP BY vplmn", "Total roaming charges by visited network", False),
    ("SELECT txn_id FROM t WHERE sts = 'REVERSED'", "Which transactions were reversed?", False),
    ("SELECT name FROM c", "How many customers are there?", True),
])
def test_a_total_or_count_without_any_aggregate_is_flagged(sql, question, flagged):
    assert bool(chk.missing_aggregation_findings(sql, question)) is flagged


def test_repair_hint_for_an_invented_table_names_the_abbreviating_table(tmp_path):
    p = tmp_path / "lease.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE BLDG (bldg_id INTEGER PRIMARY KEY, bldg_nm TEXT);"
                      "CREATE TABLE RNT_PMT (pmt_id INTEGER PRIMARY KEY, ls_id INTEGER, pd_amt REAL);")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    schema = db_connector.introspect_schema(engine)
    hint = chk.repair_hints("Query references unknown table(s): rents", "SELECT SUM(rent) FROM rents", schema)
    assert hint.startswith("There is no table rents") and "RNT_PMT" in hint
    db_connector.dispose_engine(engine)


def test_a_degenerate_count_of_groups_is_rewritten_to_count_the_groups(tmp_path):
    p = tmp_path / "holds.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE hld (hld_id INTEGER PRIMARY KEY, ttl_id INTEGER, sts TEXT);"
                      "INSERT INTO hld VALUES (1,1,'WAIT'),(2,1,'WAIT'),(3,1,'WAIT'),(4,2,'WAIT'),(5,3,'WAIT'),(6,3,'WAIT'),(7,3,'WAIT');")
    con.commit()
    sql = "SELECT COUNT(DISTINCT ttl_id) FROM hld WHERE sts = 'WAIT' GROUP BY ttl_id HAVING COUNT(hld_id) > 2 LIMIT 100"
    fixed = chk.rewrite_degenerate_count(sql)
    assert con.execute(fixed).fetchall() == [(2,)] and not chk.degenerate_count_findings(fixed)
    ok = "SELECT br_id, COUNT(DISTINCT ttl_id) FROM hld GROUP BY br_id"
    assert chk.rewrite_degenerate_count(ok) == ok
    con.close()


def test_a_scalar_fan_out_is_repaired_by_pre_aggregation(billing):
    engine, schema = billing
    sql = "SELECT SUM(i.inv_amt) AS invoiced, SUM(p.pmt_amt) AS paid FROM inv i JOIN pmt p ON p.inv_id = i.inv_id"
    fixed = chk.rewrite_scalar_fanout(sql, schema)
    assert fixed != sql and not chk.fanout_findings(fixed, schema, engine)
    from core import query_executor
    row = query_executor.execute_query(engine, fixed, 10, 10)["rows"][0]
    assert list(row.values()) == [150, 150]  # the join would have given 240 invoiced
    grouped = "SELECT c.cust_typ, SUM(i.inv_amt) FROM inv i JOIN pmt p ON p.inv_id = i.inv_id JOIN cust c ON c.cust_id = i.cust_id GROUP BY c.cust_typ"
    assert chk.rewrite_scalar_fanout(grouped, schema) == grouped  # grouped fan-outs are left to the repair loop
    mixed = "SELECT SUM(i.inv_amt) FROM inv i JOIN pmt p ON p.inv_id = i.inv_id WHERE p.pmt_amt > i.inv_amt"
    assert chk.rewrite_scalar_fanout(mixed, schema) == mixed  # a condition across both tables cannot be split


def test_pipeline_answers_a_scalar_fan_out_instead_of_blocking(manager, tmp_path):
    from tests.conftest import FakeLLM, SessionStub, build_index
    from core import text_to_sql
    p = tmp_path / "bill.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE inv (inv_id INTEGER PRIMARY KEY, inv_amt REAL);
        CREATE TABLE pmt (pmt_id INTEGER PRIMARY KEY, inv_id INTEGER REFERENCES inv(inv_id), pmt_amt REAL);
        INSERT INTO inv VALUES (10, 100), (11, 50);
        INSERT INTO pmt VALUES (1, 10, 40), (2, 10, 60), (3, 11, 50);
    """)
    con.commit()
    con.close()
    engine, schema = build_index(manager, str(p))
    llm = FakeLLM(lambda q, c: "SELECT SUM(inv.inv_amt) AS invoiced, SUM(pmt.pmt_amt) AS paid FROM inv JOIN pmt ON pmt.inv_id = inv.inv_id")
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="Total invoiced and total paid", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "ok" and list(out.result["rows"][0].values()) == [150, 150]
    assert any("own table" in w for w in out.warnings)


@pytest.fixture()
def ledger(tmp_path):
    p = tmp_path / "gl.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE gl_acct (gl_cd TEXT PRIMARY KEY, gl_nm TEXT, gl_typ TEXT);
        CREATE TABLE gl_ent (ent_id INTEGER PRIMARY KEY, gl_cd TEXT, dr_amt REAL, br_id INTEGER, ent_dt TEXT);
        CREATE TABLE branch (br_id INTEGER PRIMARY KEY, br_nm TEXT);
        INSERT INTO gl_acct VALUES ('1000', 'Cash', 'ASSET'); INSERT INTO branch VALUES (1, 'Main');
        INSERT INTO gl_ent VALUES (1, '1000', 5, 1, '2025-01-01');
    """)
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    yield engine, db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)


@pytest.mark.parametrize("sql,question,kind", [
    ("SELECT a.gl_nm, SUM(e.dr_amt) FROM gl_ent e JOIN gl_acct a ON a.gl_cd = e.gl_cd GROUP BY a.gl_nm",
     "Total debit amount by GL account type", "gl_acct.gl_typ matches it"),
    ("SELECT a.gl_typ, SUM(e.dr_amt) FROM gl_ent e JOIN gl_acct a ON a.gl_cd = e.gl_cd GROUP BY a.gl_typ",
     "Total debit amount by GL account type", None),
    ("SELECT substr(ent_dt, 1, 7), COUNT(*) FROM gl_ent GROUP BY substr(ent_dt, 1, 7)",
     "What is the monthly entry volume by branch?", "br_id matches it"),
    ("SELECT b.br_nm, COUNT(*) FROM gl_ent e JOIN branch b ON b.br_id = e.br_id GROUP BY b.br_nm",
     "How many entries does each branch hold?", None),
    ("SELECT a.gl_typ, AVG(e.dr_amt) FROM gl_ent e JOIN gl_acct a ON a.gl_cd = e.gl_cd GROUP BY a.gl_typ",
     "Average debit per entry for each account type", None),
])
def test_grouping_is_grounded_in_the_question(ledger, sql, question, kind):
    _engine, schema = ledger
    f = chk.grouping_findings(sql, question, schema)
    assert (kind is None and not f) or (kind is not None and f and kind in f[0]), f


def test_a_column_qualified_with_the_wrong_table_is_requalified_when_unambiguous(billing):
    _engine, schema = billing
    sql = "SELECT c.cust_typ, SUM(c.inv_amt) FROM inv i JOIN cust c ON c.cust_id = i.cust_id GROUP BY c.cust_typ"
    fixed = chk.requalify_misplaced_columns(sql, schema)
    assert "SUM(i.inv_amt)" in fixed and "c.cust_typ" in fixed
    ok = "SELECT c.cust_typ, SUM(i.inv_amt) FROM inv i JOIN cust c ON c.cust_id = i.cust_id GROUP BY c.cust_typ"
    assert chk.requalify_misplaced_columns(ok, schema) == ok  # valid columns are never touched
    amb = "SELECT p.cust_id FROM inv i JOIN cust c ON c.cust_id = i.cust_id JOIN pmt p ON p.inv_id = i.inv_id"
    assert chk.requalify_misplaced_columns(amb, schema) == amb  # two possible owners: left for validation and repair


@pytest.mark.parametrize("sql,changed", [
    ("SELECT (SELECT COUNT(id) FROM c WHERE cur = 'EUR') / (SELECT COUNT(id) FROM c WHERE cur = 'CZK')", True),
    ("SELECT SUM(x) / COUNT(*) FROM t", True),
    ("SELECT CAST(SUM(x) AS REAL) / COUNT(*) FROM t", False),
    ("SELECT COUNT(*) * 100.0 / (SELECT COUNT(*) FROM t) FROM t", False),
    ("SELECT amount / 2 FROM t", False),
])
def test_integer_division_of_aggregates_is_made_real(sql, changed):
    out = chk.fix_integer_division(sql, "sqlite")
    assert (out != sql) is changed and ("CAST(" in out if changed else True)
    assert chk.fix_integer_division(sql, "mysql") == sql


def test_ratio_of_counts_is_not_truncated(tmp_path):
    p = tmp_path / "r.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE c (id INTEGER PRIMARY KEY, cur TEXT); INSERT INTO c (cur) VALUES ('EUR'),('CZK'),('CZK'),('CZK');")
    sql = chk.fix_integer_division("SELECT (SELECT COUNT(id) FROM c WHERE cur = 'EUR') / (SELECT COUNT(id) FROM c WHERE cur = 'CZK')")
    assert abs(con.execute(sql).fetchone()[0] - 1 / 3) < 1e-9
    con.close()



def test_requalification_never_rewrites_a_join_condition(billing):
    _engine, schema = billing
    # pmt has no cust_id: the join needs the inv table; re-qualifying to the only owner in scope would create c.cust_id = c.cust_id
    bad_join = "SELECT c.cust_typ, SUM(p.pmt_amt) FROM pmt p JOIN cust c ON p.cust_id = c.cust_id GROUP BY c.cust_typ"
    assert chk.requalify_misplaced_columns(bad_join, schema) == bad_join
    where_eq = "SELECT p.pmt_amt FROM pmt p JOIN inv i ON i.inv_id = p.inv_id WHERE p.cust_id = i.cust_id"
    assert chk.requalify_misplaced_columns(where_eq, schema) == where_eq


@pytest.mark.parametrize("question,dims", [
    ("top customers by amount", []),
    ("Rank products by revenue", []),
    ("Which branches have the highest loans by total balance?", []),
    ("Total sales by region", [["region"]]),
    ("Total amount by branch and currency", [["branch"], ["currency"]]),
])
def test_ranking_criteria_and_measures_are_not_grouping_dimensions(question, dims):
    assert chk.dimension_phrases(question) == dims


def test_ranking_cue_alone_excludes_the_by_phrase():
    assert chk.dimension_phrases("top drivers by kilometres") == []          # head is not a measure word: the ranking cue decides
    assert chk._RANK_CUE.search("top") and "\x08" not in chk._RANK_CUE.pattern


def test_uniqueness_probe_is_time_limited(tmp_path, monkeypatch):
    """The fan-out check's GROUP BY probe runs read-only with a time limit; on timeout uniqueness is unknown (no finding)."""
    import sqlite3
    from core import db_connector, sql_semantics_check as sc
    p = str(tmp_path / "big.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t (id INTEGER, k INTEGER)")
    c.executemany("INSERT INTO t VALUES (?, ?)", [(i, i % 1000) for i in range(60000)])
    c.commit()
    c.close()
    eng = db_connector.connect("sqlite", sqlite_path=p)
    schema = db_connector.introspect_schema(eng)
    sc._probe_cache.clear()
    monkeypatch.setattr(sc, "UNIQUENESS_PROBE_SECONDS", -1)   # already expired (the clock has ~15 ms resolution)
    assert sc._is_unique(eng, schema, "t", "k") is None          # interrupted: unknown, never a false finding
    sc._probe_cache.clear()
    monkeypatch.setattr(sc, "UNIQUENESS_PROBE_SECONDS", 30)
    assert sc._is_unique(eng, schema, "t", "k") is False         # completes: duplicates exist
    db_connector.dispose_engine(eng)


def test_a_restricting_join_is_kept_when_a_scalar_fan_out_is_rewritten(billing):
    # RC-21: SUM over one table, restricted by a joined table without an aggregate -> semi-join on the key, not the overall total
    engine, schema = billing
    sql = "SELECT SUM(i.inv_amt) FROM inv i JOIN pmt p ON p.inv_id = i.inv_id WHERE p.pmt_amt > 0"
    fixed = chk.rewrite_scalar_fanout(sql, schema)
    assert " IN (" in fixed.upper() and "pmt_amt > 0" in fixed
    from core import query_executor
    a = list(query_executor.execute_query(engine, fixed, 10, 10)["rows"][0].values())[0]
    b = list(query_executor.execute_query(engine, "SELECT SUM(inv_amt) FROM inv WHERE inv_id IN (SELECT inv_id FROM pmt WHERE pmt_amt > 0)", 10, 10)["rows"][0].values())[0]
    assert a == b
