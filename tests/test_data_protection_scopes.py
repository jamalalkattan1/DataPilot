"""SELECT * and derived tables under the data policy (2026-11-17). Before this fix `*` was expanded only in the outermost SELECT and
to every table of the whole statement: the second arm of a UNION and SELECT * inside a subquery or CTE were never expanded (restricted
columns came through), and SELECT * FROM (subquery) was rewritten to columns of a table that is not in scope (a failing query)."""
import sqlite3

import pytest

from core import data_protection as dp
from core import db_connector, query_executor
from core.rbac import Principal


@pytest.fixture()
def bank(tmp_path):
    path = str(tmp_path / "b.db")
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE customer (customer_id INTEGER PRIMARY KEY, full_name TEXT, email TEXT, national_id TEXT, branch_id INTEGER);
    CREATE TABLE country (code TEXT PRIMARY KEY, name TEXT, life REAL);
    INSERT INTO customer VALUES (1,'Ann Lee','ann@x.com','NID123456',1),(2,'Bo Kim','bo@y.org','NID777777',2);
    INSERT INTO country VALUES ('A','Aland',80),('B','Bel',70),('C','Cro',60),('D','Dan',50);""")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return engine, db_connector.introspect_schema(engine)


def _p():
    return Principal(user_id=1, tenant_id=1, roles=("r",), role_ids=(1,), permissions=frozenset(("query:run", "query:detail")),
                     clearance="confidential")


def _run(engine, schema, sql):
    p = _p()
    q = dp.enforce(sql, schema, dp.PolicyResolver(p, []), p)
    return q, dp.apply_masks(query_executor.execute_query(engine, q.sql, 5, 100), q.masks)["rows"]


def _no_secrets(rows):
    text = str(rows)
    return "NID" not in text and "ann@" not in text and "Ann Lee" not in text


@pytest.mark.parametrize("sql", [
    "SELECT 1, 2, 3, 4 UNION ALL SELECT * FROM customer",                 # second arm of a compound statement
    "SELECT x.national_id FROM (SELECT * FROM customer) x",                # a restricted column through a derived table
    "WITH c AS (SELECT * FROM customer) SELECT c.national_id FROM c",      # ... and through a CTE
    "SELECT * FROM (SELECT * FROM customer) t",
    "WITH c AS (SELECT * FROM customer) SELECT * FROM c",
])
def test_restricted_and_masked_values_never_come_through_a_star(bank, sql):
    engine, schema = bank
    try:
        _q, rows = _run(engine, schema, sql)
    except (dp.PolicyDenied, query_executor.ExecutionError):
        return
    assert _no_secrets(rows)


def test_star_over_a_derived_table_is_its_own_columns_and_masks_carry_through(bank):
    engine, schema = bank
    q, rows = _run(engine, schema, "SELECT * FROM (SELECT * FROM customer) t")
    assert "national_id" not in q.sql and q.masks == {1: "name", 2: "email"}
    assert rows and _no_secrets(rows)


def test_per_arm_ranking_union_runs_and_masks_both_arms(bank):
    engine, schema = bank
    sql = ("SELECT * FROM (SELECT customer_id, email FROM customer ORDER BY customer_id LIMIT 1) AS _a1 UNION ALL "
           "SELECT * FROM (SELECT customer_id, email FROM customer ORDER BY customer_id DESC LIMIT 1) AS _a2")
    q, rows = _run(engine, schema, sql)
    assert q.masks == {1: "email"} and len(rows) == 2 and _no_secrets(rows)
    q, rows = _run(engine, schema, "SELECT * FROM (SELECT name, life FROM country ORDER BY life DESC LIMIT 2) AS _arm1 UNION "
                                   "SELECT * FROM (SELECT name, life FROM country ORDER BY life ASC LIMIT 2) AS _arm2")
    assert {r["name"] for r in rows} == {"Aland", "Bel", "Cro", "Dan"}


@pytest.mark.parametrize("sql", [
    "SELECT * FROM (SELECT customer_id, email FROM customer ORDER BY email LIMIT 1) AS _a1",
    "SELECT t.customer_id FROM (SELECT customer_id, email FROM customer) t WHERE t.email LIKE 'a%'",
    "SELECT t.customer_id, t.email FROM (SELECT customer_id, email FROM customer) t ORDER BY t.email",
    "SELECT t.customer_id, UPPER(t.email) FROM (SELECT customer_id, email FROM customer) t",
    "SELECT customer_id, email FROM (SELECT customer_id, email FROM customer) t WHERE email LIKE 'a%'",
])
def test_masked_values_cannot_be_filtered_sorted_or_transformed_through_a_derived_table(bank, sql):
    engine, schema = bank
    p = _p()
    with pytest.raises(dp.PolicyDenied):
        dp.enforce(sql, schema, dp.PolicyResolver(p, []), p)


def test_star_over_an_unresolvable_source_is_refused(bank):
    engine, schema = bank
    p = _p()
    with pytest.raises(dp.PolicyDenied):
        dp.enforce("SELECT t.* FROM customer c", schema, dp.PolicyResolver(p, []), p)
