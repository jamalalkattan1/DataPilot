"""Relational engine adapters: shared base and the two engines in scope with drivers available here (SQLite, PostgreSQL).
SQL Server (5.6) and MongoDB (5.7) are added as their own modules. MySQL/MariaDB stay disabled by scope flag (ADR-017) and use
the generic relational adapter when re-enabled."""
from __future__ import annotations

from core.engines.base import EngineAdapter


class RelationalAdapter(EngineAdapter):
    kind = "relational"


class SQLiteAdapter(RelationalAdapter):
    name = "sqlite"
    sqlglot_dialect = "sqlite"
    # `main` is the default namespace; `temp` holds per-connection objects. Attached databases are the other namespaces.
    system_namespaces = frozenset({"temp"})


class PostgreSQLAdapter(RelationalAdapter):
    name = "postgresql"
    sqlglot_dialect = "postgres"
    system_namespaces = frozenset({"pg_catalog", "information_schema"})
    system_prefixes = ("pg_toast", "pg_temp")


class MySQLAdapter(RelationalAdapter):
    """MySQL / MariaDB (outside the current scope, ADR-017; used only with DATAPILOT_ENABLE_LEGACY_ENGINES=1). Declares the
    server's own catalog schemas as system namespaces, so DISCOVERY_NAMESPACES=all never discovers, profiles or indexes them
    as user data (found by CI against MySQL 8: information_schema tables were indexed and their columns satisfied the
    validator's column check). The SQL dialect stays sqlglot's default, unchanged from the generic adapter."""
    name = "mysql"
    system_namespaces = frozenset({"information_schema", "performance_schema", "mysql", "sys"})
