"""Deeper engine checks on real PostgreSQL / MariaDB / Oracle MySQL 8 servers (skipped without servers): relationship discovery
without declared foreign keys, exact Decimal money values, error reporting, write blocking, connection cleanup and a larger schema."""
import decimal

import pytest

from core import db_connector, financial_results, query_executor
from core.rag import profiler, relationships
from tests.test_multi_engine import mysql8_engine, mysql_engine, pg_engine

N_EXTRA = 120


def _ddl(kind):
    num = "NUMERIC(14,2)" if kind == "postgresql" else "DECIMAL(14,2)"
    drops = [f"DROP TABLE IF EXISTS x_sat_{i:03d}" for i in range(N_EXTRA)] + ["DROP TABLE IF EXISTS x_pay", "DROP TABLE IF EXISTS x_acct",
                                                                              "DROP TABLE IF EXISTS x_cust"]
    create = [f"CREATE TABLE x_cust (cust_no INT PRIMARY KEY, cust_nm VARCHAR(40), seg_cd VARCHAR(8))",
              f"CREATE TABLE x_acct (acct_no INT PRIMARY KEY, cust_no INT, ccy_cd CHAR(3), bal_amt {num})",
              f"CREATE TABLE x_pay (pay_id INT PRIMARY KEY, acct_no INT, pay_amt {num}, ccy_cd CHAR(3), pay_dt DATE)"]
    create += [f"CREATE TABLE x_sat_{i:03d} (rec_id INT PRIMARY KEY, cust_no INT, note_txt VARCHAR(20))" for i in range(N_EXTRA)]
    return drops, create


@pytest.fixture(params=["postgresql", "mysql", "mysql8"], scope="module")
def eng(request):
    e = {"postgresql": pg_engine, "mysql": mysql_engine, "mysql8": mysql8_engine}[request.param]()
    if e is None:
        pytest.skip(f"{request.param} server not available")
    kind = "postgresql" if e.dialect.name == "postgresql" else "mysql"
    drops, create = _ddl(kind)
    with e.begin() as c:
        for s in drops + create:
            c.exec_driver_sql(s)
        c.exec_driver_sql("INSERT INTO x_cust VALUES " + ",".join(f"({i}, 'C{i}', '{'RET' if i % 2 else 'COR'}')" for i in range(1, 81)))
        c.exec_driver_sql("INSERT INTO x_acct VALUES " + ",".join(f"({i}, {i % 80 + 1}, '{'USD' if i % 3 else 'JOD'}', {i * 10}.10)"
                                                                  for i in range(1, 201)))
        c.exec_driver_sql("INSERT INTO x_pay VALUES " + ",".join(f"({i}, {i % 200 + 1}, 0.10, '{'USD' if (i % 200 + 1) % 3 else 'JOD'}', "
                                                                 f"'2025-0{i % 9 + 1}-1{i % 9}')" for i in range(1, 601)))
        for i in range(N_EXTRA):
            c.exec_driver_sql(f"INSERT INTO x_sat_{i:03d} VALUES " + ",".join(f"({r}, {r % 80 + 1}, 'n')" for r in range(1, 21)))
    yield e
    with e.begin() as c:
        for s in drops:
            c.exec_driver_sql(s)
    db_connector.dispose_engine(e)


def test_relationships_without_declared_foreign_keys(eng):
    schema = db_connector.introspect_schema(eng)
    tables = {t: schema.tables[t] for t in schema.tables if t.startswith("x_")}
    assert len(tables) == N_EXTRA + 3
    for t, (n, _exact) in db_connector.fetch_row_counts(eng, schema).items():
        schema.tables[t]["row_count"] = n
    profiles = {t: profiler.profile_table(eng, t, schema.tables[t]) for t in tables}
    found = {(r["child_table"], r["child_column"], r["parent_table"], r["parent_column"])
             for r in relationships.infer_relationships(eng, schema, profiles)}
    assert ("x_acct", "cust_no", "x_cust", "cust_no") in found
    assert ("x_pay", "acct_no", "x_acct", "acct_no") in found
    assert not [k for k in found if k[1] == k[3] == "rec_id" and k[0] != k[2]]


def test_money_sums_are_exact_decimals(eng):
    res = query_executor.execute_query(eng, "SELECT ccy_cd, SUM(pay_amt) AS total FROM x_pay GROUP BY ccy_cd ORDER BY ccy_cd", 15, 100)
    res = financial_results.annotate(res, "SELECT ccy_cd, SUM(pay_amt) AS total FROM x_pay GROUP BY ccy_cd",
                                     "postgres" if eng.dialect.name == "postgresql" else "mysql")
    totals = {r["ccy_cd"]: r["total"] for r in res["rows"]}
    assert all(isinstance(v, decimal.Decimal) for v in totals.values())
    assert sum(totals.values()) == decimal.Decimal("60.00")


def test_errors_are_reported_and_writes_are_blocked(eng):
    with pytest.raises(query_executor.ExecutionError):
        query_executor.execute_query(eng, "SELECT no_such_column FROM x_cust", 15, 10)
    with pytest.raises(Exception):
        query_executor.execute_query(eng, "DELETE FROM x_cust", 15, 10)
    assert query_executor.execute_query(eng, "SELECT COUNT(*) AS n FROM x_cust", 15, 10)["rows"][0]["n"] == 80


def test_connections_are_returned_and_disposed(eng):
    for _ in range(25):
        query_executor.execute_query(eng, "SELECT 1 AS one", 15, 1)
    assert eng.pool.checkedout() == 0
