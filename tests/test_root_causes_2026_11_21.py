"""Root causes from the cross-database failure review (2026-11-21):
- an abbreviated table name is read from a word the same database writes out in full (bin_no next to bn_reg, a column called
  'depot' referencing dpt), not from a dictionary prior;
- an LLM table reading does not displace an evidence-based reading on its self-reported confidence alone;
- 'Which <entity> ...' is not declined as unrecorded while the database still has entity tables of unknown meaning;
- a fan-out finding names the same column on a table already in the query, so the join that repeats rows can be dropped."""
import sqlite3

import pytest

from core import answerability as A, db_connector, sql_semantics_check as chk
from core.rag import abbrev, semantics


@pytest.fixture()
def waste(tmp_path):
    p = tmp_path / "w.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE dpt (dpt_cd TEXT PRIMARY KEY, dpt_nm TEXT);
        CREATE TABLE rnd (rnd_cd TEXT PRIMARY KEY, depot TEXT REFERENCES dpt(dpt_cd), strm TEXT);
        CREATE TABLE bn_reg (bin_no TEXT PRIMARY KEY, rnd_cd TEXT REFERENCES rnd(rnd_cd), strm TEXT, cap_l INTEGER);
        CREATE TABLE k_trm (ac_id INTEGER, strm TEXT, rate_per_lift REAL);
        CREATE TABLE lft (bin_no TEXT REFERENCES bn_reg(bin_no), wt_kg REAL, ac_id INTEGER);
        INSERT INTO dpt VALUES ('D1', 'Hollins Lane depot'), ('D2', 'Marsh Road depot');
        INSERT INTO rnd VALUES ('R1', 'D1', 'GENERAL'), ('R2', 'D2', 'GLASS');
        INSERT INTO bn_reg VALUES ('B1', 'R1', 'GENERAL', 240), ('B2', 'R2', 'GLASS', 140);
        INSERT INTO k_trm VALUES (1, 'GENERAL', 9.2), (1, 'GLASS', 4.1);
        INSERT INTO lft VALUES ('B1', 7.5, 1), ('B2', 3.1, 1), ('B1', 6.0, 1);
    """)
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    yield engine, db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)


def _resolver(schema):
    rels = [("rnd", "depot", "dpt", "dpt_cd"), ("bn_reg", "rnd_cd", "rnd", "rnd_cd"), ("lft", "bin_no", "bn_reg", "bin_no")]
    profiles = {"dpt": {"columns": {"dpt_nm": {"top_values": [["Hollins Lane depot", 1], ["Marsh Road depot", 1]]}}}}
    return abbrev.Resolver(schema, rels, profiles)


def test_abbreviation_read_from_a_word_the_database_spells_out(waste):
    _engine, schema = waste
    r = _resolver(schema)
    assert r.resolve("bn", "bn_reg").word == "bin"          # bin_no is the table's own column
    assert r.resolve("dpt", "dpt").word == "depot"           # rnd.depot references dpt; its names end in 'depot'
    assert r.resolve("lft", "lft").word == "lift"            # rate_per_lift elsewhere in the database


def test_spelled_evidence_needs_the_abbreviation_letters(waste):
    _engine, schema = waste
    r = _resolver(schema)
    assert r.spelled_evidence("depot", "bn_reg", "bn")[0] == 0.0   # 'bn' is not an abbreviation of 'depot'
    assert r.spelled_evidence("bin", "bn_reg", "bn")[0] > 0


def _sem(meaning, conf, uncertain):
    return {"table": {"meaning": meaning, "confidence": conf, "uncertain": uncertain, "source": "heuristic", "evidence": [],
                      "description": ""}, "columns": {}}


def test_confident_evidence_reading_is_not_displaced_by_a_confident_llm():
    merged = semantics.merge_semantics(_sem("depot", 0.7, False), _sem("department", 0.9, False))
    assert merged["table"]["meaning"] == "depot"


def test_uncertain_reading_still_takes_the_llm_reading():
    merged = semantics.merge_semantics(_sem("unclear (ambiguous)", 0.25, True), _sem("collection round", 0.8, False))
    assert "collection round" in merged["table"]["meaning"]


@pytest.mark.parametrize("question,subject", [
    ("Which customers have more than 3 premises? Give their names.", True),
    ("Which 5 customers had the heaviest total lifted weight?", True),
    ("What hourly wage does each crew member earn?", False),
    ("What is the email address of each customer?", False),
    ("Which doctor has the best patient reviews?", False),
])
def test_subject_target(question, subject):
    assert A.subject_target(question) is subject


def test_subject_entity_attempted_while_entity_tables_are_unexplained():
    q = "Which customers have more than 3 premises?"
    assert A.assess(q, {}) is not None                       # nothing names 'customers' and every table is understood: declined
    assert A.assess(q, {}, unexplained_entities=["ac_hdr"]) is None
    # an attribute the database does not record is still declined, opaque tables or not
    assert A.assess("What is the email address of each customer?", {}, unexplained_entities=["ac_hdr"]) is not None


def test_fanout_finding_names_the_column_on_a_joined_table(waste):
    engine, schema = waste
    sql = ("SELECT k_trm.strm, SUM(lft.wt_kg) FROM lft JOIN bn_reg ON lft.bin_no = bn_reg.bin_no "
           "JOIN k_trm ON lft.ac_id = k_trm.ac_id GROUP BY k_trm.strm")
    f = chk.fanout_findings(sql, schema, engine, "sqlite")
    assert f and "use bn_reg.strm and drop the join to k_trm" in f[0]


@pytest.mark.parametrize("sql,question,flagged", [
    ("SELECT COUNT(*) FROM inv WHERE st = 'PAID' AND due_dt < date('now')", "How many paid invoices were paid only after their due date?", True),
    ("SELECT COUNT(*) FROM loan WHERE end_dt < CURRENT_DATE", "How many loans ended before their scheduled date?", True),
    # the question refers to the present: comparing with today is what it asks
    ("SELECT COUNT(*) FROM inv WHERE due_dt < date('now') AND st = 'OPEN'", "How many invoices are overdue?", False),
    ("SELECT COUNT(*) FROM emp WHERE hire_dt > date('now', '-90 days')", "How many people were hired in the last 90 days?", False),
    ("SELECT COUNT(*) FROM inv WHERE due_dt < pd_dt", "How many invoices were paid after their due date?", False),
])
def test_current_date_used_for_a_question_about_recorded_dates(sql, question, flagged):
    assert bool(chk.current_date_findings(sql, question)) is flagged


@pytest.mark.parametrize("sql,question,flagged", [
    ("SELECT SUM(cap_l * 0.45) FROM bin", "What is the total capacity in litres of the bins?", True),
    ("SELECT SUM(wt_kg) / 1000.0 FROM lift", "Total weight lifted in kg?", True),
    ("SELECT SUM(wt_kg / 1000.0) FROM lift", "Total weight lifted in tonnes?", False),   # a real conversion kg -> tonnes
    ("SELECT SUM(cap_l) FROM bin", "What is the total capacity in litres of the bins?", False),
    ("SELECT 100.0 * SUM(hrs) / COUNT(*) FROM shift", "What share of hours were overtime?", False),
])
def test_unit_named_by_the_column_is_not_converted(sql, question, flagged):
    assert bool(chk.unit_scaling_findings(sql, question, "sqlite")) is flagged


def test_nested_aggregate_error_gets_a_subquery_hint(waste):
    _engine, schema = waste
    hint = chk.repair_hints("misuse of aggregate function SUM()", "SELECT SUM(a - SUM(b)) FROM t", schema)
    assert "subquery" in hint


@pytest.fixture()
def staff(tmp_path):
    p = tmp_path / "s.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE crw (emp_id INTEGER PRIMARY KEY, nm TEXT, role TEXT, lead_emp INTEGER);"
                      "INSERT INTO crw VALUES (1,'A','SUPERVISOR',NULL),(2,'B','DRIVER',1),(3,'C','DRIVER',1);")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    yield engine, db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)


def test_reporting_question_without_the_self_join_is_flagged(staff):
    _engine, schema = staff
    rels = [{"child_table": "crw", "child_column": "lead_emp", "parent_table": "crw", "parent_column": "emp_id"}]
    q = "Which supervisors have more than 6 crew members reporting to them? Give their names."
    wrong = "SELECT nm FROM crw WHERE role = 'SUPERVISOR' GROUP BY nm HAVING COUNT(emp_id) > 6"
    right = ("SELECT b.nm FROM crw b JOIN crw m ON m.lead_emp = b.emp_id GROUP BY b.emp_id, b.nm HAVING COUNT(*) > 6")
    f = chk.hierarchy_findings(wrong, q, schema, rels, "sqlite")
    assert f and "member.lead_emp = boss.emp_id" in f[0]
    assert chk.hierarchy_findings(right, q, schema, rels, "sqlite") == []
    assert chk.hierarchy_findings(wrong, "How many supervisors are there?", schema, rels, "sqlite") == []


def test_current_date_written_as_a_literal_and_linked_date_columns(tmp_path):
    import datetime
    p = tmp_path / "f.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE fin_b (inv_id INTEGER PRIMARY KEY, due_dt TEXT, st TEXT);"
                      "CREATE TABLE cash_x (rx_id INTEGER PRIMARY KEY, inv_id INTEGER, rx_dt TEXT);")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    schema = db_connector.introspect_schema(engine)
    rels = [{"child_table": "cash_x", "child_column": "inv_id", "parent_table": "fin_b", "parent_column": "inv_id"}]
    sql = f"SELECT COUNT(*) FROM fin_b WHERE st = 'PAID' AND due_dt < '{datetime.date.today().isoformat()}'"
    f = chk.current_date_findings(sql, "How many paid invoices were fully paid only after their due date?", schema, rels, "sqlite")
    assert f and "cash_x.rx_dt" in f[0] and "fin_b.due_dt" in f[0]
    db_connector.dispose_engine(engine)


def test_hierarchy_check_reads_relationship_keys(staff):
    _engine, schema = staff
    keys = [["crw", "lead_emp", "crw", "emp_id", "inferred"]]   # the form retrieval hands to the checks
    wrong = "SELECT nm FROM crw WHERE role = 'SUPERVISOR' GROUP BY nm HAVING COUNT(emp_id) > 6"
    assert chk.hierarchy_findings(wrong, "Which supervisors have more than 6 people reporting to them?", schema, keys, "sqlite")


@pytest.mark.parametrize("sql,flagged", [
    ("SELECT COUNT(DISTINCT mbr_k) FROM pay_run WHERE pd_on IS NULL", True),
    ("SELECT COUNT(*) FROM mbr m WHERE NOT EXISTS (SELECT 1 FROM pay_run p WHERE p.mbr_k = m.mbr_k)", False),
    ("SELECT COUNT(*) FROM mbr WHERE mbr_k NOT IN (SELECT mbr_k FROM pay_run)", False),
    ("SELECT COUNT(*) FROM mbr m LEFT JOIN pay_run p ON p.mbr_k = m.mbr_k WHERE p.mbr_k IS NULL", False),
])
def test_never_question_needs_an_anti_join(sql, flagged):
    assert bool(chk.never_findings(sql, "How many members have never received a settlement payment?", "sqlite")) is flagged
    assert chk.never_findings(sql, "How many members received a settlement payment?", "sqlite") == []


def test_a_repair_that_keeps_the_problem_gets_one_targeted_repair(manager, shop_path, monkeypatch):
    """The first SQL compares with today's date; the repair writes today's date out (same problem); the targeted re-check asks
    once more and the second repair is used. The last attempt is not re-checked, so the loop is bounded."""
    import datetime
    from config import Config
    from core import text_to_sql
    from tests.conftest import FakeLLM, SessionStub, build_index
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    monkeypatch.setattr(Config, "SQL_MAX_REPAIR_ATTEMPTS", 2)
    engine, schema = build_index(manager, shop_path)
    today = datetime.date.today().isoformat()
    repairs = iter([f"SELECT COUNT(*) AS n FROM orders WHERE order_date < '{today}'",
                    "SELECT COUNT(*) AS n FROM orders WHERE order_date < '2025-06-01'"])
    errors = []

    def repair(question, context, failed, error):
        errors.append(error)
        return next(repairs)
    llm = FakeLLM(lambda q, c: "SELECT COUNT(*) AS n FROM orders WHERE order_date < date('now')", repair_fn=repair)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="How many orders were placed before June 2025?",
                                   history=[], manager=manager, llm=llm)
    assert out.status == "ok" and llm.calls.count("repair") == 2 and "2025-06-01" in out.sql
    assert "did not resolve" in errors[1]
