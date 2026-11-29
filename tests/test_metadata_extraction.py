import sqlite3

from core import db_connector
from tests.conftest import connect


def test_extracts_tables_columns_keys_and_relationships(shop_path):
    engine, schema = connect(shop_path)
    assert {"customers", "orders", "order_items", "payments", "products"} <= set(schema.tables)
    orders = schema.tables["orders"]
    assert orders["primary_key"] == ["order_id"]
    assert {"column": "customer_id", "ref_table": "customers", "ref_column": "customer_id"} == {
        k: orders["foreign_keys"][0][k] for k in ("column", "ref_table", "ref_column")}
    col = {c["name"]: c for c in orders["columns"]}
    assert col["customer_id"]["nullable"] is False and col["order_id"]["primary_key"] is True
    assert any(i["columns"] == ["customer_id"] for i in orders["indexes"])
    assert schema.default_schema == "main" and "main" in schema.schema_names


def test_existing_schema_shape_and_text_are_preserved(shop_path):
    engine, schema = connect(shop_path)
    info = schema.tables["customers"]
    assert {"columns", "primary_key", "foreign_keys"} <= set(info)
    assert "TABLE customers (" in schema.schema_text and "-- foreign keys: customer_id -> customers.customer_id" in schema.schema_text
    assert db_connector.all_known_identifiers(schema) >= {"customers", "email"}


def test_views_and_definitions_are_extracted(tmp_path):
    path = str(tmp_path / "v.db")
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, a INT); CREATE VIEW v AS SELECT id, a FROM t;")
    con.close()
    _, schema = connect(path)
    assert schema.tables["v"]["kind"] == "view" and [c["name"] for c in schema.tables["v"]["columns"]] == ["id", "a"]
    assert "CREATE VIEW v" in schema.tables["v"]["definition"]
    assert "VIEW v (" in schema.schema_text


def test_row_counts(shop_path):
    engine, schema = connect(shop_path)
    counts = db_connector.fetch_row_counts(engine, schema)
    assert counts["customers"] == (60, True) and counts["orders"][0] == 400


def test_fingerprint_stable_and_detects_changes(fresh_db):
    engine, a = connect(fresh_db)
    assert db_connector.introspect_schema(engine).fingerprint == a.fingerprint
    with engine.begin() as c:
        c.exec_driver_sql("INSERT INTO categories VALUES (99, 'x')")
    assert db_connector.introspect_schema(engine).fingerprint == a.fingerprint
    with engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE customers ADD COLUMN phone TEXT")
    b = db_connector.introspect_schema(engine)
    assert b.fingerprint != a.fingerprint
    changed = [t for t in b.tables if a.table_fingerprints.get(t) != b.table_fingerprints[t]]
    assert changed == ["customers"]


def test_connection_url_does_not_leak_through_schema(shop_path):
    _, schema = connect(shop_path)
    assert "sqlite:///" not in schema.schema_text and shop_path not in schema.schema_text


def test_comments_are_captured_when_supported():
    import pytest
    from tests.test_multi_engine import pg_engine
    engine = pg_engine()
    if engine is None:
        pytest.skip("PostgreSQL not available")
    with engine.begin() as c:
        c.exec_driver_sql("DROP TABLE IF EXISTS commented")
        c.exec_driver_sql("CREATE TABLE commented (id INT PRIMARY KEY, amt NUMERIC(8,2))")
        c.exec_driver_sql("COMMENT ON TABLE commented IS 'Customer invoices'")
        c.exec_driver_sql("COMMENT ON COLUMN commented.amt IS 'Invoice total in USD'")
    schema = db_connector.introspect_schema(engine)
    assert schema.tables["commented"]["comment"] == "Customer invoices"
    assert {c["name"]: c["comment"] for c in schema.tables["commented"]["columns"]}["amt"] == "Invoice total in USD"
