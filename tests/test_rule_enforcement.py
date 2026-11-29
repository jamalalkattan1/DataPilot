"""Business-rule enforcement (core/rule_enforcement.py, BUSINESS_RULE_CHECKS; off by default).
Judge semantics on a small real SQLite database; store round trip of typed declarations; term binding; validation status.
Research and offline evaluation: internal research notes (not published)"""
import json
import sqlite3

import pytest

from core import business_rules, db_connector, rule_enforcement as R


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    p = tmp_path_factory.mktemp("re") / "r.db"
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE loan (loan_id INTEGER PRIMARY KEY, outstanding_amount REAL, principal REAL);
        CREATE TABLE installment (installment_id INTEGER PRIMARY KEY, loan_id INT, due_date TEXT, status TEXT);
        CREATE TABLE txn (txn_id INTEGER PRIMARY KEY, txn_date TEXT, value_date TEXT, status TEXT, amount REAL);
        INSERT INTO loan VALUES (1, 10, 20), (2, 5, 8);
        INSERT INTO installment VALUES (1, 1, '2025-01-01', 'PAID'), (2, 1, '2025-02-01', 'PENDING'),
                                       (3, 2, '2025-03-01', 'PENDING'), (4, 2, '2025-03-02', NULL);
        INSERT INTO txn VALUES (1, '2025-04-01', '2025-04-02', 'COMPLETED', 5), (2, '2025-04-03', '2025-04-03', 'PENDING', 7),
                               (3, '2025-04-05', '2025-04-06', 'REVERSED', 9);""")
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    return e, db_connector.introspect_schema(e)


OVERDUE = {"name": "overdue installment", "definition": "status is not PAID", "version": 1, "validation": "validated",
           "declaration": {"type": "status_scope", "table": "installment", "column": "status", "exclude": ["PAID"], "terms": ["overdue"]}}
SETTLED = {"name": "settled", "definition": "COMPLETED, dated by value_date", "version": 1, "validation": "validated",
           "declaration": {"type": "date_role", "table": "txn", "column": "value_date", "terms": ["settled"]}}
EXPOSURE = {"name": "loan exposure", "definition": "outstanding amount", "version": 1, "validation": "validated",
            "declaration": {"type": "measure", "table": "loan", "column": "outstanding_amount", "aggregate": "SUM", "terms": ["exposure"]}}


def oc(db, sql, rule):
    e, s = db
    return R.judge(sql, [rule], e, s)[0]["outcome"]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM installment WHERE status <> 'PAID'",
    "SELECT * FROM installment WHERE status != 'PAID'",
    "SELECT * FROM installment WHERE status NOT IN ('PAID')",
    "SELECT * FROM installment WHERE status = 'PENDING'",                 # equivalent over the real domain {PAID, PENDING}
    "SELECT * FROM installment WHERE NOT status = 'PAID'",
    "SELECT * FROM installment WHERE LOWER(status) = 'pending'",
    "SELECT * FROM installment i WHERE i.status <> 'PAID' AND i.due_date < '2025-06-30'",
    "WITH x AS (SELECT * FROM installment i WHERE i.status <> 'PAID') SELECT COUNT(*) FROM x",
    "SELECT DISTINCT l.loan_id FROM loan l JOIN installment i ON i.loan_id = l.loan_id WHERE i.status <> 'PAID'",
    "SELECT * FROM loan WHERE loan_id IN (SELECT loan_id FROM installment WHERE status <> 'PAID')",
    "SELECT l.loan_id FROM loan l JOIN installment i ON i.loan_id = l.loan_id AND i.status = 'PENDING'",
])
def test_equivalent_forms_satisfy_the_rule(db, sql):
    assert oc(db, sql, OVERDUE) == "satisfied"


@pytest.mark.parametrize("sql,expected", [
    ("SELECT * FROM installment", "missing"),
    ("SELECT DISTINCT l.loan_id FROM loan l JOIN installment i ON i.loan_id = l.loan_id WHERE i.due_date < '2025-06-30'", "missing"),
    ("SELECT * FROM installment WHERE status = 'PENDING' OR due_date > '2025'", "missing"),       # OR widens to everything
    ("SELECT * FROM installment WHERE status = 'PAID'", "mismatch"),
    ("SELECT * FROM installment WHERE status <> 'PAID' OR status IS NULL", "superset"),           # keeps NULL statuses
    ("SELECT * FROM installment WHERE status = 'pending'", "subset"),                           # case-sensitive: keeps nothing
    ("SELECT * FROM installment WHERE status = 'PENDING' AND status = 'PAID'", "subset"),       # contradiction keeps nothing
])
def test_violations(db, sql, expected):
    assert oc(db, sql, OVERDUE) == expected


@pytest.mark.parametrize("sql", ["SELECT * FROM installment WHERE status LIKE 'PEN%'",
                                 "SELECT * FROM installment WHERE status = (SELECT MAX(status) FROM installment)",
                                 "SELECT * FROM installment WHERE CASE WHEN status = 'PAID' THEN 0 ELSE 1 END = 1"])
def test_constructs_not_evaluated_give_no_verdict(db, sql):
    assert oc(db, sql, OVERDUE) == "undetermined"


def test_a_statement_that_does_not_read_the_table_is_not_judged(db):
    assert oc(db, "SELECT COUNT(*) FROM loan", OVERDUE) == "not_applicable"


def test_date_role(db):
    assert oc(db, "SELECT COUNT(*) FROM txn WHERE value_date >= '2025-04-01' AND value_date < '2025-05-01'", SETTLED) == "satisfied"
    assert oc(db, "SELECT COUNT(*) FROM txn WHERE txn_date BETWEEN '2025-04-01' AND '2025-04-30'", SETTLED) == "wrong_date_column"
    assert oc(db, "SELECT COUNT(*) FROM txn WHERE txn_date LIKE '2025-04-%'", SETTLED) == "wrong_date_column"
    assert oc(db, "SELECT COUNT(*) FROM txn WHERE status = 'COMPLETED'", SETTLED) == "not_applicable"


@pytest.mark.parametrize("sql,expected", [("SELECT SUM(outstanding_amount) FROM loan", "satisfied"),
                                          ("SELECT SUM(l.outstanding_amount) FROM loan l", "satisfied"),
                                          ("SELECT SUM(principal) FROM loan", "other_measure"),
                                          ("SELECT SUM(principal + outstanding_amount) FROM loan", "other_measure"),
                                          ("SELECT SUM(amount) FROM txn", "measure_not_used")])
def test_measure(db, sql, expected):
    assert oc(db, sql, EXPOSURE) == expected


def test_findings_carry_evidence_and_an_explanation(db):
    e, s = db
    v = R.judge("SELECT * FROM installment", [OVERDUE], e, s)[0]
    assert v["retained"] == ["PAID", "PENDING"] and v["required"] == ["PENDING"] and "overdue installment" in v["explanation"]
    # hints and user messages name only the values the rule declares, never values read from the data
    assert "'PAID'" in R.hint(v) and "PENDING" not in R.hint(v) and "PENDING" not in R.user_message(v)
    assert "overdue installment" in R.user_message(v) and "installment.status" in R.user_message(v)


def test_rules_apply_only_when_validated_and_their_term_is_asked():
    proposed = {**OVERDUE, "validation": "proposed"}
    no_decl = {k: v for k, v in OVERDUE.items() if k != "declaration"}
    assert R.applicable([OVERDUE], "Which loans have overdue installments?") == [OVERDUE]
    assert R.applicable([OVERDUE], "Which loans have installments?") == []
    assert R.applicable([proposed, no_decl], "Which loans have overdue installments?") == []
    assert R.applicable([OVERDUE], "Which loans are overdueX?") == []          # word boundary


def test_declarations_are_stored_versioned_and_tenant_scoped(tmp_path):
    st = business_rules.RuleStore(str(tmp_path / "rules.db"))
    decl = dict(OVERDUE["declaration"])
    st.upsert("t1", "k", "overdue installment", "status is not PAID", ["installment"], 1, source="data_owner", declaration=decl)
    st.upsert("t2", "k", "overdue installment", "something else", ["installment"], 2, source="data_owner")
    a = st.active("t1", "k")
    assert a[0]["declaration"] == decl and a[0]["version"] == 1
    assert st.active("t2", "k")[0]["declaration"] == {}                         # another tenant: its own rule, no declaration
    st.upsert("t1", "k", "overdue installment", "status is not PAID (v2)", ["installment"], 1, source="data_owner", declaration=decl)
    assert st.active("t1", "k")[0]["version"] == 2 and st.active("t1", "k")[0]["declaration"] == decl
    # a declaration change is a rule change: the version fingerprint used by the query cache changes
    v_before = st.version_of("t1", "k", ["installment"])
    st.upsert("t1", "k", "overdue installment", "status is not PAID (v2)", ["installment"], 1, source="data_owner",
              declaration={**decl, "exclude": ["PAID", "WAIVED"]})
    assert st.version_of("t1", "k", ["installment"]) != v_before


def test_an_engine_proposal_keeps_its_declaration_but_is_not_enforced(tmp_path):
    st = business_rules.RuleStore(str(tmp_path / "rules.db"))
    st.upsert("t1", "k", "overdue installment", "status is not PAID", ["installment"], None, source="engine",
              declaration=dict(OVERDUE["declaration"]))
    rules = st.active("t1", "k")
    assert rules[0]["validation"] == "proposed" and R.applicable(rules, "Which installments are overdue?") == []


# ------------------------------------------------------------------------------------------- pipeline (run_question)
from config import Config  # noqa: E402
from core import answer_evidence, text_to_sql  # noqa: E402
from tests.conftest import FakeLLM, SessionStub, build_index  # noqa: E402

FULFILLED = {"type": "status_scope", "table": "orders", "column": "status", "include": ["delivered", "shipped"], "terms": ["fulfilled"]}
QF = "How many fulfilled orders are there?"
FIXED = "SELECT COUNT(*) FROM orders WHERE status IN ('delivered', 'shipped')"


def _pipe(manager, shop_path, monkeypatch, flag, gen, rep, question=QF, user_id=1, tenant="user:1", source="data_owner"):
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    monkeypatch.setattr(Config, "BUSINESS_RULE_CHECKS", flag)
    engine, schema = build_index(manager, shop_path)
    st = business_rules.get_store()
    if not st.active(tenant, "k"):
        st.upsert(tenant, "k", "fulfilled order", "An order is fulfilled when it is delivered or shipped.", ["orders"],
                  1 if source != "engine" else None, source=source, declaration=FULFILLED)
    repairs = []

    def _rep(q, c, sql, err):
        repairs.append(err)
        return rep(q, c, sql, err)
    llm = FakeLLM(gen, _rep)
    out = text_to_sql.run_question(user_id=user_id, state=SessionStub(engine, schema), question=question, history=[],
                                   manager=manager, llm=llm, narrate=False)
    assert R.current() == []                                   # the binding never outlives the request
    return out, repairs, llm


def test_flag_off_leaves_the_pipeline_unchanged(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, False, lambda q, c: "SELECT COUNT(*) FROM orders", lambda *a: FIXED)
    assert out.status == "ok" and out.attempts == 1 and not repairs and out.sql.startswith("SELECT COUNT(*) FROM orders")
    assert not any("organisation rule" in w for w in out.warnings)


def test_a_violation_on_the_first_sql_becomes_a_repair_hint(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders", lambda *a: FIXED)
    assert out.status == "ok" and out.attempts == 2 and "status IN" in out.sql
    assert repairs and "fulfilled order" in repairs[0] and "orders.status IN ('delivered', 'shipped')" in repairs[0]
    r0 = out.result["rows"][0]
    assert (list(r0.values()) if isinstance(r0, dict) else list(r0))[0] == 215
    assert not any(w.startswith("Check this answer") for w in out.warnings)   # the rule grounds the status filter


def test_an_equivalent_form_is_accepted_without_a_repair(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True,
                            lambda q, c: "SELECT COUNT(*) FROM orders WHERE status NOT IN ('cancelled', 'pending')", lambda *a: FIXED)
    assert out.status == "ok" and out.attempts == 1 and not repairs, repairs


def test_with_the_flag_off_the_unasked_filter_finding_is_unchanged(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, False,
                            lambda q, c: "SELECT COUNT(*) FROM orders WHERE status NOT IN ('cancelled', 'pending')", lambda *a: FIXED)
    assert repairs and "not asked for in the question" in repairs[0]


def test_a_violation_that_remains_is_a_warning_never_a_block(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders",
                            lambda *a: "SELECT COUNT(*) FROM orders WHERE status = 'delivered'")
    assert out.status == "ok" and repairs
    w = [x for x in out.warnings if "organisation rule 'fulfilled order'" in x]
    assert w and w[0].startswith("Check this answer:") and "pending" not in w[0] and "cancelled" not in w[0]


def test_another_tenants_rule_is_not_applied(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders", lambda *a: FIXED,
                            tenant="user:2")
    assert out.status == "ok" and out.attempts == 1 and not repairs


def test_an_engine_proposal_is_not_enforced_in_the_pipeline(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders", lambda *a: FIXED,
                            source="engine")
    assert out.status == "ok" and out.attempts == 1 and not repairs


def test_a_question_without_the_term_is_not_checked(manager, shop_path, monkeypatch):
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders", lambda *a: FIXED,
                            question="How many orders are there?")
    assert out.status == "ok" and out.attempts == 1 and not repairs


def test_the_evidence_record_carries_rule_outcomes_only(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)
    out, _, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders", lambda *a: FIXED)
    a0, a1 = out.evidence["attempts"][0], out.evidence["attempts"][1]
    assert a0["rule_checks"] == [{"rule": "fulfilled order", "version": 1, "type": "status_scope", "outcome": "missing"}]
    assert a1["rule_checks"][0]["outcome"] == "satisfied" and "business_rules" in a0["stages"]
    assert "pending" not in json.dumps(out.evidence["attempts"])          # no values read from the data
    assert answer_evidence.current() is None


def test_a_broken_judge_never_fails_the_question(manager, shop_path, monkeypatch):
    monkeypatch.setattr(R, "judge", lambda *a, **k: 1 / 0)
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders", lambda *a: FIXED)
    assert out.status == "ok" and out.attempts == 1 and not repairs


def test_a_repair_that_answers_with_commentary_falls_back_to_the_first_sql_with_the_rule_warning(manager, shop_path, monkeypatch):
    """Seen live (qwen2.5-coder:7b, banking-abbrev/B10): after the rule hint, the repair replied with commentary about the SQL
    ("the provided SQL query does not include ...") through the clarification channel. It must not reach the user as a question."""
    out, repairs, _ = _pipe(manager, shop_path, monkeypatch, True, lambda q, c: "SELECT COUNT(*) FROM orders",
                            lambda *a: "CLARIFICATION: The provided SQL query does not filter the orders by the organisation rule.")
    assert repairs and out.status == "ok" and out.clarification in ("", None)
    assert any(w.startswith("Check this answer") for w in out.warnings)
