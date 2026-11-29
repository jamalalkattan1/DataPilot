"""Aggregate-only roles (no query:detail, e.g. Members): a GROUP BY written as an output alias or an ordinal groups by the SELECT
expression it names. Found 2026-11-29 in the demo: "How many cards were issued in each year?" generated
"SELECT strftime('%Y', ISS_DT) AS Year, COUNT(*) AS Card_Count FROM CM_CRDMST GROUP BY Year" and was refused as "individual
records" because the check compared the expression with the alias text. Only aggregates and grouped expressions stay allowed;
everything else is refused as before."""
import sqlite3

import pytest

from core import data_protection as dp
from core import db_connector
from core.rbac import Principal


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "cards.db")
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE CM_CRDMST (CRD_ID INTEGER PRIMARY KEY, ISS_DT TEXT, CRD_TYP TEXT, CH_NM TEXT);
    CREATE TABLE customer (customer_id INTEGER PRIMARY KEY, national_id TEXT, email TEXT, segment TEXT, yr TEXT);
    INSERT INTO CM_CRDMST VALUES (1,'2024-01-05','C','Ann'),(2,'2024-03-01','D','Bo'),(3,'2025-02-02','C','Cy');""")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)
    return schema


def member():
    return Principal(user_id=5, tenant_id=1, roles=("business_user",), role_ids=(6,), permissions=frozenset({"query:run"}),
                     clearance="confidential")


def check(schema, sql):
    p = member()
    return dp.enforce(sql, schema, dp.PolicyResolver(p, []), p, "sqlite")


@pytest.mark.parametrize("sql", [
    # GROUP BY alias (the demo query)
    "SELECT strftime('%Y', ISS_DT) AS Year, COUNT(*) AS Card_Count FROM CM_CRDMST GROUP BY Year;",
    # GROUP BY ordinal position
    "SELECT strftime('%Y', ISS_DT) AS Year, COUNT(*) AS Card_Count FROM CM_CRDMST GROUP BY 1",
    "SELECT COUNT(*) AS n, CRD_TYP FROM CM_CRDMST GROUP BY 2",
    # GROUP BY the full expression (allowed before the fix too)
    "SELECT strftime('%Y', ISS_DT) AS Year, COUNT(*) FROM CM_CRDMST GROUP BY strftime('%Y', ISS_DT)",
    # alias of a plain column
    "SELECT CRD_TYP AS card_type, COUNT(*) FROM CM_CRDMST GROUP BY card_type",
])
def test_grouped_by_alias_ordinal_or_expression_is_allowed(db, sql):
    assert check(db, sql).detail_blocked is False


@pytest.mark.parametrize("sql", [
    # a genuinely non-aggregated, non-grouped column next to a grouped alias
    "SELECT strftime('%Y', ISS_DT) AS Year, CH_NM, COUNT(*) FROM CM_CRDMST GROUP BY Year",
    # an ordinal that points at the aggregate, not at the plain column
    "SELECT CH_NM, COUNT(*) AS n FROM CM_CRDMST GROUP BY 2",
    # an ordinal out of range
    "SELECT CH_NM, COUNT(*) FROM CM_CRDMST GROUP BY 3",
    # an alias that is also a real column name: the database may group by the column, so it is not resolved
    "SELECT segment AS yr, email, COUNT(*) FROM customer GROUP BY yr",
    # an alias used by two output columns is ambiguous
    "SELECT CH_NM AS x, CRD_TYP AS x, COUNT(*) FROM CM_CRDMST GROUP BY x",
    # no GROUP BY at all
    "SELECT strftime('%Y', ISS_DT) AS Year FROM CM_CRDMST",
])
def test_individual_records_stay_refused(db, sql):
    with pytest.raises(dp.PolicyDenied):
        check(db, sql)


def test_query_detail_roles_are_unchanged(db):
    p = Principal(user_id=1, tenant_id=1, roles=("data_analyst",), role_ids=(5,), permissions=frozenset({"query:run", "query:detail"}),
                  clearance="confidential")
    assert not dp.enforce("SELECT CH_NM FROM CM_CRDMST", db, dp.PolicyResolver(p, []), p, "sqlite").detail_blocked
