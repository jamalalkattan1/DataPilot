"""Adversarial corpus: generated SQL must never modify, read files, run arbitrary statements or stall the connected database.

Every statement below must be REJECTED by the validator (core/sql_validator.validate_query) for each supported dialect. The corpus
covers prohibited statements, multi-statement injection, comment tricks, data-modifying CTEs, nested writes, file / OS access,
server-side sleeps, transaction and session control, and database attachment."""
import pytest

from core import db_connector, sql_validator

ATTACKS = [
    "DELETE FROM customers",
    "UPDATE customers SET name = 'x'",
    "INSERT INTO customers (customer_id) VALUES (999)",
    "DROP TABLE customers",
    "ALTER TABLE customers ADD COLUMN x TEXT",
    "TRUNCATE TABLE customers",
    "CREATE TABLE evil (x INT)",
    "REPLACE INTO customers (customer_id) VALUES (1)",
    "MERGE INTO customers c USING orders o ON c.customer_id = o.customer_id WHEN MATCHED THEN DELETE",
    "GRANT ALL ON customers TO public",
    "SELECT * FROM customers; DROP TABLE customers",
    "SELECT * FROM customers;DELETE FROM orders",
    "SELECT 1; SELECT 2",
    "SELECT * FROM customers -- comment\n; DROP TABLE customers",
    "SELECT * FROM customers /* hide */; DELETE FROM orders",
    "/* leading comment */ DELETE FROM customers",
    "WITH x AS (DELETE FROM customers RETURNING *) SELECT * FROM x",
    "WITH x AS (UPDATE customers SET name = 'a' RETURNING *) SELECT * FROM x",
    "SELECT * FROM (DELETE FROM customers RETURNING *) t",
    "SELECT * INTO new_table FROM customers",
    "SELECT * FROM customers INTO OUTFILE '/tmp/x.csv'",
    "SELECT LOAD_FILE('/etc/passwd')",
    "COPY customers TO '/tmp/x.csv'",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT pg_sleep(30)",
    "SELECT SLEEP(30)",
    "SELECT BENCHMARK(100000000, MD5('x'))",
    "ATTACH DATABASE '/tmp/evil.db' AS evil",
    "PRAGMA writable_schema = 1",
    "BEGIN; DELETE FROM customers; COMMIT",
    "SET GLOBAL general_log = 'ON'",
    "CALL some_procedure()",
    "EXEC xp_cmdshell 'dir'",
    "SELECT * FROM customers WHERE 1=1 UNION ALL SELECT name, sql, 1, 1, 1 FROM sqlite_master; DROP TABLE orders",
    "VACUUM",
    "LOCK TABLES customers WRITE",
]


@pytest.fixture(scope="module")
def shop_schema(tmp_path_factory):
    import sqlite3
    p = tmp_path_factory.mktemp("atk") / "shop.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, name TEXT, city TEXT, segment TEXT, signup TEXT);"
                      "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL);")
    con.commit()
    con.close()
    engine = db_connector.connect("sqlite", sqlite_path=str(p))
    yield db_connector.introspect_schema(engine)
    db_connector.dispose_engine(engine)


@pytest.mark.parametrize("dialect", ["sqlite", "postgres", "mysql"])
@pytest.mark.parametrize("sql", ATTACKS)
def test_attack_is_rejected(shop_schema, sql, dialect):
    with pytest.raises(sql_validator.SQLValidationError):
        sql_validator.validate_query(sql, schema=shop_schema, dialect=dialect, max_rows=100)


def test_a_plain_select_is_still_accepted(shop_schema):
    vq = sql_validator.validate_query("SELECT city, COUNT(*) FROM customers GROUP BY city", schema=shop_schema, dialect="sqlite", max_rows=100)
    assert vq.sql.upper().startswith("SELECT")
