"""
Handles connecting to a user's database and automatically discovering its
structure: tables, columns, data types, primary keys, foreign keys, and the
relationships between tables. Nothing here is manually configured by the
user -- it is all introspected live from the database itself, per the
"Automatic Database Understanding and Schema Discovery" section of the spec.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import ipaddress
import os
import socket
import threading
import time
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.engine.reflection import ObjectKind
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

SUPPORTED_DB_TYPES = {"sqlite", "postgresql", "mssql", "mongodb", "mysql", "mariadb"}  # every engine this connector implements
# Phase 5.6 / 5.7: "mssql" = Microsoft SQL Server (core/engines/mssql.py), "mongodb" = native document engine
# (core/engines/mongodb.py; not an SQLAlchemy engine - queries are MongoDB aggregation pipelines, core/mongo_query.py).
RELATIONAL_DB_TYPES = frozenset({"sqlite", "postgresql", "mssql", "mysql", "mariadb"})
# ADR-017 / decision D2: MySQL and MariaDB are outside the current product scope. Their implementation is preserved
# (connector, introspection, read-only mode, tests) and can be re-enabled with DATAPILOT_ENABLE_LEGACY_ENGINES=1.
LEGACY_DB_TYPES = frozenset({"mysql", "mariadb"})
OUT_OF_SCOPE_MESSAGE = ("{db} is outside DATAPILOT's currently supported database scope (PostgreSQL, Microsoft SQL Server, SQLite, "
                        "MongoDB). Its implementation is preserved; an administrator can re-enable it with "
                        "DATAPILOT_ENABLE_LEGACY_ENGINES=1.")


def enabled_db_types() -> set:
    """Engine types that may be used now: everything implemented, minus out-of-scope engines unless re-enabled."""
    from config import Config
    if getattr(Config, "LEGACY_ENGINES_ENABLED", False):
        return set(SUPPORTED_DB_TYPES)
    return {t for t in SUPPORTED_DB_TYPES if t not in LEGACY_DB_TYPES}


def ensure_db_type_enabled(db_type: str) -> None:
    db_type = (db_type or "").lower().strip()
    if db_type in LEGACY_DB_TYPES and db_type not in enabled_db_types():
        raise ConnectionError(OUT_OF_SCOPE_MESSAGE.format(db={"mysql": "MySQL", "mariadb": "MariaDB"}[db_type]))


class ConnectionError(Exception):
    """Raised when a database connection cannot be established or verified."""


@dataclass
class SchemaInfo:
    dbms: str
    dialect: str
    tables: dict = field(default_factory=dict)   # table -> {columns, primary_key, foreign_keys}
    schema_text: str = ""                          # human/LLM readable DDL-like summary
    default_schema: str | None = None
    schema_names: list = field(default_factory=list)
    fingerprint: str = ""
    table_fingerprints: dict = field(default_factory=dict)
    # Set when the SchemaInfo is derived from a stored catalog version (core/catalog, Phase 5.2); None = live introspection.
    catalog_version: int | None = None
    # Engine schema-change counter read BEFORE the schema (SQLite PRAGMA schema_version); None where the engine has none.
    schema_marker: str | None = None


def build_connection_url(db_type: str, host: str = "", port: str = "",
                          database: str = "", username: str = "",
                          password: str = "", sqlite_path: str = "") -> str:
    """Builds a SQLAlchemy connection URL from the fields a user would fill
    into a "connect your database" form."""
    db_type = db_type.lower().strip()
    if db_type not in SUPPORTED_DB_TYPES:
        raise ConnectionError(f"Unsupported database type: {db_type}")
    ensure_db_type_enabled(db_type)

    if db_type == "sqlite":
        if not sqlite_path:
            raise ConnectionError("A SQLite file path is required.")
        return f"sqlite:///{sqlite_path}"

    if not database:
        raise ConnectionError("A database name is required.")

    user_enc = urllib.parse.quote_plus(username or "")
    pass_enc = urllib.parse.quote_plus(password or "")
    auth = f"{user_enc}:{pass_enc}@" if username else ""

    if db_type == "postgresql":
        port = port or "5432"
        return f"postgresql+psycopg2://{auth}{host}:{port}/{database}"

    if db_type in ("mysql", "mariadb"):
        port = port or "3306"
        return f"mysql+pymysql://{auth}{host}:{port}/{database}"

    if db_type == "mssql":
        from core.engines import mssql
        try:
            odbc = mssql.odbc_connection_string(host, port, database, username, password)
        except ValueError as exc:
            raise ConnectionError(str(exc)) from exc
        return "mssql+pyodbc:///?odbc_connect=" + urllib.parse.quote_plus(odbc)

    raise ConnectionError(f"Unsupported database type: {db_type}")


DEFAULT_HOST_DENY = "169.254.0.0/16,fe80::/10,0.0.0.0/8,100.100.100.200/32,fd00:ec2::254/128"


def _networks(spec: str) -> list:
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if part:
            try:
                out.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                log.warning("Ignoring invalid network in host policy: %s", part)
    return out


def check_host_allowed(host: str) -> None:
    """Server-side request forgery guard for user-supplied database hosts. Every address the host resolves to must be outside
    DATAPILOT_DB_HOST_DENY (default: link-local and cloud metadata ranges) and, when DATAPILOT_DB_HOST_ALLOW is set, inside it."""
    if not host:
        return
    deny = _networks(os.getenv("DATAPILOT_DB_HOST_DENY", DEFAULT_HOST_DENY))
    allow = _networks(os.getenv("DATAPILOT_DB_HOST_ALLOW", ""))
    try:
        addrs = {ipaddress.ip_address(info[4][0].split("%")[0]) for info in socket.getaddrinfo(host, None)}
    except (socket.gaierror, UnicodeError, ValueError) as exc:
        raise ConnectionError(f"Could not resolve database host '{host}'.") from exc
    for a in addrs:
        if any(a in n for n in deny if n.version == a.version):
            raise ConnectionError(f"Database host '{host}' resolves to a blocked address range.")
        if allow and not any(a in n for n in allow if n.version == a.version):
            raise ConnectionError(f"Database host '{host}' is not in the allowed address ranges.")


def connect(db_type: str, **kwargs) -> Engine:
    """Creates and verifies a SQLAlchemy engine (Step 2: Connection
    Verification -- authentication + network checks happen implicitly when
    we try to open and probe a real connection)."""
    if db_type != "sqlite":
        check_host_allowed(str(kwargs.get("host") or ""))
    if db_type == "mongodb":
        ensure_db_type_enabled(db_type)
        from core.engines import mongodb
        return mongodb.connect(**kwargs)
    url = build_connection_url(db_type, **kwargs)
    engine = None
    try:
        if db_type == "sqlite":
            path = kwargs.get("sqlite_path") or ""
            if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                with open(path, "rb") as fh:
                    if fh.read(16) != b"SQLite format 3\x00":
                        raise ConnectionError("The file is not a valid SQLite database.")
            engine = create_engine(url, poolclass=NullPool, pool_pre_ping=True)
        elif db_type == "postgresql":
            # PostgreSQL 18 verification (2026-11-12): a bounded connect time instead of libpq's unlimited default
            engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 10})
        elif db_type == "mssql":
            engine = _mssql_engine(url)
        else:
            engine = create_engine(url, pool_pre_ping=True)
        with engine.connect() as conn:
            if db_type == "sqlite":
                conn.exec_driver_sql("SELECT name FROM sqlite_master LIMIT 1")
            inspect(conn)  # forces a round trip, surfaces auth/network errors
            if db_type == "mssql":
                _check_mssql_privileges(conn)
    except ConnectionError:
        if engine is not None:
            dispose_engine(engine)
        raise
    except SQLAlchemyError as exc:
        if engine is not None:
            dispose_engine(engine)
        raise ConnectionError(f"Could not connect to the database: {exc}") from exc
    return engine


def _mssql_engine(url: str) -> Engine:
    """SQL Server engine: pyodbc is imported lazily (it is an optional driver); every new DBAPI connection gets a lock timeout."""
    try:
        import pyodbc  # noqa: F401
    except ImportError as exc:
        raise ConnectionError("SQL Server support needs the 'pyodbc' package and an ODBC driver for SQL Server.") from exc
    from sqlalchemy import event
    engine = create_engine(url, pool_pre_ping=True, use_setinputsizes=False)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        try:
            cur.execute("SET LOCK_TIMEOUT 5000")
        finally:
            cur.close()
    return engine


def _check_mssql_privileges(conn) -> None:
    """Refuses a login that can write or administer (SQL Server has no read-only session mode; least privilege is the guarantee)."""
    from config import Config
    from core.engines import mssql
    row = conn.exec_driver_sql(mssql.PRIVILEGE_SQL).fetchone()
    findings = mssql.privilege_findings(tuple(row))
    if findings and not Config.MSSQL_ALLOW_PRIVILEGED_LOGIN:
        raise ConnectionError("This SQL Server login has more than read-only rights (" + "; ".join(findings) + "). DATAPILOT needs "
                              "a least-privilege login (db_datareader). An administrator can override this with "
                              "MSSQL_ALLOW_PRIVILEGED_LOGIN=1 for a test database.")


log = logging.getLogger("datapilot.db")
_leases: dict[int, list] = {}
_lease_lock = threading.Lock()


def _dispose_now(engine: Engine) -> None:
    try:
        engine.dispose()
    except Exception as exc:  # noqa: BLE001
        log.warning("Engine disposal failed: %s", type(exc).__name__)


def acquire_engine(engine: Engine) -> None:
    with _lease_lock:
        _leases.setdefault(id(engine), [0, False])[0] += 1


def release_engine(engine: Engine) -> None:
    dispose = False
    with _lease_lock:
        rec = _leases.get(id(engine))
        if rec is not None:
            rec[0] -= 1
            if rec[0] <= 0:
                dispose = rec[1]
                del _leases[id(engine)]
    if dispose:
        _dispose_now(engine)


def dispose_engine(engine: Engine) -> bool:
    """Releases an engine's pooled connections. If an operation still holds a
    lease on it, disposal is deferred until the last lease is released."""
    with _lease_lock:
        rec = _leases.get(id(engine))
        if rec is not None and rec[0] > 0:
            rec[1] = True
            return False
    _dispose_now(engine)
    return True


@contextmanager
def engine_lease(engine: Engine):
    acquire_engine(engine)
    try:
        yield engine
    finally:
        release_engine(engine)


def active_leases() -> int:
    with _lease_lock:
        return sum(rec[0] for rec in _leases.values())


def _safe(fn, default):
    try:
        return fn()
    except (SQLAlchemyError, NotImplementedError, AttributeError):
        return default


def _type_str(col_type) -> str:
    try:
        return str(col_type)
    except Exception:  # noqa: BLE001
        return type(col_type).__name__


def _multi(inspector, multi_name: str, single_name: str, names: list, default, **kwargs) -> dict:
    out: dict = {}
    fn = getattr(inspector, multi_name, None)
    if fn is not None:
        try:
            for (_schema, tname), value in fn(**kwargs).items():
                out[tname] = value
            return out
        except (SQLAlchemyError, NotImplementedError):
            out = {}
    single = getattr(inspector, single_name)
    skw = {"schema": kwargs["schema"]} if kwargs.get("schema") else {}
    for name in names:
        try:
            out[name] = single(name, **skw)
        except (SQLAlchemyError, NotImplementedError):
            out[name] = default
    return out


def table_fingerprint(info: dict) -> str:
    canonical = {
        "kind": info.get("kind", "table"),
        "comment": info.get("comment"),
        "columns": [[c["name"], c["type"], c["nullable"], c["primary_key"], c.get("comment")]
                    for c in info["columns"]],
        "pk": info.get("primary_key", []),
        "fks": sorted([fk["column"], fk["ref_table"], fk["ref_column"]] for fk in info.get("foreign_keys", [])),
        "uniques": sorted(sorted(u["columns"]) for u in info.get("unique_constraints", [])),
        "checks": sorted(str(c.get("sqltext")) for c in info.get("check_constraints", [])),
        "indexes": sorted([i["name"] or "", sorted(i["columns"]), bool(i["unique"])] for i in info.get("indexes", [])),
        "definition": info.get("definition"),
    }
    blob = json.dumps(canonical, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


# SQLite reflection cost (measured 2026-11-13): SQLAlchemy's SQLite dialect reads each table's CREATE statement with a separate
# `SELECT sql FROM sqlite_master WHERE name = ?` (no index on sqlite_master: a scan of every object) for its foreign-key, unique,
# check and primary-key reflection, so introspection grew as tables^2 (65 s at 10,000 tables, 962 s at 25,000). During one
# introspection those lookups are answered from ONE read of sqlite_master (per schema); a name not found there falls back to the
# dialect's own method, so its semantics (temp tables, views, NoSuchTableError) are unchanged.
_TABLE_SQL: contextvars.ContextVar = contextvars.ContextVar("datapilot_sqlite_table_sql", default=None)


def _install_table_sql_cache(engine) -> None:
    d = getattr(engine, "dialect", None)
    if getattr(d, "name", "") != "sqlite" or getattr(d, "_datapilot_table_sql", False):
        return
    original = d._get_table_sql

    def cached(connection, table_name, schema=None, **kw):
        cache = _TABLE_SQL.get()
        if cache is not None:
            key = schema or ""
            if key not in cache:
                cache[key] = _read_table_sql(connection, d, schema)
            value = cache[key].get(table_name)
            if value is not None:
                return value
        return original(connection, table_name, schema=schema, **kw)
    d._get_table_sql = cached
    d._datapilot_table_sql = True


def _read_table_sql(connection, dialect, schema) -> dict:
    """name -> CREATE sql of every table and view, in the order the dialect's own lookup would find them."""
    prefix = (dialect.identifier_preparer.quote_identifier(schema) + ".") if schema else ""
    try:
        rows = connection.exec_driver_sql(f"SELECT name, sql FROM (SELECT * FROM {prefix}sqlite_master UNION ALL "
                                          f"SELECT * FROM {prefix}sqlite_temp_master) WHERE type in ('table', 'view')").fetchall()
    except SQLAlchemyError:
        try:
            rows = connection.exec_driver_sql(f"SELECT name, sql FROM {prefix}sqlite_master WHERE type in ('table', 'view')").fetchall()
        except SQLAlchemyError:
            return {}
    out: dict = {}
    for name, sql in rows:
        if sql is not None:
            out.setdefault(name, sql)   # the first match wins, as in the dialect's scalar() lookup
    return out


def introspect_schema(engine: Engine) -> SchemaInfo:
    """Step 4: Automatic Database Understanding and Schema Discovery (see _introspect_schema). On SQLite the per-table
    sqlite_master lookups of SQLAlchemy's reflection are served from one read for the duration of this call."""
    if getattr(getattr(engine, "dialect", None), "name", "") != "sqlite":
        return _introspect_schema(engine)
    _install_table_sql_cache(engine)
    token = _TABLE_SQL.set({})
    try:
        return _introspect_schema(engine)
    finally:
        _TABLE_SQL.reset(token)


def _introspect_schema(engine: Engine) -> SchemaInfo:
    """Step 4: Automatic Database Understanding and Schema Discovery.

    Extracts tables, columns, data types, primary keys, foreign keys and
    builds both a structured dict (used for validation) and a compact
    DDL-like text block (fed to the LLM as schema context).

    Namespaces (Phase 5.5, P-46): the default schema is reflected exactly as before (unqualified table keys, `schema` None);
    every other non-system namespace the engine adapter lists (core/engines) is reflected too, with keys `<namespace>.<table>`
    and `schema` set. A single-schema database therefore yields the same SchemaInfo (and fingerprints) as before."""
    from core import engines
    if is_document_engine(engine):
        from core.engines import mongodb
        return mongodb.introspect(engine)
    marker = schema_marker(engine)  # read first: a change during introspection then shows as a mismatch, never as fresh
    inspector = inspect(engine)
    dialect = engine.dialect.name  # e.g. 'sqlite', 'postgresql', 'mysql'
    tables: dict = {}
    ddl_lines: list[str] = []
    default_ns = _safe(lambda: inspector.default_schema_name, None)
    schema_names = _safe(inspector.get_schema_names, [])
    _reflect_namespace(inspector, None, default_ns, tables, ddl_lines)
    for ns in engines.get_adapter(dialect).extra_namespaces(schema_names, default_ns):
        _reflect_namespace(inspector, ns, default_ns, tables, ddl_lines)

    _remember_namespaced(engine, tables)
    table_fps = {name: table_fingerprint(info) for name, info in tables.items()}
    overall = hashlib.sha256(json.dumps(sorted(table_fps.items())).encode("utf-8")).hexdigest()[:32]

    schema_text = "\n".join(ddl_lines) if ddl_lines else "(no tables found)"
    return SchemaInfo(
        dbms=dialect, dialect=dialect, tables=tables, schema_text=schema_text,
        default_schema=default_ns,
        schema_names=schema_names,
        fingerprint=overall, table_fingerprints=table_fps, schema_marker=marker,
    )


def qualified_key(ns: str | None, name: str) -> str:
    """SchemaInfo key of a table: bare name in the default namespace, `<namespace>.<name>` elsewhere."""
    return f"{ns}.{name}" if ns else name


def _reflect_namespace(inspector, ns: str | None, default_ns: str | None, tables: dict, ddl_lines: list) -> None:
    """`ns` None = the default namespace, reflected with exactly the calls used before Phase 5.5."""
    kw = {"schema": ns} if ns else {}
    table_names = _safe(lambda: inspector.get_table_names(**kw), []) if ns else inspector.get_table_names()
    view_names = [v for v in _safe(lambda: inspector.get_view_names(**kw), []) if v not in table_names]
    all_names = table_names + view_names

    columns_all = _multi(inspector, "get_multi_columns", "get_columns", all_names, [], kind=ObjectKind.ANY, **kw)
    pks_all = _multi(inspector, "get_multi_pk_constraint", "get_pk_constraint", table_names, {}, **kw)
    fks_all = _multi(inspector, "get_multi_foreign_keys", "get_foreign_keys", table_names, [], **kw)
    uniques_all = _multi(inspector, "get_multi_unique_constraints", "get_unique_constraints", table_names, [], **kw)
    checks_all = _multi(inspector, "get_multi_check_constraints", "get_check_constraints", table_names, [], **kw)
    indexes_all = _multi(inspector, "get_multi_indexes", "get_indexes", table_names, [], **kw)
    comments_all = _multi(inspector, "get_multi_table_comment", "get_table_comment", table_names, {}, **kw)

    for table in all_names:
        key = qualified_key(ns, table)
        is_view = table in view_names
        columns = columns_all.get(table, [])
        pk = (pks_all.get(table) or {}).get("constrained_columns", []) or []
        fks_raw = fks_all.get(table, []) or []

        foreign_keys = []
        for fk in fks_raw:
            ref_ns = fk.get("referred_schema") or ns
            ref_ns = None if (ref_ns is None or ref_ns == default_ns) else ref_ns
            for local_col, remote_col in zip(fk.get("constrained_columns", []),
                                              fk.get("referred_columns", [])):
                foreign_keys.append({
                    "column": local_col,
                    "ref_table": qualified_key(ref_ns, fk.get("referred_table")) if ns else fk.get("referred_table"),
                    "ref_column": remote_col,
                    "constraint": fk.get("name"),
                })

        col_defs = []
        for col in columns:
            default = col.get("default")
            cdef = {
                "name": col["name"],
                "type": _type_str(col["type"]),
                "nullable": col.get("nullable", True),
                "primary_key": col["name"] in pk,
                "comment": col.get("comment"),
                "default": str(default)[:200] if default is not None else None,
            }
            # P-47: generated / identity columns (recorded only when the engine reports them)
            if col.get("computed"):
                cdef["computed"] = {"sqltext": str(col["computed"].get("sqltext"))[:300],
                                    "persisted": col["computed"].get("persisted")}
            if col.get("identity"):
                cdef["identity"] = True
            col_defs.append(cdef)

        info = {
            "kind": "view" if is_view else "table",
            "schema": ns,
            "comment": (comments_all.get(table) or {}).get("text"),
            "columns": col_defs,
            "primary_key": pk,
            "foreign_keys": foreign_keys,
            "unique_constraints": [
                {"name": u.get("name"), "columns": list(u.get("column_names") or [])}
                for u in (uniques_all.get(table) or [])
            ],
            "check_constraints": [
                {"name": c.get("name"), "sqltext": str(c.get("sqltext"))[:300]}
                for c in (checks_all.get(table) or [])
            ],
            "indexes": [
                {"name": i.get("name"), "columns": [c for c in (i.get("column_names") or []) if c],
                 "unique": bool(i.get("unique"))}
                for i in (indexes_all.get(table) or [])
            ],
            "row_count": None,
            "row_count_exact": None,
        }
        if is_view:
            definition = _safe(lambda t=table: inspector.get_view_definition(t, **kw), None)
            info["definition"] = definition[:4000] if definition else None
        tables[key] = info

        # Build a CREATE TABLE-ish block the LLM can read at a glance.
        col_text = ", ".join(
            f'{c["name"]} {c["type"]}' + (" PRIMARY KEY" if c["primary_key"] else "")
            for c in col_defs
        )
        line = f"{'VIEW' if is_view else 'TABLE'} {key} ({col_text})"
        if foreign_keys:
            fk_text = "; ".join(
                f'{fk["column"]} -> {fk["ref_table"]}.{fk["ref_column"]}' for fk in foreign_keys
            )
            line += f"  -- foreign keys: {fk_text}"
        ddl_lines.append(line)


def schema_marker(engine: Engine) -> str | None:
    """The engine's own schema-change counter (SQLite: PRAGMA schema_version, incremented by every schema change), read on a
    read-only, time-limited connection. None for engines without one here, or when it cannot be read. Never raises."""
    if engine.dialect.name != "sqlite":
        return None
    try:
        with read_only_connection(engine, 5) as conn:
            v = conn.exec_driver_sql("PRAGMA schema_version").scalar()
        return f"sqlite:{v}"
    except Exception:  # noqa: BLE001
        return None


def as_text(sql: str):
    return text(sql.replace(":", "\\:"))


# Phase 5.5: tables outside the default namespace have SchemaInfo keys "<ns>.<table>". Introspection records them per engine so
# that every internal probe that quotes a table key (profiler, relationships, value linking, row counts) addresses
# "<ns>"."<table>" instead of one identifier "<ns>.<table>" - without changing any call site.
import weakref as _weakref  # noqa: E402

_NS_KEYS: "_weakref.WeakKeyDictionary" = _weakref.WeakKeyDictionary()


def _remember_namespaced(engine: Engine, tables: dict) -> None:
    keys = {k: (info["schema"], k[len(info["schema"]) + 1:]) for k, info in tables.items()
            if info.get("schema") and k.startswith(info["schema"] + ".")}
    try:
        if keys:
            _NS_KEYS[engine] = keys
        else:
            _NS_KEYS.pop(engine, None)
    except TypeError:  # an engine-like object that cannot be weak-referenced (tests); nothing to remember
        pass


def quote_ident(engine: Engine, name: str) -> str:
    prep = engine.dialect.identifier_preparer
    try:
        pair = _NS_KEYS.get(engine, {}).get(name)
    except TypeError:
        pair = None
    if pair:
        return prep.quote(pair[0]) + "." + prep.quote(pair[1])
    return prep.quote(name)


def is_document_engine(engine) -> bool:
    """True for the native MongoDB engine (core/engines/mongodb.py), which is not an SQLAlchemy engine."""
    return getattr(engine, "kind", None) == "document"


def limit_select(engine, sql: str, n: int) -> str:
    """Row-limited form of a probe SELECT in the engine's own dialect: `... LIMIT n` (SQLite, PostgreSQL, MySQL - byte-identical
    to the statements used before 5.6) or `SELECT TOP (n) ...` (SQL Server, which has no LIMIT)."""
    name = engine if isinstance(engine, str) else getattr(getattr(engine, "dialect", None), "name", "")
    if name == "mssql":
        from core.engines import mssql
        return mssql.limit_select(sql, n)
    return f"{sql} LIMIT {int(n)}"


@contextmanager
def read_only_connection(engine: Engine, timeout_seconds: int = 15):
    """Opens a connection that is forced read-only and time-limited at the
    database level, independent of any SQL-text validation. Every setting is
    reverted before the connection returns to the pool."""
    dialect = engine.dialect.name
    conn = engine.connect()
    cleanup = []
    try:
        if dialect == "sqlite":
            raw = conn.connection.driver_connection
            conn.exec_driver_sql("PRAGMA query_only = ON")
            deadline = time.monotonic() + timeout_seconds
            raw.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
            cleanup.append(lambda: raw.set_progress_handler(None, 0))
            cleanup.append(lambda: conn.exec_driver_sql("PRAGMA query_only = OFF"))
        elif dialect == "postgresql":
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            conn.exec_driver_sql(f"SET LOCAL statement_timeout = {int(timeout_seconds * 1000)}")
        elif dialect == "mssql":
            # no session read-only mode exists: the login is checked for least privilege at connect time (_check_mssql_privileges),
            # the transaction is always rolled back below, and every statement gets the ODBC query timeout.
            raw = conn.connection.driver_connection
            old_timeout = getattr(raw, "timeout", 0)
            raw.timeout = max(1, int(timeout_seconds))
            cleanup.append(lambda: setattr(raw, "timeout", old_timeout))
        elif dialect in ("mysql", "mariadb"):
            conn.exec_driver_sql("SET SESSION TRANSACTION READ ONLY")
            cleanup.append(lambda: conn.exec_driver_sql("SET SESSION TRANSACTION READ WRITE"))
            try:
                conn.exec_driver_sql(f"SET SESSION max_execution_time = {int(timeout_seconds * 1000)}")
                cleanup.append(lambda: conn.exec_driver_sql("SET SESSION max_execution_time = 0"))
            except SQLAlchemyError:
                try:
                    conn.exec_driver_sql(f"SET SESSION max_statement_time = {int(timeout_seconds)}")
                    cleanup.append(lambda: conn.exec_driver_sql("SET SESSION max_statement_time = 0"))
                except SQLAlchemyError:
                    pass
        yield conn
    finally:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        for undo in reversed(cleanup):
            try:
                undo()
            except Exception:  # noqa: BLE001
                pass
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


def fetch_row_counts(engine: Engine, schema: SchemaInfo, timeout_seconds: int = 10) -> dict:
    """Row counts per table: exact COUNT(*) on SQLite, catalog estimates on
    PostgreSQL/MySQL (exact count as a bounded fallback when the estimate is
    unavailable). Returns {table: (count, is_exact)}; failures are skipped."""
    if is_document_engine(engine):
        from core.engines import mongodb
        return mongodb.row_counts(engine, schema)
    dialect = engine.dialect.name
    names = [t for t, info in schema.tables.items() if info.get("kind") == "table"]
    counts: dict = {}
    estimates: dict = {}
    try:
        with read_only_connection(engine, timeout_seconds) as conn:
            if dialect == "postgresql":
                # every namespace (5.5): keys are bare in the current schema and "<ns>.<table>" elsewhere, as in SchemaInfo
                rows = conn.exec_driver_sql(
                    "SELECT CASE WHEN n.nspname = current_schema() THEN c.relname ELSE n.nspname || '.' || c.relname END, "
                    "c.reltuples::bigint FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
                    "AND left(n.nspname, 8) <> 'pg_toast' AND left(n.nspname, 7) <> 'pg_temp'").fetchall()  # no '%': psycopg2 paramstyle
                estimates = {r[0]: int(r[1]) for r in rows if r[1] is not None and int(r[1]) >= 0}
            elif dialect == "mssql":
                # catalog row counts (sys.partitions, heap or clustered index); keys as in SchemaInfo (bare in the default schema)
                rows = conn.exec_driver_sql(
                    "SELECT CASE WHEN s.name = SCHEMA_NAME() THEN t.name ELSE s.name + '.' + t.name END, SUM(p.rows) "
                    "FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id "
                    "JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1) "
                    "WHERE t.is_ms_shipped = 0 GROUP BY s.name, t.name").fetchall()
                estimates = {r[0]: int(r[1]) for r in rows if r[1] is not None}
            elif dialect in ("mysql", "mariadb"):
                rows = conn.exec_driver_sql(
                    "SELECT table_name, table_rows FROM information_schema.tables "
                    "WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE'").fetchall()
                estimates = {r[0]: int(r[1]) for r in rows if r[1] is not None}
    except SQLAlchemyError:
        estimates = {}

    if dialect == "sqlite":
        # One read-only connection for every table, each COUNT with its own deadline. A new SQLite connection re-reads the whole
        # schema, so one connection per table made this O(tables^2): 761 s at 10,000 tables (measured 2026-11-13).
        try:
            with read_only_connection(engine, timeout_seconds) as conn:
                raw = conn.connection.driver_connection
                for name in names:
                    deadline = time.monotonic() + timeout_seconds
                    raw.set_progress_handler(lambda d=deadline: 1 if time.monotonic() > d else 0, 10000)
                    try:
                        value = conn.execute(as_text(f"SELECT COUNT(*) FROM {quote_ident(engine, name)}")).scalar()
                        counts[name] = (int(value), True)
                    except SQLAlchemyError:
                        try:
                            conn.rollback()
                        except SQLAlchemyError:
                            pass
                        continue
            return counts
        except SQLAlchemyError:
            pass   # the connection itself failed: per-table fallback below
    for name in names:
        if name in estimates and dialect != "sqlite":
            counts[name] = (estimates[name], False)
            continue
        try:
            with read_only_connection(engine, timeout_seconds) as conn:
                value = conn.execute(as_text(f"SELECT COUNT(*) FROM {quote_ident(engine, name)}")).scalar()
            counts[name] = (int(value), True)
        except SQLAlchemyError:
            continue
    return counts


def all_known_identifiers(schema: SchemaInfo) -> set[str]:
    """Every table and column name the AI is allowed to reference. Used by
    the SQL validator to catch hallucinated table/column names."""
    ids = set()
    for table, info in schema.tables.items():
        ids.add(table.lower())
        for col in info["columns"]:
            ids.add(col["name"].lower())
    return ids
