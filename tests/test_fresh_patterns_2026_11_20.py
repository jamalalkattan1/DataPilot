"""General patterns from the fresh-database failure analysis (2026-11-20): a lifecycle state written with a different word in the
question and in the stored code, and a join on a column its table lacks where only one chain of lookups connects the two tables."""
import sqlite3

import pytest

from core import db_connector, sql_repairs, sql_semantics_check as chk


@pytest.mark.parametrize("sql,question,flagged", [
    ("SELECT SUM(kw) FROM job WHERE status = 'DONE'", "Total capacity of completed jobs per region?", False),
    ("SELECT COUNT(*) FROM ord WHERE st = 'VOID'", "How many orders were cancelled?", False),
    ("SELECT COUNT(*) FROM app WHERE res = 'REJECTED'", "How many applications were declined?", False),
    ("SELECT COUNT(*) FROM inv WHERE st = 'OPEN'", "How many invoices are still unpaid?", False),
    # a state the question does not mention is still flagged
    ("SELECT SUM(kw) FROM job WHERE status = 'DONE'", "Total capacity per region?", True),
    ("SELECT SUM(kw) FROM job WHERE status = 'LOST'", "Total capacity of completed jobs per region?", True),
])
def test_lifecycle_state_words_ground_stored_codes(sql, question, flagged):
    assert bool(chk.ungrounded_findings(sql, question)) is flagged


@pytest.fixture()
def jobs(tmp_path):
    """job -> site -> client is the lookup chain; inv links job and client too, but repeats each job once per invoice."""
    p = tmp_path / "jobs.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE client (client_id INTEGER PRIMARY KEY, segment TEXT);
        CREATE TABLE site (site_id INTEGER PRIMARY KEY, client_id INTEGER REFERENCES client(client_id));
        CREATE TABLE job (job_id INTEGER PRIMARY KEY, site_id INTEGER REFERENCES site(site_id), status TEXT);
        CREATE TABLE inv (inv_id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES job(job_id),
                          client_id INTEGER REFERENCES client(client_id), amt REAL);
    """)
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    yield engine, db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)


BAD = "SELECT client.segment, COUNT(job.job_id) FROM job JOIN client ON job.client_id = client.client_id GROUP BY client.segment"


def test_repair_hint_names_the_single_lookup_chain(jobs):
    _engine, schema = jobs
    hint = chk.repair_hints("Query references an unknown or ambiguous column: Unknown column: client_id", BAD, schema, [], "sqlite")
    assert "has no column client_id" in hint and "through site" in hint
    assert "job.site_id = site.site_id" in hint and "site.client_id = client.client_id" in hint
    assert "inv" not in hint.split("through", 1)[1]


def test_lookup_path_is_none_when_two_lookup_chains_exist(jobs):
    _engine, schema = jobs
    assert [t for t, _c in chk.lookup_path(schema, [], "job", "client")] == ["site", "client"]
    assert chk.lookup_path(schema, [], "client", "job") is None          # parent to child is not a lookup


def test_rebuilt_join_follows_the_lookup_chain_not_the_fan_out_route(jobs):
    _engine, schema = jobs
    fixed = sql_repairs.rebuild_join_path(BAD, schema, [], "sqlite").lower()
    assert "join site" in fixed and "join inv" not in fixed
    assert "job.site_id = site.site_id" in fixed and "site.client_id = client.client_id" in fixed


def test_column_only_in_an_unrelated_table_lists_the_nearby_columns(tmp_path):
    p = tmp_path / "g.db"
    con = sqlite3.connect(p)
    con.executescript("""
        CREATE TABLE prog (prog_id INTEGER PRIMARY KEY, title TEXT);
        CREATE TABLE award (job_id INTEGER, prog_id INTEGER REFERENCES prog(prog_id), approved_on TEXT, paid_on TEXT);
        CREATE TABLE claim (claim_id INTEGER PRIMARY KEY, decision TEXT);
    """)
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    try:
        schema = db_connector.introspect_schema(engine)
        hint = chk.repair_hints("Column 'decision' could not be resolved",
                                "SELECT COUNT(*) FROM prog WHERE decision = 'APPROVED'", schema, [], "sqlite")
    finally:
        db_connector.dispose_engine(engine)
    assert "exists only in table claim, which is not joined to prog" in hint
    assert "award.paid_on" in hint and "claim.decision" not in hint


@pytest.mark.parametrize("sql,question,flagged", [
    ("SELECT COUNT(*) FROM r WHERE rd > '2026-11-03'", "How many readings were taken after the 3rd day of the month?", True),
    ("SELECT COUNT(*) FROM r WHERE CAST(strftime('%d', rd) AS INTEGER) > 3",
     "How many readings were taken after the 3rd day of the month?", False),
    # an explicit period makes the date literal legitimate
    ("SELECT COUNT(*) FROM r WHERE rd > '2025-03-03'", "How many readings after the 3rd day of the month in March 2025?", False),
    ("SELECT COUNT(*) FROM r WHERE rd > '2025-03-03'", "How many readings were taken after 3 March 2025?", False),
])
def test_a_calendar_part_is_not_a_calendar_date(sql, question, flagged):
    assert any("day of the month" in f for f in chk.ungrounded_findings(sql, question)) is flagged


def test_a_date_named_after_its_event_keeps_that_meaning():
    from core.rag import financial_columns as F
    assert F.infer("ord_dt", {"value_kind": "date_text"}) is None          # "order date": not replaced by banking date kinds
    assert F.infer("start_dt", {"value_kind": "date_text"}) is None
    assert F.infer("txn_dt", {"value_kind": "date_text"})["fin_type"] == "transaction_date"
    assert F.infer("rec_dt", {"value_kind": "date_text"})["fin_type"] == "date (kind unresolved)"   # nothing says the event
    assert F.infer("cmp_dt", {"value_kind": "date_text"})["fin_type"] == "date (kind unresolved)"   # cmp is ambiguous
