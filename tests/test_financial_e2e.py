"""Question -> generated SQL -> execution -> Decimal result processing -> answer, against independently computed totals."""
import json
import random
import sqlite3
from decimal import Decimal

import pytest

from core import db_connector, financial_ops, text_to_sql
from tests.conftest import FakeLLM, SessionStub, build_index
from tests.test_multi_engine import pg_engine, mysql8_engine


def _bank(path):
    r = random.Random(3)
    c = sqlite3.connect(path)
    c.executescript("""CREATE TABLE accounts (account_id INTEGER PRIMARY KEY, currency_code TEXT, ledger_balance REAL);
                       CREATE TABLE transactions (txn_id INTEGER PRIMARY KEY, account_id INTEGER REFERENCES accounts(account_id),
                           amount REAL, currency_code TEXT, status TEXT, reverses_txn_id INTEGER);""")
    rows, txns = [], []
    for i in range(1, 41):
        rows.append((i, ["USD", "JOD", "EUR"][i % 3], round(r.uniform(-500, 90000), 2)))
    for i in range(1, 601):
        acct = rows[r.randint(0, 39)]
        txns.append((i, acct[0], round(r.uniform(0.01, 99999.99), 2), acct[1], r.choice(["POSTED", "POSTED", "PENDING", "REVERSED"]), None))
    c.executemany("INSERT INTO accounts VALUES (?,?,?)", rows)
    c.executemany("INSERT INTO transactions VALUES (?,?,?,?,?,?)", txns)
    c.commit()
    c.close()
    return rows, txns


SQL = "SELECT currency_code, SUM(amount) AS total_amount FROM transactions WHERE status = 'POSTED' GROUP BY currency_code"


def _run(engine, schema, mgr, question, sql):
    state = SessionStub(engine, schema)
    llm = FakeLLM(lambda q, ctx: sql, repair_fn=lambda q, ctx, failed, err: failed)
    return text_to_sql.run_question(user_id=1, state=state, question=question, history=[], manager=mgr, llm=llm, narrate=False)


def test_posted_totals_are_exact_decimals_per_currency(tmp_path, manager):
    path = str(tmp_path / "bank.db")
    _, txns = _bank(path)
    engine, schema = build_index(manager, path)
    out = _run(engine, schema, manager, "What is the posted transaction amount per currency?", SQL)
    assert out.status == "ok", out.error
    expected = financial_ops.sum_by_currency([{"amount": repr(t[2]), "currency": t[3]} for t in txns if t[4] == "POSTED"])
    got = {r["currency_code"]: r["total_amount"] for r in out.result["rows"]}
    assert all(isinstance(v, Decimal) for v in got.values())
    for ccy, v in got.items():
        assert v == financial_ops.quantize(expected[ccy], ccy), (ccy, v, expected[ccy])
        assert v.as_tuple().exponent == -financial_ops.minor_units(ccy)
    fin = out.result["financial"]
    assert fin["money_columns"] == ["total_amount"] and fin["currency_column"] == "currency_code" and fin["converted_from_binary_float"] > 0
    assert any("binary floating point" in w for w in out.warnings)
    payload = json.loads(json.dumps(out.result["rows"], default=str))
    assert all("." in str(r["total_amount"]) for r in payload)


def test_pending_and_reversed_rows_are_not_silently_counted(tmp_path, manager):
    path = str(tmp_path / "bank.db")
    _bank(path)
    engine, schema = build_index(manager, path)
    out = _run(engine, schema, manager, "Total transaction amount per currency", "SELECT currency_code, SUM(amount) AS total FROM transactions GROUP BY currency_code")
    assert out.status == "ok"
    assert any("status" in w.lower() for w in out.warnings)


def test_mixed_currency_sum_is_refused_not_combined(tmp_path, manager):
    path = str(tmp_path / "bank.db")
    _bank(path)
    engine, schema = build_index(manager, path)
    out = _run(engine, schema, manager, "Total transaction amount", "SELECT SUM(amount) AS total FROM transactions WHERE status = 'POSTED'")
    assert out.status == "blocked" and "currency" in out.error and out.result is None


def test_amounts_without_currency_are_flagged(tmp_path, manager):
    path = str(tmp_path / "bank.db")
    _bank(path)
    engine, schema = build_index(manager, path)
    out = _run(engine, schema, manager, "Largest ledger balance", "SELECT MAX(ledger_balance) AS top_balance FROM accounts WHERE currency_code = 'USD'")
    assert out.status == "ok"
    v = out.result["rows"][0]["top_balance"]
    assert isinstance(v, Decimal)
    assert any("no currency column" in n for n in out.result["financial"]["notes"])
    assert any("currency" in w and "does not show it" in w for w in out.warnings)


@pytest.mark.parametrize("make", [pg_engine, mysql8_engine], ids=["postgresql16", "mysql8"])
def test_native_decimal_precision_is_preserved_on_real_servers(make, manager):
    e = make()
    if e is None:
        pytest.skip("server not available")
    with e.begin() as c:
        c.exec_driver_sql("DROP TABLE IF EXISTS fin_txn")
        c.exec_driver_sql("CREATE TABLE fin_txn (txn_id INT PRIMARY KEY, amount DECIMAL(20,3), currency_code CHAR(3))")
        vals = [(i, Decimal("1234567890123.455") if i == 1 else Decimal("0.001") * i, "JOD") for i in range(1, 51)]
        for v in vals:
            c.exec_driver_sql(f"INSERT INTO fin_txn VALUES ({v[0]}, {v[1]}, '{v[2]}')")
    schema = db_connector.introspect_schema(e)
    manager.ensure(1, "srv", e, schema, label="srv", db_type=e.dialect.name, wait=True)
    state = SessionStub(e, schema, key="srv")
    out = text_to_sql.run_question(user_id=1, state=state, question="total amount per currency", history=[], manager=manager,
                                   llm=FakeLLM(lambda q, ctx: "SELECT currency_code, SUM(amount) AS total FROM fin_txn GROUP BY currency_code"), narrate=False)
    assert out.status == "ok", out.error
    got = out.result["rows"][0]["total"]
    assert isinstance(got, Decimal) and got == sum((v[1] for v in vals), Decimal(0))
    assert out.result["financial"]["native_decimal_values"] == 1 and out.result["financial"]["converted_from_binary_float"] == 0
