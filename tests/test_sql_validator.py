import pytest

from core.sql_validator import FixableSQLError, SQLValidationError, validate_and_prepare, validate_query
from tests.conftest import connect


@pytest.fixture(scope="module")
def schema(shop_path):
    return connect(shop_path)[1]


def test_legacy_signature_still_works():
    sql = validate_and_prepare("SELECT name FROM employees", {"employees", "name"}, 500)
    assert sql.endswith("LIMIT 500")
    assert validate_and_prepare("```sql\nSELECT name FROM employees LIMIT 5;\n```", {"employees"}, 500).endswith("LIMIT 5")


@pytest.mark.parametrize("sql", [
    "DROP TABLE customers", "DELETE FROM customers", "UPDATE customers SET city='x'", "INSERT INTO customers VALUES (1)",
    "SELECT 1; DROP TABLE customers", "PRAGMA table_info(customers)", "ATTACH DATABASE 'x' AS y",
    "SELECT * INTO newt FROM customers", "SELECT load_extension('x')", "SELECT pg_sleep(10)",
    "CREATE TABLE x (a int)", "WITH x AS (SELECT 1) DELETE FROM customers",
])
def test_blocks_unsafe_statements(schema, sql):
    with pytest.raises(SQLValidationError):
        validate_query(sql, schema=schema, max_rows=100)


def test_unsafe_blocks_are_not_retryable(schema):
    with pytest.raises(SQLValidationError) as exc:
        validate_query("DELETE FROM customers", schema=schema)
    assert not isinstance(exc.value, FixableSQLError)


def test_keywords_inside_literals_and_functions_are_allowed(schema):
    validate_query("SELECT replace(first_name,'a','b') FROM customers WHERE city = 'delete; drop'", schema=schema)
    validate_query("SELECT created_at_x FROM (SELECT first_name AS created_at_x FROM customers)", schema=schema)


def test_unknown_table_and_column_are_rejected(schema):
    with pytest.raises(FixableSQLError, match="unknown table"):
        validate_query("SELECT * FROM nosuch", schema=schema)
    with pytest.raises(FixableSQLError, match="unknown or ambiguous column"):
        validate_query("SELECT c.nme FROM customers c", schema=schema)
    with pytest.raises(FixableSQLError, match="unknown table"):
        validate_query("SELECT name FROM sqlite_master", schema=schema)
    with pytest.raises(FixableSQLError, match="ambiguous"):
        validate_query("SELECT order_id FROM orders o JOIN order_items i ON o.order_id = i.order_id", schema=schema)


def test_syntax_error_is_reported_cleanly(schema):
    with pytest.raises(FixableSQLError, match="not valid sqlite syntax") as exc:
        validate_query("SELECT FROM WHERE", schema=schema)
    assert "Token" not in str(exc.value)


def test_complex_valid_queries_pass(schema):
    sql = """WITH t AS (SELECT customer_id, SUM(amount) AS s FROM payments p JOIN orders o ON o.order_id = p.order_id
             GROUP BY customer_id) SELECT c.first_name, t.s FROM customers c JOIN t ON t.customer_id = c.customer_id
             WHERE c.signup_date >= '2024-01-01' ORDER BY t.s DESC"""
    vq = validate_query(sql, schema=schema, max_rows=50)
    assert vq.sql.rstrip().endswith("LIMIT 50") and set(vq.tables) == {"customers", "orders", "payments"}
    assert any({j["left_table"], j["right_table"]} == {"orders", "payments"} for j in vq.joins)


def test_limit_appended_after_line_comment(schema):
    vq = validate_query("SELECT * FROM customers -- everyone", schema=schema, max_rows=10)
    assert vq.sql.splitlines()[-1] == "LIMIT 10"


def test_cartesian_join_warns_and_where_join_does_not(schema):
    assert validate_query("SELECT 1 FROM customers c JOIN orders o", schema=schema).warnings
    assert not validate_query("SELECT 1 FROM customers c, orders o WHERE c.customer_id = o.customer_id",
                              schema=schema).warnings


def test_case_insensitive_identifiers(schema):
    validate_query("SELECT FIRST_NAME FROM CUSTOMERS WHERE City = 'Amman'", schema=schema)


@pytest.mark.parametrize("sql", [
    "WITH x AS (SELECT * FROM customers) SELECT first_name FROM x",
    "WITH x AS (SELECT c.*, 1 AS rn FROM customers c) SELECT customer_id FROM x WHERE rn = 1",
    "SELECT first_name FROM (SELECT * FROM customers) t",
    "WITH a AS (SELECT * FROM orders), b AS (SELECT a.*, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY order_id) rn FROM a) SELECT order_id FROM b WHERE rn = 1",
])
def test_star_in_cte_or_subquery_does_not_hide_columns(schema, sql):
    validate_query(sql, schema=schema, max_rows=10)


def test_star_expansion_still_rejects_unknown_columns(schema):
    with pytest.raises(FixableSQLError, match="unknown or ambiguous column"):
        validate_query("WITH x AS (SELECT * FROM customers) SELECT nope FROM x", schema=schema)
