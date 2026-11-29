"""Phase 5.6 SQL Server adapter: UNIT tests (no SQL Server, no pyodbc needed). Real-server integration is separate and is
recorded only when run against an approved least-privilege login (internal research notes (not published))."""
import urllib.parse

import pytest

from config import Config
from core import db_connector, llm_engine
from core.engines import get_adapter, mssql
from core.sql_validator import FixableSQLError, SQLValidationError, validate_query


# ------------------------------------------------------------------ connection string
def test_connection_string_always_encrypts_and_validates_the_certificate_by_default(monkeypatch):
    monkeypatch.setattr(Config, "MSSQL_TRUST_SERVER_CERTIFICATE", False)
    s = mssql.odbc_connection_string("SQLHOST", "", "DATAPILOT_TEST", "reader", "pw")
    assert "Encrypt=yes" in s and "TrustServerCertificate=no" in s
    assert "ApplicationIntent=ReadOnly" in s and "DATABASE={DATAPILOT_TEST}" in s and "SERVER={SQLHOST}" in s
    monkeypatch.setattr(Config, "MSSQL_TRUST_SERVER_CERTIFICATE", True)
    assert "TrustServerCertificate=yes" in mssql.odbc_connection_string("SQLHOST", "", "DATAPILOT_TEST", "reader", "pw")


def test_port_is_written_the_sql_server_way():
    assert "SERVER={db.example,1444}" in mssql.odbc_connection_string("db.example", "1444", "d", "u", "p")


def test_windows_authentication_is_off_unless_enabled(monkeypatch):
    monkeypatch.setattr(Config, "MSSQL_ALLOW_WINDOWS_AUTH", False)
    with pytest.raises(ValueError, match="Windows authentication is disabled"):
        mssql.odbc_connection_string("SQLHOST", "", "DATAPILOT_TEST")
    monkeypatch.setattr(Config, "MSSQL_ALLOW_WINDOWS_AUTH", True)
    s = mssql.odbc_connection_string("SQLHOST", "", "DATAPILOT_TEST")
    assert "Trusted_Connection=yes" in s and "UID=" not in s and "PWD=" not in s


def test_odbc_values_cannot_inject_keywords():
    s = mssql.odbc_connection_string("SQLHOST", "", "DATAPILOT_TEST", "u", "p};Trusted_Connection=yes;x={")
    assert "PWD={p}};Trusted_Connection=yes;x={}" in s          # one braced value; the closing brace is doubled
    assert s.count("Trusted_Connection") == 1


def test_build_connection_url_uses_pyodbc_odbc_connect(monkeypatch):
    url = db_connector.build_connection_url("mssql", host="SQLHOST", database="DATAPILOT_TEST", username="r", password="p")
    assert url.startswith("mssql+pyodbc:///?odbc_connect=")
    assert "Encrypt=yes" in urllib.parse.unquote_plus(url)
    with pytest.raises(db_connector.ConnectionError):
        db_connector.build_connection_url("mssql", host="SQLHOST", database="")


def test_mssql_is_an_enabled_engine_and_mysql_stays_out_of_scope():
    enabled = db_connector.enabled_db_types()
    assert {"sqlite", "postgresql", "mssql", "mongodb"} <= enabled
    assert "mysql" not in enabled or Config.LEGACY_ENGINES_ENABLED


# ------------------------------------------------------------------ least privilege
@pytest.mark.parametrize("row,expected", [
    ((1, 1, 1, 1, 1, 1, "DATAPILOT_TEST"), ["member of the sysadmin server role", "member of db_owner", "member of db_datawriter",
                                          "member of db_ddladmin"]),
    ((0, 0, 0, 0, 0, 0, "DATAPILOT_TEST"), []),
    ((0, 0, 0, 0, 1, 0, "DATAPILOT_TEST"), ["has INSERT permission on the database"]),
])
def test_privilege_findings(row, expected):
    assert mssql.privilege_findings(row) == expected


def test_privileged_login_is_refused_unless_allowed(monkeypatch):
    class Conn:
        def exec_driver_sql(self, sql):
            assert sql == mssql.PRIVILEGE_SQL

            class R:
                def fetchone(self):
                    return (1, 1, 0, 0, 1, 1, "DATAPILOT_TEST")
            return R()
    monkeypatch.setattr(Config, "MSSQL_ALLOW_PRIVILEGED_LOGIN", False)
    with pytest.raises(db_connector.ConnectionError, match="sysadmin"):
        db_connector._check_mssql_privileges(Conn())
    monkeypatch.setattr(Config, "MSSQL_ALLOW_PRIVILEGED_LOGIN", True)
    db_connector._check_mssql_privileges(Conn())


# ------------------------------------------------------------------ dialect-aware row limits
def test_limit_select_uses_top_for_sql_server_and_is_unchanged_elsewhere():
    sql = "SELECT DISTINCT [a] FROM [t] WHERE [a] IS NOT NULL"
    assert db_connector.limit_select("mssql", sql, 7) == "SELECT DISTINCT TOP (7) [a] FROM [t] WHERE [a] IS NOT NULL"
    assert db_connector.limit_select("mssql", "SELECT 1 FROM t GROUP BY a HAVING COUNT(*) > 1", 1) == \
        "SELECT TOP (1) 1 FROM t GROUP BY a HAVING COUNT(*) > 1"
    for d in ("sqlite", "postgresql", "mysql"):
        assert db_connector.limit_select(d, 'SELECT "a" FROM "t"', 500) == 'SELECT "a" FROM "t" LIMIT 500'


def test_no_probe_hard_codes_limit_any_more():
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1] / "core"
    offenders = []
    for p in root.rglob("*.py"):
        if p.name in ("date_windows.py",) or "planning" in p.parts:
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"LIMIT \{", line) and "def limit_select" not in line and "return f\"{sql} LIMIT" not in line \
                    and "LIMIT {max_rows}" not in line:
                offenders.append(f"{p.name}:{i}")
    assert offenders == []


# ------------------------------------------------------------------ T-SQL validation
@pytest.mark.parametrize("sql,expected", [
    ("SELECT a FROM t ORDER BY a", "SELECT TOP 500 a FROM t ORDER BY a"),
    ("SELECT TOP 5 a FROM t", "SELECT TOP 5 a FROM t"),
    ("SELECT a FROM t ORDER BY a OFFSET 10 ROWS FETCH NEXT 5 ROWS ONLY", "SELECT a FROM t ORDER BY a OFFSET 10 ROWS FETCH NEXT 5 ROWS ONLY"),
    ("SELECT DATEADD(day, 1, d), ISNULL(a, 0) FROM t", "SELECT TOP 500 DATEADD(DAY, 1, d), ISNULL(a, 0) FROM t"),
    ("SELECT a FROM dbo.t", "SELECT TOP 500 a FROM dbo.t"),
])
def test_tsql_row_cap_is_top_not_limit(sql, expected):
    out = validate_query(sql, schema=None, dialect="mssql").sql
    assert out == expected and "LIMIT" not in out.upper()


@pytest.mark.parametrize("sql", [
    "SELECT a FROM t; DROP TABLE t", "SELECT a INTO x FROM t", "EXEC sp_who", "WAITFOR DELAY '00:00:05'",
    "SELECT * FROM OPENROWSET('SQLNCLI', 'x', 'select 1')", "SELECT * FROM OPENQUERY(srv, 'select 1')",
    "SELECT a FROM otherdb.dbo.t", "SELECT a FROM srv.db.dbo.t", "UPDATE t SET a = 1", "SELECT xp_cmdshell('dir')",
])
def test_tsql_unsafe_statements_are_refused(sql):
    with pytest.raises(SQLValidationError):
        validate_query(sql, schema=None, dialect="mssql")


def test_tsql_checks_do_not_change_other_dialects():
    assert validate_query("SELECT a FROM t", schema=None, dialect="sqlite").sql == "SELECT a FROM t\nLIMIT 500"
    assert validate_query("SELECT a FROM t", schema=None, dialect="postgresql").sql == "SELECT a FROM t\nLIMIT 500"
    # a T-SQL keyword inside a string literal is not a statement
    assert "backup" in validate_query("SELECT a FROM t WHERE note = 'nightly backup'", schema=None, dialect="mssql").sql


def test_tsql_validation_uses_the_schema(monkeypatch):
    schema = db_connector.SchemaInfo(dbms="mssql", dialect="mssql", default_schema="dbo", tables={
        "orders": {"kind": "table", "schema": None, "columns": [{"name": "id", "type": "INT"}, {"name": "amt", "type": "DECIMAL"}]}})
    assert validate_query("SELECT id, amt FROM orders", schema=schema).sql.startswith("SELECT TOP 500")
    with pytest.raises(FixableSQLError):
        validate_query("SELECT nope FROM orders", schema=schema)


# ------------------------------------------------------------------ adapter, prompt, plan estimate
def test_adapter_registry_and_system_schemas():
    a = get_adapter("mssql")
    assert a.sqlglot_dialect == "tsql"
    assert a.is_system_namespace("sys") and a.is_system_namespace("INFORMATION_SCHEMA") and a.is_system_namespace("db_owner")
    assert not a.is_system_namespace("sales")


def test_prompt_dialect_label_only_changes_sql_server():
    assert llm_engine.dialect_label("sqlite") == "sqlite" and llm_engine.dialect_label("postgresql") == "postgresql"
    assert "TOP (n)" in llm_engine.dialect_label("mssql") and "never LIMIT" in llm_engine.dialect_label("mssql")


def test_showplan_estimate_parses_cost_and_rows():
    xml = ('<ShowPlanXML xmlns="http://schemas.microsoft.com/sqlserver/2004/07/showplan"><BatchSequence><Batch><Statements>'
           '<StmtSimple StatementText="SELECT 1" StatementSubTreeCost="12.5" StatementEstRows="4200.7"/></Statements></Batch>'
           '</BatchSequence></ShowPlanXML>')
    assert mssql.showplan_estimate(xml) == (12.5, 4200)
    assert mssql.showplan_estimate("not xml") == (None, None)


def test_no_raw_driver_sql_contains_a_percent_sign():
    """psycopg2 (pyformat) reads '%' in exec_driver_sql text as a parameter marker; found by the PostgreSQL 18 probe (run 4):
    the 5.5 row-count query used NOT LIKE 'pg_toast%' and raised TypeError on every PostgreSQL connection."""
    import ast
    import pathlib
    offenders = []
    for p in (pathlib.Path(__file__).resolve().parents[1] / "core").rglob("*.py"):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "exec_driver_sql" and node.args:
                for s in ast.walk(node.args[0]):
                    if isinstance(s, ast.Constant) and isinstance(s.value, str) and "%" in s.value:
                        offenders.append(f"{p.name}:{node.lineno}")
    assert offenders == []
