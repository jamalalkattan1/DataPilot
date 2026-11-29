"""I1 date scope and date-role checks (core/planning/date_scope.py; I1_SPEC.md rev. 3, section 5).

B03 / B11 use the benchmark's own banking generator (three naming styles) and the statements recorded in the 2026-11-11
qwen2.5-coder 3b / 7b runs; the remaining cases use small purpose-built SQLite databases. Profiles come from the real profiler.
"""
import json
import os
import sqlite3
from datetime import date

import pytest

from config import Config
from core import db_connector, financial_checks, text_to_sql
from core.planning import date_scope as ds
from core.rag import profiler
from core.sql_validator import FixableSQLError
from evaluation.banking import gen_banking as g

from tests.conftest import FakeLLM, SessionStub, build_index

# --------------------------------------------------------------------------------------------------- banking fixtures
COLS = {  # suite -> (table, transaction date, posting date, value date)
    "abbrev": ("txn_mst", "txn_dt", "post_dt", "val_dt"),
    "clean": ("bank_transaction", "txn_date", "posting_date", "value_date"),
    "legacy": ("tx_t", "txn_d", "pt_d", "vl_d"),
}
B03_Q = "What were the total completed transfers in March 2025 by currency?"
B11_Q = "How many international transfers were settled in April 2025?"
# Generated statements recorded in evaluation/live_llm/results/local_qwen2_5-coder_{3b,7b}_2026-11-11_phase5/cases.jsonl
B03_SQL = {
    ("3b", "abbrev"): "SELECT SUM(amt) AS total_completed_transfers, ccy_code\nFROM txn_mst\nWHERE txn_typ = 'TRANSFER' AND sts = 'COMPLETED' AND txn_dt BETWEEN '2025-03-01' AND '2025-03-31'\nGROUP BY ccy_code\nLIMIT 100000",
    ("3b", "clean"): "SELECT currency_code, SUM(amount) AS total_completed_transfers\nFROM bank_transaction\nWHERE txn_type = 'TRANSFER' AND status = 'COMPLETED' AND strftime('%Y-%m', txn_date) = '2025-03'\nGROUP BY currency_code\nLIMIT 100000",
    ("3b", "legacy"): "SELECT SUM(am) AS total_amount, cur_cd\nFROM tx_t\nWHERE txn_tp = 'TRANSFER' AND txn_d BETWEEN '2025-03-01' AND '2025-03-31' AND st = 'COMPLETED'\nGROUP BY cur_cd\nLIMIT 100000",
    ("7b", "abbrev"): "SELECT ccy_code, SUM(amt) AS total_completed_transfers\nFROM txn_mst\nWHERE txn_dt LIKE '2025-03-%' AND txn_typ = 'TRANSFER' AND sts = 'COMPLETED'\nGROUP BY ccy_code\nLIMIT 100000",
    ("7b", "clean"): "SELECT currency_code, SUM(amount) AS total_amount\nFROM bank_transaction\nWHERE txn_type = 'TRANSFER' AND status = 'COMPLETED' AND txn_date LIKE '2025-03-%'\nGROUP BY currency_code\nLIMIT 100000",
    ("7b", "legacy"): "SELECT cur_cd, SUM(am) AS total_amount\nFROM tx_t\nWHERE txn_tp = 'TRANSFER' AND st = 'COMPLETED' AND txn_d BETWEEN '2025-03-01' AND '2025-04-01'\nGROUP BY cur_cd\nLIMIT 100000",
}
B03_WINDOW = {   # (lower, upper, lower_inclusive, upper_inclusive) as read
    ("3b", "abbrev"): ("2025-03-01", "2025-03-31", True, True), ("3b", "clean"): ("2025-03-01", "2025-04-01", True, False),
    ("3b", "legacy"): ("2025-03-01", "2025-03-31", True, True), ("7b", "abbrev"): ("2025-03-01", "2025-04-01", True, False),
    ("7b", "clean"): ("2025-03-01", "2025-04-01", True, False), ("7b", "legacy"): ("2025-03-01", "2025-04-01", True, True),
}
B11_SQL = {
    ("3b", "abbrev"): "SELECT COUNT(txn_id) \nFROM txn_mst \nWHERE txn_typ = 'INTL_TRANSFER' AND txn_dt BETWEEN '2025-04-01' AND '2025-04-30'\nLIMIT 100000",
    ("3b", "clean"): "SELECT COUNT(txn_id) AS international_transfers\nFROM bank_transaction\nWHERE txn_type = 'INTL_TRANSFER' AND txn_date BETWEEN '2025-04-01' AND '2025-04-30'\nLIMIT 100000",
    ("3b", "legacy"): "SELECT COUNT(txn_k) AS international_transfers\nFROM tx_t\nWHERE txn_tp = 'INTL_TRANSFER' AND txn_d BETWEEN '2025-04-01' AND '2025-04-30'\nLIMIT 100000",
    ("7b", "abbrev"): "SELECT COUNT(*) \nFROM txn_mst \nWHERE txn_typ = 'INTL_TRANSFER' \n  AND txn_dt LIKE '2025-04-%'\nLIMIT 100000",
    ("7b", "clean"): "SELECT COUNT(*) \nFROM bank_transaction \nWHERE txn_type = 'INTL_TRANSFER' \n  AND txn_date BETWEEN '2025-04-01' AND '2025-04-30'\nLIMIT 100000",
    ("7b", "legacy"): "SELECT COUNT(*) \nFROM tx_t \nWHERE txn_tp = 'INTL_TRANSFER' \n  AND txn_d BETWEEN '2025-04-01' AND '2025-04-30'\nLIMIT 100000",
}


class Bank:
    def __init__(self, path, style):
        n = g.build(path, style, 11, 1.0)
        self.refs = {q["id"]: q["sql"] for q in g.questions(n)}
        self.engine = db_connector.connect("sqlite", sqlite_path=path)
        self.schema = db_connector.introspect_schema(self.engine)
        self.profiles = {t: profiler.profile_table(self.engine, t, i)["columns"] for t, i in self.schema.tables.items()}

    def evidence(self, question, terms=None, definitions=None):
        return ds.DateEvidence(question=question, profiles=self.profiles, terms=terms or [], definitions=definitions or {})


@pytest.fixture(scope="module")
def banks(tmp_path_factory):
    d = tmp_path_factory.mktemp("i1_banks")
    return {s: Bank(str(d / f"{s}.db"), s) for s in COLS}


def check(bank, sql, ev, first_attempt=True):
    """Runs the pipeline hook exactly as _prepare_and_execute does; returns the warnings it added."""
    token = ds.bind(ev)
    try:
        warnings = []
        text_to_sql._date_scope_check(bank.engine, bank.schema, sql, warnings, first_attempt)
        return warnings
    finally:
        ds.unbind(token)


# ------------------------------------------------------------------------------------------------------------- B03
@pytest.mark.parametrize("model,style", sorted(B03_SQL))
def test_b03_recorded_statements_windows_are_read_and_the_unresolved_role_is_asked(banks, model, style):
    bank = banks[style]
    table, txn, post, val = COLS[style]
    d = ds.analyze(B03_SQL[(model, style)], bank.schema, "sqlite", bank.evidence(B03_Q))
    assert d["period"]["start"] == "2025-03-01" and d["period"]["end_exclusive"] == "2025-04-01"
    (w,) = d["windows"]
    assert w["column"] == f"{table}.{txn}"
    assert (w["lower"], w["upper"], w["lower_inclusive"], w["upper_inclusive"]) == B03_WINDOW[(model, style)]
    assert d["tables"][table]["role"]["status"] == "unresolved"       # no evidence for transaction vs posting vs value date
    with pytest.raises(financial_checks.ClarificationNeeded) as exc:
        check(bank, B03_SQL[(model, style)], bank.evidence(B03_Q))
    msg = str(exc.value)
    assert "March 2025" in msg and table in msg and txn in msg and post in msg
    assert "different results" in msg


@pytest.mark.parametrize("style", sorted(COLS))
def test_b03_reference_sql_is_also_unresolved_and_its_readings_differ(banks, style):
    bank = banks[style]
    table, _txn, post, _val = COLS[style]
    d = ds.analyze(bank.refs["B03"], bank.schema, "sqlite", bank.evidence(B03_Q))
    (w,) = d["windows"]
    assert w["column"] == f"{table}.{post}" and (w["lower"], w["upper"]) == ("2025-03-01", "2025-04-01")
    assert not w["upper_inclusive"]
    with pytest.raises(financial_checks.ClarificationNeeded):
        check(bank, bank.refs["B03"], bank.evidence(B03_Q))


def test_b03_legacy_over_inclusion_is_reported_once_the_column_is_accepted(banks):
    bank = banks["legacy"]
    # validated term: the organisation defines "transfers" period questions by posting date -> column accepted
    term = {"name": "completed transfers", "dependencies": ["tx_t.txn_d"]}
    d = ds.analyze(B03_SQL[("7b", "legacy")], bank.schema, "sqlite", bank.evidence(B03_Q, terms=[term]))
    kinds = [a["kind"] for a in d["actions"]]
    assert kinds == ["statement", "boundary"]
    assert "includes 2025-04-01" in d["actions"][1]["text"]
    with pytest.raises(text_to_sql.SoftFinding):
        check(bank, B03_SQL[("7b", "legacy")], bank.evidence(B03_Q, terms=[term]))
    later = check(bank, B03_SQL[("7b", "legacy")], bank.evidence(B03_Q, terms=[term]), first_attempt=False)
    assert any(w.startswith("Check this answer (date):") and "2025-04-01" in w for w in later)


def test_b03_3b_inclusive_end_on_day_granular_text_is_not_a_boundary_error(banks):
    bank = banks["abbrev"]
    term = {"name": "completed transfers", "dependencies": ["txn_mst.txn_dt"]}
    d = ds.analyze(B03_SQL[("3b", "abbrev")], bank.schema, "sqlite", bank.evidence(B03_Q, terms=[term]))
    assert [a["kind"] for a in d["actions"]] == ["statement"]


# ------------------------------------------------------------------------------------------------------------- B11
SETTLED = {s: {"name": "settled", "kind": "term", "dependencies": [f"{t}.{v}"]} for s, (t, _x, _p, v) in COLS.items()}


@pytest.mark.parametrize("model,style", sorted(B11_SQL))
def test_b11_without_a_validated_term_the_role_is_unresolved_and_asked(banks, model, style):
    bank = banks[style]
    table, txn, _post, val = COLS[style]
    d = ds.analyze(B11_SQL[(model, style)], bank.schema, "sqlite", bank.evidence(B11_Q))
    (w,) = d["windows"]
    assert w["column"] == f"{table}.{txn}"
    assert d["tables"][table]["role"]["status"] == "unresolved"
    with pytest.raises(financial_checks.ClarificationNeeded) as exc:
        check(bank, B11_SQL[(model, style)], bank.evidence(B11_Q))
    assert val in str(exc.value) and "April 2025" in str(exc.value)


@pytest.mark.parametrize("model,style", sorted(B11_SQL))
def test_b11_with_the_validated_settled_term_the_transaction_date_is_a_wrong_column(banks, model, style):
    bank = banks[style]
    table, txn, _post, val = COLS[style]
    ev = bank.evidence(B11_Q, terms=[SETTLED[style]])
    d = ds.analyze(B11_SQL[(model, style)], bank.schema, "sqlite", ev)
    (a,) = d["actions"]
    assert a["kind"] == "wrong_column" and a["strength"] == "strong"
    assert (a["filtered"], a["intended"]) == (txn, val)
    with pytest.raises(FixableSQLError) as exc:
        check(bank, B11_SQL[(model, style)], ev)
    assert not isinstance(exc.value, text_to_sql.SoftFinding)
    assert f"{table}.{val}" in str(exc.value) and "validated business term" in str(exc.value)


@pytest.mark.parametrize("style", sorted(COLS))
def test_b11_reference_on_the_value_date_is_accepted_and_stated(banks, style):
    bank = banks[style]
    table, _txn, _post, val = COLS[style]
    warnings = check(bank, bank.refs["B11"], bank.evidence(B11_Q, terms=[SETTLED[style]]))
    assert len(warnings) == 1 and warnings[0].startswith("Date assumption:")
    assert f"{table}.{val}" in warnings[0] and "validated business term" in warnings[0]


# ------------------------------------------------------------------------------------------------- wrong date column
def test_accounts_opened_filtered_on_the_closing_date(tmp_path):
    for name, (opened, closed) in {"account": ("opened_date", "closed_date"), "acct_mst": ("opn_dt", "cls_dt")}.items():
        rows = [(i, f"2024-{(i % 12) + 1:02d}-05", f"2025-{(i % 12) + 1:02d}-07") for i in range(1, 80)]
        db = _small_db(str(tmp_path / f"{name}.db"), f"CREATE TABLE {name} (id INTEGER PRIMARY KEY, {opened} TEXT, {closed} TEXT);",
                       {name: rows})
        sql = f"SELECT COUNT(*) FROM {name} WHERE {closed} >= '2024-01-01' AND {closed} < '2025-01-01'"
        ev = db.evidence("How many accounts were opened in 2024?")
        (a,) = ds.analyze(sql, db.schema, "sqlite", ev)["actions"]
        assert (a["kind"], a["filtered"], a["intended"], a["strength"]) == ("wrong_column", closed, opened, "moderate")
        token = ds.bind(ev)
        try:
            with pytest.raises(text_to_sql.SoftFinding):
                text_to_sql._date_scope_check(db.engine, db.schema, sql, [], True)
        finally:
            ds.unbind(token)


def test_an_all_null_sampled_column_is_not_a_date_column(banks):
    bank = banks["clean"]                                     # account.closed_date is NULL in every sampled row
    assert ("account", "closed_date") not in ds.date_columns(bank.schema, bank.profiles)
    sql = "SELECT COUNT(*) FROM account WHERE closed_date >= '2024-01-01' AND closed_date < '2025-01-01'"
    (a,) = ds.analyze(sql, bank.schema, "sqlite", bank.evidence("How many accounts were opened in 2024?"))["actions"]
    assert a["kind"] == "no_date_filter" and "no filter on a recognised date column" in a["text"]


@pytest.mark.parametrize("style", sorted(COLS))
def test_transactions_posted_filtered_on_the_transaction_date(banks, style):
    bank = banks[style]
    table, txn, post, _val = COLS[style]
    sql = f"SELECT COUNT(*) FROM {table} WHERE {txn} >= '2025-03-01' AND {txn} < '2025-04-01'"
    d = ds.analyze(sql, bank.schema, "sqlite", bank.evidence("How many transactions were posted in March 2025?"))
    (a,) = d["actions"]
    assert (a["kind"], a["filtered"], a["intended"]) == ("wrong_column", txn, post)
    assert d["tables"][table]["role"]["evidence"] == "event word matches the column name"


def _small_db(path, ddl, rows):
    con = sqlite3.connect(path)
    con.executescript(ddl)
    for table, values in rows.items():
        for v in values:
            con.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(v))})", v)
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    profiles = {t: profiler.profile_table(engine, t, i)["columns"] for t, i in schema.tables.items()}
    return type("Small", (), {"engine": engine, "schema": schema, "profiles": profiles,
                              "evidence": lambda self, q, terms=None: ds.DateEvidence(question=q, profiles=profiles,
                                                                                      terms=terms or [])})()


@pytest.fixture()
def installments(tmp_path):
    rows = [(i, f"2025-{(i % 6) + 1:02d}-{(i % 27) + 1:02d}", f"2025-{(i % 6) + 2:02d}-{(i % 25) + 1:02d}", 100.0 + i)
            for i in range(1, 200)]
    return _small_db(str(tmp_path / "inst.db"),
                     "CREATE TABLE installment (id INTEGER PRIMARY KEY, due_date DATE, paid_date DATE, amount REAL);",
                     {"installment": rows})


def test_installments_due_filtered_on_the_paid_date(installments):
    sql = "SELECT COUNT(*) FROM installment WHERE paid_date >= '2025-05-01' AND paid_date < '2025-06-01'"
    d = ds.analyze(sql, installments.schema, "sqlite", installments.evidence("How many installments were due in May 2025?"))
    (a,) = d["actions"]
    assert (a["kind"], a["filtered"], a["intended"]) == ("wrong_column", "paid_date", "due_date")
    assert ds.date_columns(installments.schema, installments.profiles) == {("installment", "due_date"): "day",
                                                                         ("installment", "paid_date"): "day"}


def test_unvalidated_terms_and_definitions_without_the_event_do_not_select(banks):
    class Rules:   # the business-rules store contract: active(..., validation=) filters on validation
        def active(self, tenant, key, tables=None, validation=None):
            rows = [{"name": "settled", "kind": "term", "validation": "proposed", "dependencies": ["tx_t.vl_d"]}]
            return [r for r in rows if validation is None or r["validation"] == validation]

    ev = ds.load_evidence(B11_Q, store=None, user_id=1, index_id=None, connection_key="k", rules=Rules(), tenant="t")
    assert ev.terms == []
    bank = banks["legacy"]
    ev = bank.evidence(B11_Q, definitions={"column:tx_t.vl_d": "AI description: a date on the transaction"})
    assert ds.analyze(B11_SQL[("7b", "legacy")], bank.schema, "sqlite", ev)["actions"][0]["kind"] == "needs_invariance"


def test_a_user_confirmed_definition_selects(banks):
    bank = banks["legacy"]
    ev = bank.evidence(B11_Q, definitions={"column:tx_t.vl_d": "Date the transfer was settled with the counterparty"})
    (a,) = ds.analyze(B11_SQL[("7b", "legacy")], bank.schema, "sqlite", ev)["actions"]
    assert (a["kind"], a["intended"], a["strength"]) == ("wrong_column", "vl_d", "strong")


# ------------------------------------------------------------------------------------------ avoiding clarifications
def test_role_named_in_the_question_avoids_clarification(banks):
    bank = banks["clean"]
    sql = bank.refs["B03"]                                          # posting date, half-open
    warnings = check(bank, sql, bank.evidence("What were the total completed transfers posted in March 2025 by currency?"))
    assert len(warnings) == 1 and warnings[0].startswith("Date assumption:") and "posting_date" in warnings[0]


@pytest.fixture()
def twin_dates(tmp_path):
    rows = [(i, f"2025-03-{(i % 28) + 1:02d}", f"2025-03-{(i % 28) + 1:02d}", 10.0 * i) for i in range(1, 120)]
    rows += [(i, f"2025-04-{(i % 28) + 1:02d}", f"2025-04-{(i % 28) + 1:02d}", 10.0 * i) for i in range(120, 200)]
    return _small_db(str(tmp_path / "twin.db"),
                     "CREATE TABLE transfer (id INTEGER PRIMARY KEY, txn_date TEXT, booking_date TEXT, amount REAL);",
                     {"transfer": rows})


def test_invariant_readings_avoid_clarification_but_disclose_and_record_the_ambiguity(twin_dates, tmp_path, monkeypatch):
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setattr(Config, "DATE_SCOPE_TRACE_PATH", str(trace))
    sql = "SELECT SUM(amount) FROM transfer WHERE txn_date >= '2025-03-01' AND txn_date < '2025-04-01'"
    warnings = check(twin_dates, sql, twin_dates.evidence("What was the total of transfers in March 2025?"))
    (w,) = warnings
    assert "several date interpretations are possible" in w and "intended date was not determined" in w
    assert "booking_date" in w and "txn_date" in w
    assert not w.startswith("Date assumption")                      # never claimed as the intended date
    rec = json.loads(trace.read_text(encoding="utf-8").splitlines()[-1])
    (inv,) = [a for a in rec["actions"] if a["kind"] == "invariance"]
    assert inv["role"] == "unresolved" and inv["invariant"] is True and inv["identical"] == ["booking_date"]
    assert rec["result"] == "accepted"


# ----------------------------------------------------------------------------------------------- single date column
@pytest.fixture()
def single(tmp_path):
    days = [f"2025-{m:02d}-{d:02d}" for m in (2, 3, 4) for d in (1, 10, 20, 28)]
    return _small_db(str(tmp_path / "single.db"),
                     "CREATE TABLE ledger_txn (id INTEGER PRIMARY KEY, transaction_date TEXT, amount REAL);"
                     "CREATE TABLE shipment (id INTEGER PRIMARY KEY, dispatch_date TEXT, weight REAL);"
                     "CREATE TABLE account (id INTEGER PRIMARY KEY, opened_date TEXT, kind TEXT);",
                     {"ledger_txn": [(i, d, 5.0 * i) for i, d in enumerate(days, 1)],
                      "shipment": [(i, d, 1.5 * i) for i, d in enumerate(days, 1)],
                      "account": [(i, d.replace("2025", "2024"), "A") for i, d in enumerate(days, 1)]})


def test_single_date_column_does_not_establish_the_posting_event(single):
    sql = "SELECT COUNT(*) FROM ledger_txn WHERE transaction_date >= '2025-03-01' AND transaction_date < '2025-04-01'"
    (w,) = check(single, sql, single.evidence("How many transactions were posted in March 2025?"))
    assert w.startswith("Date limitation:") and "not established" in w and "transaction_date" in w and "post" in w
    assert "Date assumption" not in w


def test_single_date_column_without_an_event_is_used_with_meaning_not_verified(single):
    sql = "SELECT COUNT(*) FROM shipment WHERE dispatch_date LIKE '2025-03-%'"
    (w,) = check(single, sql, single.evidence("How many shipments were there in March 2025?"))
    assert w.startswith("Date note:") and "only date column" in w and "not verified" in w


def test_single_date_column_matching_the_event_word_is_resolved(single):
    sql = "SELECT COUNT(*) FROM account WHERE opened_date >= '2024-01-01' AND opened_date < '2025-01-01'"
    (w,) = check(single, sql, single.evidence("How many accounts were opened in 2024?"))
    assert w.startswith("Date assumption:") and "event word matches the column name" in w


def test_no_readable_window_although_a_period_is_mentioned_is_stated(single):
    sql = "SELECT COUNT(*) FROM shipment WHERE dispatch_date > date('2025-03-01', '-1 day')"
    (w,) = check(single, sql, single.evidence("How many shipments were there in March 2025?"))
    assert "no filter on a recognised date column" in w


def test_no_period_in_the_question_adds_nothing(single):
    assert check(single, "SELECT COUNT(*) FROM shipment", single.evidence("How many shipments are there?")) == []


# ------------------------------------------------------------------------------------------ granularity and boundaries
P_MAR = ds.Period("March 2025", date(2025, 3, 1), date(2025, 4, 1))


def W(lo, hi, li=True, ui=False):
    return {"lower": lo, "upper": hi, "lower_inclusive": li, "upper_inclusive": ui}


@pytest.mark.parametrize("window,gran,ok,fragment", [
    (W("2025-03-01", "2025-04-01"), "day", True, None),                       # half-open
    (W("2025-03-01", "2025-03-31", ui=True), "day", True, None),              # BETWEEN on a DATE column
    (W("2025-03-01", "2025-04-01", ui=True), "day", False, "includes 2025-04-01"),
    (W("2025-03-01", "2025-03-31", ui=False), "day", False, "excludes 2025-03-31"),
    (W("2025-03-01", "2025-03-31", ui=True), "time", False, "keeps only part of 2025-03-31"),
    (W("2025-03-01", "2025-04-01"), "time", True, None),
    (W("2025-03-01", "2025-03-31T23:59:59", ui=True), "time", True, None),     # timestamp literal keeps its time
    (W("2025-03-01", "2025-04-01", ui=True), "time", False, "includes 2025-04-01 00:00:00"),
    (W("2025-03-01", "2025-03-31T12:00:00", ui=True), "time", False, "keeps only part of 2025-03-31"),
    (W("2025-02-28", "2025-04-01", li=False), "day", True, None),             # > Feb 28 == >= Mar 1 on days
    (W("2025-02-28", "2025-04-01"), "day", False, "before 2025-03-01"),
    (W("2025-03-02", "2025-04-01"), "day", False, "misses days"),
    (W("2025-03-01", None), "day", False, "open-ended"),
])
def test_boundary_verdicts_by_granularity(window, gran, ok, fragment):
    v = ds.boundary_verdict(window, gran, P_MAR)
    assert v["ok"] is ok
    if fragment:
        assert any(fragment in i for i in v["issues"]), v["issues"]


@pytest.mark.parametrize("question,start,end", [
    ("in January 2025", "2025-01-01", "2025-02-01"),
    ("in February 2024", "2024-02-01", "2024-03-01"),            # leap year
    ("in February 2025", "2025-02-01", "2025-03-01"),
    ("in April 2025", "2025-04-01", "2025-05-01"),                # 30-day month
    ("in December 2025", "2025-12-01", "2026-01-01"),            # year transition
    ("in Sept. 2025", "2025-09-01", "2025-10-01"),
    ("for 2025-03", "2025-03-01", "2025-04-01"),
    ("in Q4 2025", "2025-10-01", "2026-01-01"),
    ("in 2025 Q1", "2025-01-01", "2025-04-01"),
    ("in 2024", "2024-01-01", "2025-01-01"),
    ("on 2025-03-31", "2025-03-31", "2025-04-01"),
    ("from 2025-03-01 to 2025-03-15", "2025-03-01", "2025-03-16"),
])
def test_periods(question, start, end):
    p = ds.parse_period(question)
    assert (p.start.isoformat(), p.end.isoformat()) == (start, end)


def test_relative_periods_with_and_without_as_of():
    p = ds.parse_period("last month", "2025-01-15")
    assert (p.start, p.end, p.anchor) == (date(2024, 12, 1), date(2025, 1, 1), "2025-01-15")
    p = ds.parse_period("this year", "2025-06-30")
    assert (p.start, p.end) == (date(2025, 1, 1), date(2026, 1, 1))
    p = ds.parse_period("previous month")
    assert p.anchor == date.today().isoformat()
    assert ds.parse_period("How many customers are there?") is None


def test_date_column_detection_from_types_and_profiles():
    schema = type("S", (), {"tables": {"t": {"columns": [
        {"name": "d", "type": "DATE"}, {"name": "ts", "type": "TIMESTAMP"}, {"name": "dt", "type": "DATETIME"},
        {"name": "iso", "type": "TEXT"}, {"name": "isot", "type": "TEXT"}, {"name": "dmy", "type": "TEXT"},
        {"name": "mixed", "type": "TEXT"}, {"name": "n", "type": "INTEGER"}]}}})()
    profiles = {"t": {"iso": {"value_kind": "date_text", "formats": ["iso"]},
                      "isot": {"value_kind": "datetime_text", "formats": ["iso", "iso_dt"]},
                      "dmy": {"value_kind": "date_text", "formats": ["dmy"]},
                      "mixed": {"value_kind": "mixed"}, "n": {"value_kind": "numeric"}}}
    assert ds.date_columns(schema, profiles) == {("t", "d"): "day", ("t", "ts"): "time", ("t", "dt"): "time",
                                                 ("t", "iso"): "day", ("t", "isot"): "time"}


def test_non_iso_text_dates_get_no_boundary_verdict(tmp_path):
    db = _small_db(str(tmp_path / "dmy.db"), "CREATE TABLE pay (id INTEGER PRIMARY KEY, paid_on TEXT, amount REAL);",
                   {"pay": [(i, f"{(i % 28) + 1:02d}/03/2025", 1.0) for i in range(1, 60)]})
    assert db.profiles["pay"]["paid_on"]["value_kind"] == "date_text"
    sql = "SELECT COUNT(*) FROM pay WHERE paid_on BETWEEN '2025-03-01' AND '2025-04-01'"
    d = ds.analyze(sql, db.schema, "sqlite", db.evidence("How many payments were paid in March 2025?"))
    assert d["windows"] == [] and d["actions"] == []        # not a date column for string comparison: nothing claimed


def test_pattern_under_or_is_not_read_as_a_window(single):
    sql = "SELECT COUNT(*) FROM shipment WHERE dispatch_date LIKE '2025-03-%' OR weight > 3"
    d = ds.analyze(sql, single.schema, "sqlite", single.evidence("How many shipments were there in March 2025?"))
    assert d["windows"] == []


@pytest.mark.parametrize("pattern,lo,hi", [
    ("dispatch_date LIKE '2025-03-%'", "2025-03-01", "2025-04-01"),
    ("dispatch_date LIKE '2025-%'", "2025-01-01", "2026-01-01"),
    ("strftime('%Y-%m', dispatch_date) = '2025-12'", "2025-12-01", "2026-01-01"),
    ("strftime('%Y', dispatch_date) = '2025'", "2025-01-01", "2026-01-01"),
    ("substr(dispatch_date, 1, 7) = '2025-02'", "2025-02-01", "2025-03-01"),
])
def test_datapilot_month_year_patterns(single, pattern, lo, hi):
    d = ds.analyze(f"SELECT COUNT(*) FROM shipment WHERE {pattern}", single.schema, "sqlite",
                   single.evidence("shipments in 2025"))
    (w,) = d["windows"]
    assert (w["lower"], w["upper"], w["upper_inclusive"], w["source"]) == (lo, hi, False, "datapilot_pattern")


# ------------------------------------------------------------------------------------------------------- pipeline
@pytest.fixture()
def bank_pipeline(tmp_path, manager):
    path = str(tmp_path / "pipe.db")
    rows = [(i, f"2025-03-{(i % 28) + 1:02d}", f"2025-{3 + (i % 7 == 0):02d}-{(i % 28) + 1:02d}", 10.0 * i, "TRANSFER")
            for i in range(1, 300)]
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE transfer (id INTEGER PRIMARY KEY, txn_date TEXT, posting_date TEXT, amount REAL, kind TEXT)")
    con.executemany("INSERT INTO transfer VALUES (?,?,?,?,?)", rows)
    con.commit()
    con.close()
    engine, schema = build_index(manager, path)
    return engine, schema


def _run(bank_pipeline, manager, question, sql):
    engine, schema = bank_pipeline
    llm = FakeLLM(lambda q, c: sql)
    return text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=question, history=[],
                                    manager=manager, llm=llm, narrate=False)


SQL_TXN = "SELECT SUM(amount) FROM transfer WHERE txn_date >= '2025-03-01' AND txn_date < '2025-04-01'"


def test_flag_is_off_by_default():
    """The default, independent of the environment the suite runs in: config.py read with the variables removed."""
    import importlib.util
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k not in ("DATE_SCOPE_CHECKS", "DATE_SCOPE_TRACE_PATH")}
    code = "from config import Config; print(Config.DATE_SCOPE_CHECKS, repr(Config.DATE_SCOPE_TRACE_PATH))"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.strip().splitlines()[-1] == "False ''", (out.stdout, out.stderr)
    assert importlib.util.find_spec("config") is not None


def test_flag_off_the_check_never_runs(bank_pipeline, manager, monkeypatch):
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", False)
    monkeypatch.setattr(ds, "analyze", lambda *a, **k: pytest.fail("date scope ran with the flag off"))
    out = _run(bank_pipeline, manager, "What was the total of transfers in March 2025?", SQL_TXN)
    assert out.status == "ok" and not any(w.startswith("Date") for w in out.warnings)
    assert ds.current() is None


def test_flag_on_pipeline_asks_when_the_readings_differ(bank_pipeline, manager, monkeypatch):
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", True)
    out = _run(bank_pipeline, manager, "What was the total of transfers in March 2025?", SQL_TXN)
    assert out.status == "clarification" and "posting_date" in out.clarification
    assert ds.current() is None                                    # context unbound after the question


def test_flag_on_pipeline_states_the_assumption_when_the_role_is_named(bank_pipeline, manager, monkeypatch):
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", True)
    sql = "SELECT SUM(amount) FROM transfer WHERE posting_date >= '2025-03-01' AND posting_date < '2025-04-01'"
    out = _run(bank_pipeline, manager, "What was the total of transfers posted in March 2025?", sql)
    assert out.status == "ok"
    assert any(w.startswith("Date assumption:") and "transfer.posting_date" in w for w in out.warnings)


def test_flag_on_pipeline_repairs_a_wrong_column_and_warns_if_not_repaired(bank_pipeline, manager, monkeypatch):
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", True)
    engine, schema = bank_pipeline
    llm = FakeLLM(lambda q, c: SQL_TXN, repair_fn=lambda q, c, failed, err: SQL_TXN)   # the repair keeps the wrong column
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema),
                                   question="What was the total of transfers posted in March 2025?", history=[],
                                   manager=manager, llm=llm, narrate=False)
    assert "repair" in llm.calls and "posting_date" in llm.last_error
    assert out.status == "ok"
    assert any(w.startswith("Check this answer") and "posting_date" in w and "txn_date" in w for w in out.warnings)


# ------------------------------------------------------------------------------------- boundary repair (shop database)
LAST_MONTH_Q = "How many orders were placed last month?"            # AS_OF 2025-12-15 -> [2025-11-01, 2025-12-01)
OVER = "SELECT COUNT(*) FROM orders WHERE order_date BETWEEN '2025-11-01' AND '2025-12-01'"   # keeps 2025-12-01 (DATE column)
HALF_OPEN = "SELECT COUNT(*) FROM orders WHERE order_date >= '2025-11-01' AND order_date < '2025-12-01'"


def _shop_run(manager, shop_path, monkeypatch, tmp_path, repair_fn):
    monkeypatch.setattr(Config, "DATE_SCOPE_CHECKS", True)
    monkeypatch.setattr(Config, "AS_OF_DATE", "2025-12-15")
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setattr(Config, "DATE_SCOPE_TRACE_PATH", str(trace))
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, c: OVER, repair_fn=repair_fn)
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=LAST_MONTH_Q, history=[],
                                   manager=manager, llm=llm, narrate=False)
    recs = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    return out, llm, recs


def test_boundary_repair_success_is_revalidated_and_accepted(manager, shop_path, monkeypatch, tmp_path):
    out, llm, recs = _shop_run(manager, shop_path, monkeypatch, tmp_path, lambda q, c, failed, err: HALF_OPEN)
    assert out.status == "ok" and out.attempts == 2 and out.sql.startswith(HALF_OPEN)
    assert "includes 2025-12-01" in llm.last_error                          # the repair was told the exact difference
    main = [r for r in recs if r["sql"].startswith(("SELECT COUNT(*) FROM orders WHERE order_date BETWEEN",
                                                    "SELECT COUNT(*) FROM orders WHERE order_date >="))]
    assert main[0]["first_attempt"] is True and main[0]["result"] == "soft_finding"
    # the repaired SQL went through the same date check again (not first attempt) and passed with no boundary finding
    again = [r for r in recs if r["sql"].startswith(HALF_OPEN) and r["first_attempt"] is False]
    assert again and again[0]["result"] == "accepted" and not any(a["kind"] == "boundary" for a in again[0]["actions"])
    assert not any(w.startswith("Check this answer") for w in out.warnings)
    assert any(w.startswith("Date note:") and "orders.order_date" in w for w in out.warnings)


def test_boundary_repair_that_keeps_the_wrong_range_is_never_silent(manager, shop_path, monkeypatch, tmp_path):
    out, llm, recs = _shop_run(manager, shop_path, monkeypatch, tmp_path, lambda q, c, failed, err: OVER)
    assert "repair" in llm.calls
    assert out.status == "ok" and out.sql.startswith(OVER)
    flagged = [w for w in out.warnings if w.startswith("Check this answer") and "includes 2025-12-01" in w]
    assert flagged, out.warnings                                            # wrong range returned only with an explicit warning
    later = [r for r in recs if r["first_attempt"] is False and r["sql"].startswith(OVER)]
    assert later and any(a["kind"] == "boundary" for a in later[0]["actions"])


def test_boundary_repair_that_fails_falls_back_with_an_explicit_warning(manager, shop_path, monkeypatch, tmp_path):
    out, llm, _recs = _shop_run(manager, shop_path, monkeypatch, tmp_path,
                                lambda q, c, failed, err: "SELECT COUNT(*) FROM orders WHERE no_such_column = 1")
    assert llm.calls.count("repair") == Config.SQL_MAX_REPAIR_ATTEMPTS
    # the invalid repairs are never used; the first (valid) SQL is returned only with the date finding stated
    assert out.status == "ok" and out.sql.startswith(OVER) and "no_such_column" not in out.sql
    assert any(w.startswith("Check this answer") and "2025-12-01" in w for w in out.warnings), out.warnings
