"""Temporal-intent warnings (core/planning/temporal_checks.py, TEMPORAL_INTENT_CHECKS; warnings only, off by default).
Unit tests on a small real SQLite database; pipeline tests prove: flag off -> nothing changes; flag on -> a warning only (same
SQL, same result, no repair, no extra model call). Research: internal research notes (not published)"""
import datetime as dt
import random
import sqlite3

import pytest

from config import Config
from core import db_connector, text_to_sql
from core.planning import temporal_checks as tc
from core.rag import profiler
from tests.conftest import FakeLLM, SessionStub, build_index


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    p = tmp_path_factory.mktemp("tc") / "t.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE ticket (ticket_id INTEGER PRIMARY KEY, opened_at DATETIME, closed_date DATE, channel TEXT, "
              "effortMinutes REAL)")
    c.execute("CREATE TABLE subscription (subscription_id INTEGER PRIMARY KEY, billing_cycle TEXT, fee REAL, started DATE)")
    c.execute("CREATE TABLE agent (agent_id INTEGER PRIMARY KEY, team TEXT, dailyRate REAL)")
    rnd = random.Random(3)
    t0 = dt.datetime(2024, 1, 1)
    rows = []
    for i in range(1, 400):
        o = t0 + dt.timedelta(hours=rnd.randint(0, 24 * 700))
        rows.append((i, o.strftime("%Y-%m-%d %H:%M:%S"), (o + dt.timedelta(days=3)).strftime("%Y-%m-%d"),
                     rnd.choice(["EMAIL", "CHAT"]), rnd.uniform(5, 90)))
    c.executemany("INSERT INTO ticket VALUES (?, ?, ?, ?, ?)", rows)
    c.executemany("INSERT INTO subscription VALUES (?, ?, ?, ?)",
                  [(i, rnd.choice(["MONTHLY", "ANNUAL", "WEEKLY"]), 9.0, "2025-01-0" + str(1 + i % 9)) for i in range(1, 60)])
    c.executemany("INSERT INTO agent VALUES (?, ?, ?)", [(i, rnd.choice(["L1", "L2"]), 200.0) for i in range(1, 20)])
    c.commit()
    c.close()
    e = db_connector.connect("sqlite", sqlite_path=str(p))
    s = db_connector.introspect_schema(e)
    prof = {t: profiler.profile_table(e, t, s.tables[t])["columns"] for t in s.tables}
    return s, prof


def kinds(db, q, sql):
    s, prof = db
    return [f["kind"] for f in tc.check(q, sql, s, prof)]


@pytest.mark.parametrize("sql", [
    "SELECT strftime('%Y-%m', opened_at) AS m, COUNT(*) FROM ticket GROUP BY m",
    "SELECT substr(opened_at, 1, 7), COUNT(*) FROM ticket GROUP BY 1",
    "SELECT strftime('%Y', opened_at) AS y, strftime('%m', opened_at) AS mo, COUNT(*) FROM ticket GROUP BY y, mo",
    "WITH x AS (SELECT strftime('%Y-%m', opened_at) AS p FROM ticket) SELECT p, COUNT(*) FROM x GROUP BY p",
    "SELECT p, COUNT(*) FROM (SELECT substr(opened_at, 1, 7) AS p FROM ticket) t GROUP BY p",
])
def test_valid_monthly_formulations_are_not_flagged(db, sql):
    assert kinds(db, "How many tickets were opened per month?", sql) == []


@pytest.mark.parametrize("sql,kind", [
    ("SELECT COUNT(*) FROM ticket", "grain_missing"),
    ("SELECT strftime('%Y', opened_at), COUNT(*) FROM ticket GROUP BY 1", "grain_mismatch"),
    ("SELECT date(opened_at), COUNT(*) FROM ticket GROUP BY 1", "grain_mismatch"),
    ("SELECT strftime('%m', opened_at), COUNT(*) FROM ticket GROUP BY 1", "grain_mismatch"),     # month of year: years merge
])
def test_missing_or_wrong_monthly_grain_is_flagged(db, sql, kind):
    assert kinds(db, "What is the monthly number of tickets opened?", sql) == [kind]


@pytest.mark.parametrize("q,good,bad", [
    ("How many tickets were opened each day?", "SELECT date(opened_at), COUNT(*) FROM ticket GROUP BY 1",
     "SELECT opened_at, COUNT(*) FROM ticket GROUP BY opened_at"),                                   # raw timestamp
    ("What is the weekly number of tickets opened?", "SELECT strftime('%Y-%W', opened_at), COUNT(*) FROM ticket GROUP BY 1",
     "SELECT strftime('%W', opened_at), COUNT(*) FROM ticket GROUP BY 1"),                         # week of year
    ("How many tickets were opened per quarter?",
     "SELECT strftime('%Y', opened_at) || '-Q' || ((CAST(strftime('%m', opened_at) AS INTEGER) + 2) / 3), COUNT(*) FROM ticket GROUP BY 1",
     "SELECT strftime('%Y-%m', opened_at), COUNT(*) FROM ticket GROUP BY 1"),
    ("How many tickets were opened per year?", "SELECT substr(opened_at, 1, 4), COUNT(*) FROM ticket GROUP BY 1",
     "SELECT COUNT(*) FROM ticket"),
])
def test_other_grains(db, q, good, bad):
    assert kinds(db, q, good) == [] and kinds(db, q, bad) != []


def test_a_single_period_needs_no_grouping(db):
    q = "What was the monthly ticket count in March 2025?"
    assert kinds(db, q, "SELECT COUNT(*) FROM ticket WHERE opened_at >= '2025-03-01' AND opened_at < '2025-04-01'") == []


@pytest.mark.parametrize("sql,expected", [
    ("SELECT COUNT(*) FROM ticket WHERE opened_at >= '2025-03-01' AND opened_at < '2025-04-01'", []),
    ("SELECT COUNT(*) FROM ticket WHERE opened_at LIKE '2025-03%'", []),
    ("SELECT COUNT(*) FROM ticket WHERE strftime('%Y-%m', opened_at) = '2025-03'", []),
    ("SELECT COUNT(*) FROM ticket", ["missing_period"]),
    ("SELECT COUNT(*) FROM ticket WHERE opened_at >= '2025-03-01' AND opened_at <= '2025-04-01'", ["period_range"]),
    ("SELECT COUNT(*) FROM ticket WHERE opened_at BETWEEN '2025-03-01' AND '2025-03-31'", ["period_range"]),   # timestamp
    ("SELECT COUNT(*) FROM ticket WHERE opened_at >= '2024-03-01' AND opened_at < '2024-04-01'", ["period_range"]),
])
def test_requested_period(db, sql, expected):
    assert kinds(db, "How many tickets were opened in March 2025?", sql) == expected


def test_inclusive_last_day_is_fine_on_a_date_only_column(db):
    q = "How many tickets were closed in March 2025?"
    assert kinds(db, q, "SELECT COUNT(*) FROM ticket WHERE closed_date BETWEEN '2025-03-01' AND '2025-03-31'") == []


def test_month_string_ranges_are_read(db):
    q = "How many tickets were opened in Q1 2025?"
    assert kinds(db, q, "SELECT COUNT(*) FROM ticket WHERE strftime('%Y-%m', opened_at) BETWEEN '2025-01' AND '2025-03'") == []
    assert kinds(db, q, "SELECT COUNT(*) FROM ticket WHERE strftime('%Y-%m', opened_at) BETWEEN '2025-01' AND '2025-04'") == ["period_range"]


def test_partial_periods_the_production_parser_does_not_read_make_the_period_checks_abstain(db):
    for q in ("How many tickets were opened in the first quarter of 2025?", "How many tickets were opened in H1 2025?",
              "How many tickets were opened in the second half of 2024?"):
        assert kinds(db, q, "SELECT COUNT(*) FROM ticket WHERE opened_at >= '2025-01-01' AND opened_at < '2025-04-01'") == []
        assert kinds(db, q, "SELECT COUNT(*) FROM ticket") == []


def test_unrequested_date_filter(db):
    q = "How many tickets are there by channel?"
    assert kinds(db, q, "SELECT channel, COUNT(*) FROM ticket GROUP BY channel") == []
    assert kinds(db, q, "SELECT channel, COUNT(*) FROM ticket WHERE opened_at >= '2025-01-01' GROUP BY channel") == ["unrequested_date_filter"]


def test_an_as_of_question_allows_a_one_sided_bound(db):
    q = "How many tickets are still not closed?"
    assert kinds(db, q, "SELECT COUNT(*) FROM ticket WHERE closed_date IS NULL OR closed_date > '2025-12-31'") == []


@pytest.mark.parametrize("q,sql", [
    ("What is the average daily rate of agents per team?", "SELECT team, AVG(dailyRate) FROM agent GROUP BY team"),
    ("How many monthly subscriptions are there?", "SELECT COUNT(*) FROM subscription WHERE billing_cycle = 'MONTHLY'"),
])
def test_misleading_temporal_vocabulary_is_not_a_grain_request(db, q, sql):
    assert kinds(db, q, sql) == []


def test_a_category_of_another_table_does_not_hide_a_grain_request(db):
    # WEEKLY is a billing cycle of subscriptions, not of tickets
    assert kinds(db, "What is the weekly number of tickets opened?", "SELECT COUNT(*) FROM ticket") == ["grain_missing"]


def test_event_date_choice_is_not_judged(db):
    # which date column a question means stays with the I1 date-role logic (clarification), never with this check
    q = "How many tickets were closed in March 2025?"
    assert kinds(db, q, "SELECT COUNT(*) FROM ticket WHERE opened_at >= '2025-03-01' AND opened_at < '2025-04-01'") == []


def test_unparseable_sql_and_missing_profiles_never_raise(db):
    s, _ = db
    assert tc.check("monthly tickets", "SELEC broken", s, {}) == []
    assert tc.warnings_for("How many tickets per month?", "SELECT COUNT(*) FROM ticket", s, None) != []


def test_warning_lines_carry_the_prefix_and_skip_a_range_already_stated(db):
    s, prof = db
    sql = "SELECT COUNT(*) FROM ticket WHERE opened_at >= '2025-03-01' AND opened_at <= '2025-04-01'"
    q = "How many tickets were opened in March 2025?"
    lines = tc.warnings_for(q, sql, s, prof)
    assert len(lines) == 1 and lines[0].startswith("Time check: The date range on ticket.opened_at")
    assert tc.warnings_for(q, sql, s, prof, existing=["The date range on ticket.opened_at includes 2025-04-01"]) == []


# ------------------------------------------------------------------------------------------------------------ pipeline
NO_GRAIN = ("SELECT c.first_name, SUM(p.amount) AS total FROM customers c JOIN orders o ON o.customer_id = c.customer_id "
            "JOIN payments p ON p.order_id = o.order_id GROUP BY c.customer_id ORDER BY total DESC")
QM = "What is the monthly total paid by each customer?"


def _run(manager, engine, schema, llm, question):
    return text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema), question=question, history=[],
                                    manager=manager, llm=llm)


def test_flag_off_changes_nothing(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "TEMPORAL_INTENT_CHECKS", False)
    engine, schema = build_index(manager, shop_path)
    llm = FakeLLM(lambda q, ctx: NO_GRAIN)
    out = _run(manager, engine, schema, llm, QM)
    assert out.status == "ok" and not any(w.startswith(tc.PREFIX) for w in out.warnings)


def test_flag_on_adds_a_warning_only(manager, shop_path, monkeypatch):
    engine, schema = build_index(manager, shop_path)
    monkeypatch.setattr(Config, "TEMPORAL_INTENT_CHECKS", False)
    off = _run(manager, engine, schema, FakeLLM(lambda q, ctx: NO_GRAIN), QM)
    monkeypatch.setattr(Config, "TEMPORAL_INTENT_CHECKS", True)
    llm = FakeLLM(lambda q, ctx: NO_GRAIN)
    on = _run(manager, engine, schema, llm, QM)
    assert on.status == off.status == "ok"
    assert on.sql == off.sql and on.result["rows"] == off.result["rows"]          # never rewritten
    assert on.attempts == 1 and llm.calls == ["rag_sql"]                            # never repaired, no extra model call
    added = [w for w in on.warnings if w not in off.warnings]
    assert added == [w for w in on.warnings if w.startswith(tc.PREFIX)] and len(added) == 1, on.warnings
    assert "monthly breakdown" in added[0]


def test_flag_on_is_silent_when_the_sql_matches_the_question(manager, shop_path, monkeypatch):
    monkeypatch.setattr(Config, "TEMPORAL_INTENT_CHECKS", True)
    engine, schema = build_index(manager, shop_path)
    good = NO_GRAIN.replace("SELECT c.first_name,", "SELECT c.first_name, strftime('%Y-%m', o.order_date) AS month,") \
                   .replace("GROUP BY c.customer_id", "GROUP BY c.customer_id, month")
    out = _run(manager, engine, schema, FakeLLM(lambda q, ctx: good), QM)
    assert out.status == "ok" and not any(w.startswith(tc.PREFIX) for w in out.warnings), out.warnings
