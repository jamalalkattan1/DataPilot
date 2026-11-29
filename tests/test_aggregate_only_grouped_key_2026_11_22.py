"""Aggregate-only roles (no query:detail, e.g. Normal Users): a plain column of a table instance grouped by its whole declared primary
key is allowed - one value per group, e.g. the department name in a count per department id. Found 2026-11-22: the correct
"SELECT d.name, COUNT(e.id) ... GROUP BY d.id" was refused as "individual records". Everything that was refused for a real reason
stays refused (other table instances, self-joins, tables without a declared key, partial composite keys, expressions, and each
column's own deny / mask / aggregate-only policy)."""
import sqlite3

import pytest

from core import data_protection as dp
from core import db_connector
from core.rbac import Principal


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "hr.db")
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE dept (dept_id INTEGER PRIMARY KEY, dept_name TEXT);
    CREATE TABLE emp (emp_id INTEGER PRIMARY KEY, emp_name TEXT, dept_id INTEGER REFERENCES dept(dept_id), manager_id INTEGER,
                      salary REAL);
    CREATE TABLE visit_log (visit_ref INTEGER, emp_id INTEGER, note TEXT);
    CREATE TABLE shift (emp_id INTEGER, day TEXT, hours REAL, PRIMARY KEY (emp_id, day));
    CREATE TABLE customer (customer_id INTEGER PRIMARY KEY, national_id TEXT, email TEXT, segment TEXT);
    CREATE TABLE purchase (purchase_id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL);
    INSERT INTO dept VALUES (1,'Sales'),(2,'Ops');
    INSERT INTO emp VALUES (1,'Ann',1,NULL,100),(2,'Bo',1,1,90),(3,'Cy',2,1,80);""")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=path)
    schema = db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)
    return schema


def aggregate_only():
    return Principal(user_id=1, tenant_id=1, roles=("business_user",), role_ids=(1,), permissions=frozenset({"query:run"}),
                     clearance="confidential")


def check(schema, sql):
    p = aggregate_only()
    return dp.enforce(sql, schema, dp.PolicyResolver(p, []), p)


@pytest.mark.parametrize("sql", [
    "SELECT d.dept_name, COUNT(e.emp_id) AS n FROM emp e JOIN dept d ON e.dept_id = d.dept_id GROUP BY d.dept_id",
    "SELECT Departments.dept_name, COUNT(*) FROM emp JOIN dept AS Departments ON emp.dept_id = Departments.dept_id GROUP BY Departments.dept_id",
    "SELECT dept_name, COUNT(*) FROM dept GROUP BY dept_id",
    "SELECT d.dept_id, d.dept_name, AVG(e.salary) FROM emp e JOIN dept d ON e.dept_id = d.dept_id GROUP BY d.dept_id",
    "SELECT s.emp_id, s.day, s.hours FROM shift s GROUP BY s.emp_id, s.day",
])
def test_columns_determined_by_a_grouped_primary_key_are_allowed(db, sql):
    assert check(db, sql).detail_blocked is False


@pytest.mark.parametrize("sql", [
    # a column of another table instance than the grouped key
    "SELECT e.emp_name, COUNT(*) FROM emp e JOIN dept d ON e.dept_id = d.dept_id GROUP BY d.dept_id",
    # self-join: grouped by one alias, the column comes from the other
    "SELECT b.emp_name, COUNT(*) FROM emp a JOIN emp b ON a.manager_id = b.emp_id GROUP BY a.emp_id",
    # no declared primary key
    "SELECT v.note, COUNT(*) FROM visit_log v GROUP BY v.visit_ref",
    # only part of a composite key
    "SELECT s.hours, COUNT(*) FROM shift s GROUP BY s.emp_id",
    # an expression, not a plain column
    "SELECT UPPER(d.dept_name), COUNT(*) FROM dept d GROUP BY d.dept_id",
    # no GROUP BY at all
    "SELECT emp_name, salary FROM emp",
    # an ambiguous unqualified column
    "SELECT emp_id, COUNT(*) FROM emp JOIN visit_log ON emp.emp_id = visit_log.emp_id GROUP BY visit_log.visit_ref",
])
def test_individual_records_stay_refused(db, sql):
    with pytest.raises(dp.PolicyDenied):
        check(db, sql)


def test_each_columns_own_policy_still_applies_when_its_key_is_grouped(db):
    # restricted data stays denied even though customer_id (the key) is grouped
    with pytest.raises(dp.PolicyDenied):
        check(db, "SELECT c.national_id, SUM(p.amount) FROM purchase p JOIN customer c ON p.customer_id = c.customer_id GROUP BY c.customer_id")
    # a masked column is still masked in the output
    q = check(db, "SELECT c.email, SUM(p.amount) FROM purchase p JOIN customer c ON p.customer_id = c.customer_id GROUP BY c.customer_id")
    assert q.masks == {0: "email"}


def test_query_detail_roles_are_unchanged(db):
    p = Principal(user_id=1, tenant_id=1, roles=("data_analyst",), role_ids=(1,), permissions=frozenset({"query:run", "query:detail"}),
                  clearance="confidential")
    assert not dp.enforce("SELECT emp_name FROM emp", db, dp.PolicyResolver(p, []), p).detail_blocked
