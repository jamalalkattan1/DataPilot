"""Microsoft SQL Server adapter (Phase 5.6). DATAPILOT-own code; no third-party code copied.

Design notes (research: WrenAI `connector/mssql.py` and SqlSchemaBridgeMCP were read as references only):
- Connection: SQLAlchemy `mssql+pyodbc` with an explicit ODBC connection string (`odbc_connect`), so driver, encryption,
  certificate validation and authentication mode are never left to defaults. Encryption is always requested.
- Authentication: SQL login (user + password) or, only when `MSSQL_ALLOW_WINDOWS_AUTH` is on, Windows integrated security as
  the DATAPILOT process's identity.
- Read-only: SQL Server has no session-level read-only switch. The database-level guarantee is a least-privilege login, so a
  login that is sysadmin / db_owner / can write is refused at connect time unless `MSSQL_ALLOW_PRIVILEGED_LOGIN` is on. On
  top: AST validation (tsql dialect), every probe in a transaction that is always rolled back, a per-statement query timeout
  (ODBC `SQL_ATTR_QUERY_TIMEOUT` via pyodbc `Connection.timeout`) and `SET LOCK_TIMEOUT`.
- Row limits: `TOP (n)` instead of `LIMIT n` (see `limit_select`).
"""
from __future__ import annotations

from core.engines.relational import RelationalAdapter

# Fixed database roles and system schemas of every SQL Server database: not user namespaces.
SYSTEM_SCHEMAS = frozenset({
    "sys", "information_schema", "guest", "db_owner", "db_accessadmin", "db_securityadmin", "db_ddladmin",
    "db_backupoperator", "db_datareader", "db_datawriter", "db_denydatareader", "db_denydatawriter",
})


class MSSQLAdapter(RelationalAdapter):
    name = "mssql"
    sqlglot_dialect = "tsql"
    system_namespaces = SYSTEM_SCHEMAS


def odbc_value(value: str) -> str:
    """ODBC connection-string value quoting: braces around the value, a closing brace doubled (ODBC 3.x rule), so a password
    containing ';' or '}' cannot inject further keywords."""
    return "{" + str(value).replace("}", "}}") + "}"


def odbc_connection_string(host: str, port: str, database: str, username: str = "", password: str = "") -> str:
    from config import Config
    if not host:
        raise ValueError("A SQL Server host (server name) is required.")
    if not database:
        raise ValueError("A database name is required.")
    server = host if not port else f"{host},{int(port)}"
    parts = [f"DRIVER={odbc_value(Config.MSSQL_ODBC_DRIVER)}", f"SERVER={odbc_value(server)}", f"DATABASE={odbc_value(database)}",
             "Encrypt=yes", f"TrustServerCertificate={'yes' if Config.MSSQL_TRUST_SERVER_CERTIFICATE else 'no'}",
             "ApplicationIntent=ReadOnly", f"Connection Timeout={int(Config.MSSQL_LOGIN_TIMEOUT_SECONDS)}",
             "APP=DATAPILOT"]
    if username:
        parts += [f"UID={odbc_value(username)}", f"PWD={odbc_value(password or '')}"]
    elif Config.MSSQL_ALLOW_WINDOWS_AUTH:
        parts.append("Trusted_Connection=yes")
    else:
        raise ValueError("SQL Server needs a login name and password. Windows authentication is disabled "
                         "(an administrator can enable it with MSSQL_ALLOW_WINDOWS_AUTH=1).")
    return ";".join(parts) + ";"


# Read-only checks of the connected login, run once at connect time (metadata functions of the current database only).
PRIVILEGE_SQL = ("SELECT IS_SRVROLEMEMBER('sysadmin'), IS_MEMBER('db_owner'), IS_MEMBER('db_datawriter'), IS_MEMBER('db_ddladmin'), "
                 "HAS_PERMS_BY_NAME(NULL, 'DATABASE', 'INSERT'), HAS_PERMS_BY_NAME(NULL, 'DATABASE', 'CREATE TABLE'), DB_NAME()")


def privilege_findings(row) -> list[str]:
    """Human-readable reasons why a login is more than read-only (empty list = least privilege for DATAPILOT's purpose)."""
    sysadmin, owner, writer, ddl, can_insert, can_create, _db = row
    out = []
    if sysadmin == 1:
        out.append("member of the sysadmin server role")
    if owner == 1:
        out.append("member of db_owner")
    if writer == 1:
        out.append("member of db_datawriter")
    if ddl == 1:
        out.append("member of db_ddladmin")
    if can_insert == 1 and not out:
        out.append("has INSERT permission on the database")
    if can_create == 1 and not out:
        out.append("has CREATE TABLE permission")
    return out


def limit_select(sql: str, n: int) -> str:
    """`SELECT [DISTINCT] ...` -> `SELECT [DISTINCT] TOP (n) ...` for the first (outermost) SELECT of a probe statement."""
    import re
    m = re.match(r"\s*SELECT(\s+DISTINCT)?\s", sql, flags=re.IGNORECASE)
    if not m:
        raise ValueError("limit_select expects a statement that starts with SELECT")
    return sql[:m.end()] + f"TOP ({int(n)}) " + sql[m.end():]


def showplan_estimate(xml_text: str) -> tuple[float | None, int | None]:
    """(estimated subtree cost, estimated rows) of the first statement of a SHOWPLAN_XML document."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None, None
    for el in root.iter():
        if el.tag.endswith("StmtSimple"):
            cost = el.attrib.get("StatementSubTreeCost")
            rows = el.attrib.get("StatementEstRows")
            return (float(cost) if cost else None), (int(float(rows)) if rows else None)
    return None, None
