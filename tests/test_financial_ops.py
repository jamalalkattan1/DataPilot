from decimal import Decimal as Dc

import pytest

from core import financial_ops as f


def test_floats_refused_and_binary_error_avoided():
    with pytest.raises(f.FinancialError):
        f.D(0.1)
    assert sum((f.D("0.1") for _ in range(10)), Dc(0)) == Dc("1.0")


def test_currencies_never_combined():
    t = f.sum_by_currency([{"amount": "10.10", "currency": "usd"}, {"amount": "5", "currency": "JOD"}, {"amount": "0.20", "currency": "USD"}])
    assert t == {"USD": Dc("10.30"), "JOD": Dc("5")}
    with pytest.raises(f.FinancialError):
        f.sum_by_currency([{"amount": 1, "currency": None}])


def test_rounding_minor_units_and_bankers():
    assert f.quantize("2.345", "USD") == Dc("2.34") and f.quantize("2.345", "USD", "half_up") == Dc("2.35")
    assert f.quantize("1.2345", "JOD") == Dc("1.234") and f.quantize("100.5", "JPY") == Dc("100")


def test_fx_requires_explicit_rate():
    assert f.convert("100", "USD", "JOD", {("USD", "JOD"): Dc("0.709")}) == Dc("70.900")
    with pytest.raises(f.FinancialError):
        f.convert("100", "JOD", "USD", {("USD", "JOD"): Dc("0.709")})


def test_debit_credit_unknown_flag_raises():
    assert f.signed_amount({"amount": "5", "dc": "C"}) == Dc("-5")
    with pytest.raises(f.FinancialError):
        f.signed_amount({"amount": "5", "dc": "X"})


def test_pending_vs_settled_split_and_unknown_kept_apart():
    s = f.split_by_status([{"status": "settled"}, {"status": "PENDING"}, {"status": "REVERSED"}, {"status": "???"}])
    assert [len(s[k]) for k in ("settled", "pending", "reversed", "unknown")] == [1, 1, 1, 1]


def test_reversal_netting_and_unmatched():
    rows = [{"id": 1, "amount": "100"}, {"id": 2, "amount": "100", "reverses_id": 1}, {"id": 3, "amount": "40"},
            {"id": 4, "amount": "7", "reverses_id": 3}]
    total, unmatched = f.net_reversals(rows)
    assert total == Dc("40") and unmatched == [4]


def test_duplicates_and_reconciliation():
    rows = [{"account": "A", "amount": "1", "value_date": "d", "reference": "r"}] * 2
    assert len(f.find_duplicates(rows)) == 1
    r = f.reconcile([{"amount": "10.005"}, {"amount": "5"}], "15.00", "USD")
    assert r["difference"] == Dc("0.00") and r["reconciled"]
    assert not f.reconcile([{"amount": "1"}], "2", "USD")["reconciled"]
