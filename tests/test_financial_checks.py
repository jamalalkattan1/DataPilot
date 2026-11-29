import pytest

from core import db_connector, financial_checks, text_to_sql
from evaluation.banking import gen_banking as g
from tests.conftest import FakeLLM, SessionStub, build_index


@pytest.fixture(scope="module")
def bank(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("fin") / "bank.db")
    n = g.build(path, "clean", 5, scale=0.3)
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return path, engine, db_connector.introspect_schema(engine)


def test_summing_amounts_across_currencies_is_rejected(bank):
    _p, engine, schema = bank
    r = financial_checks.check("SELECT SUM(outstanding_amount) FROM loan", schema, engine)
    assert r["errors"] and "currency_code" in r["errors"][0]


def test_grouping_or_filtering_by_currency_is_accepted(bank):
    _p, engine, schema = bank
    for sql in ("SELECT currency_code, SUM(outstanding_amount) FROM loan GROUP BY currency_code",
                "SELECT SUM(l.outstanding_amount) FROM loan l WHERE l.currency_code = 'USD'",
                "SELECT b.branch_name, l.currency_code, SUM(l.outstanding_amount) FROM loan l JOIN branch b ON b.branch_id = l.branch_id "
                "GROUP BY b.branch_name, l.currency_code"):
        assert not financial_checks.check(sql, schema, engine)["errors"], sql


def test_grouping_by_the_currency_master_joined_on_its_key_is_accepted(bank):
    _p, engine, schema = bank
    ok = ("SELECT b.branch_name, c.currency_name, SUM(l.outstanding_amount) FROM loan l JOIN branch b ON l.branch_id = b.branch_id "
          "JOIN currency c ON l.currency_code = c.currency_code GROUP BY b.branch_name, c.currency_name")
    assert not financial_checks.check(ok, schema, engine)["errors"]
    # grouping by a table that is NOT joined on the currency still mixes currencies
    bad = ("SELECT b.branch_name, SUM(l.outstanding_amount) FROM loan l JOIN branch b ON l.branch_id = b.branch_id "
           "JOIN currency c ON l.currency_code = c.currency_code GROUP BY b.branch_name")
    assert financial_checks.check(bad, schema, engine)["errors"]


def test_non_monetary_and_single_currency_columns_are_not_flagged(bank):
    _p, engine, schema = bank
    assert not financial_checks.check("SELECT AVG(interest_rate) FROM loan", schema, engine)["errors"]
    assert not financial_checks.check("SELECT COUNT(*) FROM loan", schema, engine)["errors"]


def test_missing_status_filter_is_warned_not_blocked(bank):
    _p, engine, schema = bank
    r = financial_checks.check("SELECT currency_code, SUM(amount) FROM bank_transaction GROUP BY currency_code", schema, engine)
    assert not r["errors"] and any("status" in w for w in r["warnings"])
    ok = financial_checks.check("SELECT currency_code, SUM(amount) FROM bank_transaction WHERE status = 'COMPLETED' GROUP BY currency_code", schema, engine)
    assert not ok["warnings"]


def test_pipeline_repairs_mixed_currency_sql(bank, manager):
    path, _e, _s = bank
    engine, schema = build_index(manager, path)
    bad = "SELECT SUM(outstanding_amount) AS total FROM loan"
    good = "SELECT currency_code, SUM(outstanding_amount) AS total FROM loan GROUP BY currency_code"
    seen = []

    def repair(question, context, failed, error):
        seen.append(error)
        return good

    llm = FakeLLM(lambda q, c: bad, repair_fn=repair)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="total outstanding loan amount", history=[],
                                   manager=manager, llm=llm)
    assert out.status == "ok" and out.attempts == 2 and "currency_code" in out.sql and "more than one currency" in seen[0]
    blocked = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question="total outstanding loan amount", history=[],
                                       manager=manager, llm=FakeLLM(lambda q, c: bad, repair_fn=lambda *a: bad))
    assert blocked.status == "blocked" and blocked.result is None and "currency" in blocked.error


def test_intermediate_aggregates_in_ctes_only_warn(bank):
    _p, engine, schema = bank
    sql = ("WITH per_loan AS (SELECT loan_id, SUM(outstanding_amount) AS s FROM loan GROUP BY loan_id) "
           "SELECT COUNT(*) FROM per_loan WHERE s > 0")
    r = financial_checks.check(sql, schema, engine)
    assert not r["errors"] and any("more than one currency" in w for w in r["warnings"])
    top = financial_checks.check("SELECT SUM(s) FROM (SELECT SUM(outstanding_amount) AS s FROM loan) t", schema, engine)
    assert not top["errors"]


def _balance_db(tmp_path, cols):
    import sqlite3
    import uuid
    path = str(tmp_path / f"bal_{uuid.uuid4().hex[:6]}.db")
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE acct (acct_id INTEGER PRIMARY KEY, {', '.join(c + ' REAL' for c in cols)})")
    con.execute("INSERT INTO acct VALUES (1, " + ", ".join("10.5" for _ in cols) + ")")
    con.commit(); con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return engine, db_connector.introspect_schema(engine)


def test_unqualified_balance_among_several_requires_clarification(tmp_path):
    engine, schema = _balance_db(tmp_path, ["bal_a", "bal_b"])
    r = financial_checks.check("SELECT SUM(bal_a) FROM acct", schema, engine)
    assert r["clarifications"] and "Which balance" in r["clarifications"][0]


def test_qualified_or_approved_or_single_balance_needs_no_clarification(tmp_path):
    engine, schema = _balance_db(tmp_path, ["ledger_balance", "available_balance"])
    assert not financial_checks.check("SELECT SUM(ledger_balance) FROM acct", schema, engine)["clarifications"]
    engine, schema = _balance_db(tmp_path, ["balance"])
    assert not financial_checks.check("SELECT SUM(balance) FROM acct", schema, engine)["clarifications"]
    engine, schema = _balance_db(tmp_path, ["bal_a", "bal_b"])
    assert not financial_checks.check("SELECT SUM(bal_a) FROM acct", schema, engine, approved={"acct.bal_a"})["clarifications"]


def test_pipeline_asks_instead_of_guessing_the_balance_type(tmp_path, manager):
    engine, schema = _balance_db(tmp_path, ["bal_a", "bal_b"])
    with pytest.raises(financial_checks.ClarificationNeeded):
        text_to_sql._prepare_and_execute(engine, schema, "SELECT SUM(bal_a) AS total FROM acct", [], [], {})


def test_weak_relationship_cannot_silently_feed_a_financial_aggregate(tmp_path):
    import sqlite3
    path = str(tmp_path / "two.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE party (party_id INTEGER PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE ledger (ledger_id INTEGER PRIMARY KEY, party_ref INTEGER, total_amount REAL)")
    con.execute("INSERT INTO party VALUES (1, 'a')")
    con.execute("INSERT INTO ledger VALUES (1, 1, 5.0)")
    con.commit(); con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    sql = "SELECT SUM(l.total_amount) FROM ledger l JOIN party p ON l.party_ref = p.party_id"
    weak = [{"child_table": "ledger", "child_column": "party_ref", "parent_table": "party", "parent_column": "party_id",
             "confidence": 0.55, "tier": "weak", "financial_use_allowed": False}]
    with pytest.raises(financial_checks.ClarificationNeeded):
        text_to_sql._prepare_and_execute(engine, schema, sql, weak, [], {})
    ok = [{**weak[0], "tier": "human_confirmed", "financial_use_allowed": True}]
    text_to_sql._prepare_and_execute(engine, schema, sql, ok, [], {})


def test_relationship_tiers():
    from core.rag.relationships import classify_relationship as c
    base = {"child_table": "a", "child_column": "x", "parent_table": "b", "parent_column": "y"}
    assert c({**base, "kind": "verified"})["tier"] == "declared"
    strong = c({**base, "kind": "inferred", "confidence": 0.85, "containment": 1.0, "ambiguous": False,
                "evidence": ["name evidence: same column name"], "provenance": {"mode": "named"}})
    assert strong["tier"] == "strong" and strong["financial_use_allowed"]
    weak = c({**base, "kind": "inferred", "confidence": 0.6, "containment": 0.99, "ambiguous": False,
              "evidence": ["no name similarity; relies on value evidence"], "provenance": {"mode": "evidence-only"}})
    assert weak["tier"] == "weak" and not weak["financial_use_allowed"] and weak["risks"]
    cand = c({**base, "kind": "inferred", "confidence": 0.4, "containment": 0.95, "ambiguous": True, "evidence": [], "provenance": {}})
    assert cand["tier"] == "candidate"
    assert c({**base, "kind": "inferred", "human_confirmed": True, "confidence": 0.99, "containment": 1})["tier"] == "human_confirmed"


def test_question_wording_resolves_an_abbreviated_balance_kind_only_when_it_fits():
    from core.financial_checks import _stated_balance_kind
    kinds = ["ledger_balance", "available_balance", "current_balance"]
    q = "What is the difference between ledger balance and available balance for each account?"
    assert _stated_balance_kind(q, "av_bl", kinds) == "available"
    assert _stated_balance_kind("What is the total balance per account?", "av_bl", kinds) is None
    assert _stated_balance_kind("Show the average balance", "av_bl", kinds) is None
    assert _stated_balance_kind(q, "bl_amt", kinds) is None
