"""E11 (2026-11-28): the mixed-currency check pairs an amount with the currency column that shares its name prefix.

Measured before the change: SUM(BLL_AMT) was checked against TXN_CCY (the first currency column of the table, 13 currencies)
although the table stores BLL_CCY (one currency) beside it; the check rejected the reference SQL of 3 of 241 banking questions."""
import sqlalchemy as sa

from config import Config
from core import db_connector, financial_checks as FC


def _db():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as c:
        c.exec_driver_sql("CREATE TABLE tlog (id INTEGER, txn_amt REAL, txn_ccy TEXT, bll_amt REAL, bll_ccy TEXT)")
        c.exec_driver_sql("CREATE TABLE ldg (id INTEGER, txn_amt REAL, txn_ccy TEXT, bll_amt REAL, stl_amt REAL, stl_ccy TEXT)")
        for i, ccy in enumerate(["USD", "EUR", "GBP"]):
            c.exec_driver_sql(f"INSERT INTO tlog VALUES ({i}, 10, '{ccy}', 12, 'JOD')")
            c.exec_driver_sql(f"INSERT INTO ldg VALUES ({i}, 10, '{ccy}', 12, 11, '{ccy}')")
    return eng, db_connector.introspect_schema(eng)


def _mixed(sql, eng, sch):
    r = FC.check(sql, sch, eng, "sqlite")
    return [e for e in r["errors"] + r["warnings"] if "more than one currency" in e]


def test_amount_uses_its_own_currency_column():
    eng, sch = _db()
    assert not _mixed("SELECT SUM(bll_amt) FROM tlog", eng, sch)      # bll_ccy holds one currency
    assert _mixed("SELECT SUM(txn_amt) FROM tlog", eng, sch)          # txn_ccy holds three


def test_amount_without_its_own_currency_is_not_checked_against_other_amounts_currencies():
    eng, sch = _db()
    assert not _mixed("SELECT SUM(bll_amt) FROM ldg", eng, sch)
    assert _mixed("SELECT SUM(stl_amt) FROM ldg", eng, sch)


def test_switch_off_restores_first_currency_column():
    eng, sch = _db()
    old = Config.FIN_PAIR_CURRENCY
    try:
        Config.FIN_PAIR_CURRENCY = False
        assert _mixed("SELECT SUM(bll_amt) FROM tlog", eng, sch)
    finally:
        Config.FIN_PAIR_CURRENCY = old
