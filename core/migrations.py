"""Versioned schema migrations for DataPilot's own application database.

`Base.metadata.create_all` creates missing tables; columns added after a database was first created are added here, each
migration exactly once, recorded in `schema_migrations`. Applying migrations to an older database keeps its data."""
from __future__ import annotations

from sqlalchemy import inspect, text

MIGRATIONS = [
    (1, "baseline", []),
    (2, "tenancy columns on users and connections", [
        ("app_users", "tenant_id", "INTEGER"), ("app_users", "is_active", "BOOLEAN DEFAULT 1"),
        ("saved_connections", "tenant_id", "INTEGER"), ("saved_connections", "visibility", "VARCHAR(20) DEFAULT 'private'"),
    ]),
    (3, "server-side session epoch for revocation", [("app_users", "session_epoch", "INTEGER DEFAULT 0")]),
    (4, "MFA and SSO identity columns", [("app_users", "mfa_enabled", "BOOLEAN DEFAULT 0"), ("app_users", "mfa_secret", "TEXT"),
                                         ("app_users", "mfa_pending_secret", "TEXT"), ("app_users", "mfa_recovery", "TEXT"),
                                         ("app_users", "mfa_last_step", "INTEGER"), ("app_users", "sso_issuer", "VARCHAR(300)"),
                                         ("app_users", "sso_subject", "VARCHAR(300)")]),
    (5, "database access levels on connection grants", [("connection_grants", "access", "VARCHAR(20) DEFAULT 'query'"),
                                                        ("connection_grants", "granted_by", "INTEGER"),
                                                        ("connection_grants", "granted_at", "DATETIME")]),
    # 2026-11-22, the owner's definition of the levels: View = use the database (overview, chat, dashboards); Query = View plus
    # managing the connection and its sharing. Before: view (overview only) / query (use) / manage. Every grant keeps at least
    # the use it had: view and query become View, manage becomes Query.
    (6, "access levels redefined: view = use, query = use + manage", [
        ("__sql__", "UPDATE connection_grants SET access = CASE WHEN access = 'manage' THEN 'query' ELSE 'view' END"),
    ]),
]


def apply(engine, base) -> list[int]:
    base.metadata.create_all(engine)
    applied_now = []
    with engine.begin() as con:
        con.execute(text("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT DEFAULT CURRENT_TIMESTAMP)"))
        done = {r[0] for r in con.execute(text("SELECT version FROM schema_migrations"))}
        insp = inspect(con)
        for version, name, columns in MIGRATIONS:
            if version in done:
                continue
            for entry in columns:
                if entry[0] == "__sql__":          # a data migration (one statement)
                    con.execute(text(entry[1]))
                    continue
                table, column, ddl = entry
                if table in insp.get_table_names() and column not in {c["name"] for c in insp.get_columns(table)}:
                    con.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
            con.execute(text("INSERT INTO schema_migrations (version, name) VALUES (:v, :n)"), {"v": version, "n": name})
            applied_now.append(version)
    return applied_now


def current_version(engine) -> int:
    with engine.connect() as con:
        try:
            return con.execute(text("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")).scalar() or 0
        except Exception:  # noqa: BLE001
            return 0
