"""Integration tests against real PostgreSQL / MySQL-compatible servers. They
are skipped automatically when no server is reachable. Configure with
DATAPILOT_TEST_PG / DATAPILOT_TEST_MYSQL (MariaDB or MySQL) / DATAPILOT_TEST_MYSQL8 (Oracle MySQL 8 only) as
host:port:database:user:password."""
import os
import time

import pytest

from core import db_connector, query_executor
from core.rag import embeddings, indexer, retriever
from core.sql_validator import validate_query
from tests.conftest import FakeLLM, SessionStub


def _engine(kind: str, env: str, default: str):
    host, port, database, user, password = os.getenv(env, default).split(":")
    try:
        engine = db_connector.connect(kind, host=host, port=port, database=database, username=user, password=password)
        with engine.connect() as c:
            c.exec_driver_sql("SELECT 1")
        return engine
    except Exception:  # noqa: BLE001
        return None


def pg_engine():
    return _engine("postgresql", "DATAPILOT_TEST_PG", "127.0.0.1:5432:dp_test:dp:dp_pass")


def mysql_engine():
    return _engine("mysql", "DATAPILOT_TEST_MYSQL", "127.0.0.1:3306:dp_test:dp:dp_pass")


def mysql8_engine():
    e = _engine("mysql", "DATAPILOT_TEST_MYSQL8", "127.0.0.1:33306:dp_test:dp:dp_pass")
    if e is None:
        return None
    with e.connect() as c:
        version = c.exec_driver_sql("SELECT VERSION()").scalar()
    if "mariadb" in version.lower() or not version.startswith("8."):
        return None
    return e


DDL = {
    "postgresql": ["DROP VIEW IF EXISTS v_big_orders", "DROP TABLE IF EXISTS ord_lines, ord_hdr, cst_mst CASCADE",
                   "CREATE TABLE cst_mst (cst_no INT PRIMARY KEY, cst_nm VARCHAR(50), cty VARCHAR(30))",
                   "CREATE TABLE ord_hdr (ord_no INT PRIMARY KEY, cst_no INT REFERENCES cst_mst(cst_no), "
                   "amt_01 NUMERIC(12,2), dt_02 DATE, sts CHAR(1))",
                   "CREATE TABLE ord_lines (ord_no INT REFERENCES ord_hdr(ord_no), ln INT, qty INT)",
                   "COMMENT ON TABLE cst_mst IS 'Customer master records'",
                   "CREATE VIEW v_big_orders AS SELECT ord_no, amt_01 FROM ord_hdr WHERE amt_01 > 100"],
    "mysql": ["DROP VIEW IF EXISTS v_big_orders", "DROP TABLE IF EXISTS ord_lines", "DROP TABLE IF EXISTS ord_hdr",
              "DROP TABLE IF EXISTS cst_mst",
              "CREATE TABLE cst_mst (cst_no INT PRIMARY KEY, cst_nm VARCHAR(50), cty VARCHAR(30)) "
              "COMMENT='Customer master records'",
              "CREATE TABLE ord_hdr (ord_no INT PRIMARY KEY, cst_no INT, amt_01 DECIMAL(12,2), dt_02 DATE, sts CHAR(1), "
              "FOREIGN KEY (cst_no) REFERENCES cst_mst(cst_no))",
              "CREATE TABLE ord_lines (ord_no INT, ln INT, qty INT, FOREIGN KEY (ord_no) REFERENCES ord_hdr(ord_no))",
              "CREATE VIEW v_big_orders AS SELECT ord_no, amt_01 FROM ord_hdr WHERE amt_01 > 100"],
}


def _load(engine):
    kind = "postgresql" if engine.dialect.name == "postgresql" else "mysql"
    with engine.begin() as c:
        for stmt in DDL[kind]:
            c.exec_driver_sql(stmt)
        for i in range(1, 31):
            c.exec_driver_sql(f"INSERT INTO cst_mst VALUES ({i}, 'Cust {i}', '{'Amman' if i % 2 else 'Cairo'}')")
        for i in range(1, 121):
            c.exec_driver_sql(f"INSERT INTO ord_hdr VALUES ({i}, {i % 30 + 1}, {50 + i * 3}.50, "
                              f"'2025-{i % 12 + 1:02d}-15', '{'ABC'[i % 3]}')")
            c.exec_driver_sql(f"INSERT INTO ord_lines VALUES ({i}, 1, {i % 5 + 1})")
    return engine


@pytest.fixture(params=["postgresql", "mysql", "mysql8"])
def engine(request):
    e = {"postgresql": pg_engine, "mysql": mysql_engine, "mysql8": mysql8_engine}[request.param]()
    if e is None:
        pytest.skip(f"{request.param} server not available")
    return _load(e)


def test_extraction_on_real_engine(engine):
    schema = db_connector.introspect_schema(engine)
    assert {"cst_mst", "ord_hdr", "ord_lines"} <= set(schema.tables)
    assert schema.tables["v_big_orders"]["kind"] == "view"
    assert schema.tables["ord_hdr"]["foreign_keys"][0]["ref_table"] == "cst_mst"
    assert schema.tables["ord_hdr"]["primary_key"] == ["ord_no"]
    assert schema.tables["cst_mst"]["comment"] == "Customer master records"
    counts = db_connector.fetch_row_counts(engine, schema)
    assert counts["cst_mst"][0] == 30 and counts["ord_hdr"][0] in (120,) or counts["ord_hdr"][0] > 0


def test_execution_is_read_only_and_literals_are_safe(engine):
    rows = query_executor.execute_query(
        engine, "SELECT cst_nm FROM cst_mst WHERE cst_nm LIKE '%Cust 1%' AND cty <> '10:30' ORDER BY cst_no")["rows"]
    assert rows and rows[0]["cst_nm"] == "Cust 1"
    with pytest.raises(query_executor.ExecutionError):
        query_executor.execute_query(engine, "DELETE FROM cst_mst")
    with pytest.raises(query_executor.ExecutionError):
        query_executor.execute_query(engine, "UPDATE cst_mst SET cty = 'x'")
    assert query_executor.execute_query(engine, "SELECT COUNT(*) AS n FROM cst_mst")["rows"][0]["n"] == 30
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cst_mst SET cty = cty")


def test_timeout_and_pool_hygiene(engine):
    started = time.time()
    sleep_sql = "SELECT pg_sleep(6)" if engine.dialect.name == "postgresql" else "SELECT SLEEP(6)"
    try:
        query_executor.execute_query(engine, sleep_sql, timeout_seconds=1)
    except query_executor.ExecutionError:
        pass
    assert time.time() - started < 4
    assert query_executor.execute_query(engine, "SELECT COUNT(*) AS n FROM cst_mst")["rows"][0]["n"] == 30
    with engine.begin() as c:
        c.exec_driver_sql("UPDATE cst_mst SET cty = cty")


def test_explain_and_cost(engine):
    plan = query_executor.explain_query(engine, "SELECT * FROM ord_hdr WHERE amt_01 > 100")
    assert plan["ok"]
    if engine.dialect.name == "postgresql":
        assert plan["estimated_cost"] > 0
    with pytest.raises(query_executor.ExecutionError):
        query_executor.explain_query(engine, "SELECT nope FROM ord_hdr")


def test_validator_with_real_schema(engine):
    schema = db_connector.introspect_schema(engine)
    validate_query("SELECT c.cst_nm, SUM(o.amt_01) FROM cst_mst c JOIN ord_hdr o ON o.cst_no = c.cst_no GROUP BY c.cst_nm",
                   schema=schema, dialect=schema.dialect)
    with pytest.raises(Exception, match="column"):
        validate_query("SELECT c.nope FROM cst_mst c", schema=schema, dialect=schema.dialect)


def test_end_to_end_index_retrieval_and_question(engine, store):
    schema = db_connector.introspect_schema(engine)
    mgr = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    status = mgr.ensure(1, "e", engine, schema, label="x", db_type=schema.dialect, wait=True)
    assert status["state"] == "ready", status
    retrieval = retriever.build_context(store, 1, "e", schema, "which customers have the largest order amounts")
    assert {"cst_mst", "ord_hdr"} <= set(retrieval.tables + retrieval.connectors)
    llm = FakeLLM(lambda q, ctx: "SELECT c.cst_nm, SUM(o.amt_01) AS total FROM cst_mst c JOIN ord_hdr o "
                                 "ON o.cst_no = c.cst_no GROUP BY c.cst_nm ORDER BY total DESC")
    from core import text_to_sql
    out = text_to_sql.run_question(user_id=1, state=SessionStub(engine, schema, "e"), question="top customers by amount",
                                   history=[], manager=mgr, llm=llm)
    assert out.status == "ok" and out.result["row_count"] == 30
    assert [w for w in out.warnings if "status column" not in w] == []


def test_mysql8_target_is_really_oracle_mysql8():
    e = mysql8_engine()
    if e is None:
        pytest.skip("Oracle MySQL 8 server not available")
    with e.connect() as c:
        v = c.exec_driver_sql("SELECT VERSION()").scalar()
        comment = c.exec_driver_sql("SELECT @@version_comment").scalar()
    assert v.startswith("8.") and "mariadb" not in (v + comment).lower()
