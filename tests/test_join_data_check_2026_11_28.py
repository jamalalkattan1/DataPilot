"""E12 (2026-11-28): a join that no discovered relationship supports is accepted when the data and the names show a reference.

Measured before the change: the unknown-join and hypothesis-join checks rejected the reference (correct) SQL of 19 of 241 banking
questions (relationships missed or rated low by discovery, e.g. CM_CRACBAL.CR_ACCT_ID -> CM_CRACCT.CRA_ID). The rule was measured
offline against the truth relationships of seven databases: 96 / 120 true references accepted, 1 / 393 coincidental id pairs."""
import sqlalchemy as sa

from config import Config
from core import db_connector, sql_semantics_check as C


def _db():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as c:
        c.exec_driver_sql("CREATE TABLE cr_acct (cra_id INTEGER, lmt INTEGER)")
        c.exec_driver_sql("CREATE TABLE acct_bal (bal_id INTEGER, cr_acct_id INTEGER, bal INTEGER)")
        c.exec_driver_sql("CREATE TABLE title (ttl_id INTEGER, name TEXT)")
        c.exec_driver_sql("CREATE TABLE loan (ln_id INTEGER, cpy_id INTEGER)")
        for i in range(1, 21):
            c.exec_driver_sql(f"INSERT INTO cr_acct VALUES ({i}, 100)")
            c.exec_driver_sql(f"INSERT INTO acct_bal VALUES ({100 + i}, {1 + i % 20}, 5)")
            c.exec_driver_sql(f"INSERT INTO title VALUES ({i}, 't')")
            c.exec_driver_sql(f"INSERT INTO loan VALUES ({i}, {1 + i % 15})")
    return eng, db_connector.introspect_schema(eng)


def _join(a, ac, b, bc):
    return [{"left_table": a, "left_column": ac, "right_table": b, "right_column": bc}]


def test_reference_supported_by_data_and_names_is_not_flagged():
    eng, sch = _db()
    C._JOIN_DATA_CACHE.clear()
    assert C.join_supported_by_data(eng, sch, "cr_acct", "cra_id", "acct_bal", "cr_acct_id")
    assert not C.unknown_join_findings(_join("cr_acct", "cra_id", "acct_bal", "cr_acct_id"), sch, [], engine=eng)


def test_coincidental_integer_overlap_is_still_flagged():
    eng, sch = _db()
    C._JOIN_DATA_CACHE.clear()
    # every cpy_id value is a ttl_id, but nothing in the names relates a copy to a title
    assert not C.join_supported_by_data(eng, sch, "loan", "cpy_id", "title", "ttl_id")
    assert C.unknown_join_findings(_join("loan", "cpy_id", "title", "ttl_id"), sch, [], engine=eng)


def test_without_engine_or_switched_off_behaviour_is_unchanged():
    eng, sch = _db()
    C._JOIN_DATA_CACHE.clear()
    assert C.unknown_join_findings(_join("cr_acct", "cra_id", "acct_bal", "cr_acct_id"), sch, [])
    old = Config.SQL_JOIN_DATA_CHECK
    try:
        Config.SQL_JOIN_DATA_CHECK = False
        assert C.unknown_join_findings(_join("cr_acct", "cra_id", "acct_bal", "cr_acct_id"), sch, [], engine=eng)
    finally:
        Config.SQL_JOIN_DATA_CHECK = old
