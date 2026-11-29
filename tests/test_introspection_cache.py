"""SQLite introspection: the per-introspection sqlite_master cache (core/db_connector._install_table_sql_cache) must give the SAME
SchemaInfo as SQLAlchemy's own per-table lookups. Scale evidence: internal research notes (not published)"""
import dataclasses
import os
import sqlite3

import pytest

from core import db_connector

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DBS = [os.path.join(ROOT, "sample_databases", "demo_company.db")]


def _rich(tmp_path):
    p = str(tmp_path / "rich.db")
    c = sqlite3.connect(p)
    c.executescript("""
        CREATE TABLE parent (id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, kind TEXT CHECK (kind IN ('a','b')));
        CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id) ON DELETE CASCADE,
                            code TEXT, UNIQUE (parent_id, code), CONSTRAINT pos CHECK (id > 0));
        CREATE TABLE "Mixed Case" ("Col A" TEXT, b INTEGER, PRIMARY KEY ("Col A", b));
        CREATE TABLE noro (k TEXT PRIMARY KEY, v BLOB) WITHOUT ROWID;
        CREATE VIEW v_child AS SELECT c.id, p.code FROM child c JOIN parent p ON p.id = c.parent_id;
        CREATE INDEX ix_child_code ON child(code);""")
    c.close()
    return p


def _same(a, b):
    da, db = dataclasses.asdict(a), dataclasses.asdict(b)
    assert da == db


@pytest.mark.parametrize("which", ["demo", "rich", "shop"])
def test_cached_introspection_is_identical(which, tmp_path, shop_path):
    path = {"demo": DBS[0], "shop": shop_path}.get(which) or _rich(tmp_path)
    e = db_connector.connect("sqlite", sqlite_path=path)
    try:
        plain = db_connector._introspect_schema(e)          # SQLAlchemy's own per-table lookups (no cache bound)
        cached = db_connector.introspect_schema(e)
        _same(plain, cached)
        assert cached.tables and cached.fingerprint
    finally:
        db_connector.dispose_engine(e)


def test_cache_is_scoped_to_one_introspection(tmp_path):
    p = _rich(tmp_path)
    e = db_connector.connect("sqlite", sqlite_path=p)
    try:
        db_connector.introspect_schema(e)
        assert db_connector._TABLE_SQL.get() is None          # nothing outlives the call
        c = sqlite3.connect(p)
        c.execute("ALTER TABLE parent ADD COLUMN extra TEXT")
        c.execute("CREATE TABLE later (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))")
        c.commit()
        c.close()
        s = db_connector.introspect_schema(e)                 # a fresh read: the new table and its foreign key are seen
        assert "later" in s.tables and s.tables["later"]["foreign_keys"]
        assert any(col["name"] == "extra" for col in s.tables["parent"]["columns"])
        _same(db_connector._introspect_schema(e), s)
    finally:
        db_connector.dispose_engine(e)


def test_temp_tables_follow_the_dialects_own_lookup(tmp_path):
    from sqlalchemy import event
    p = _rich(tmp_path)
    e = db_connector.connect("sqlite", sqlite_path=p)

    @event.listens_for(e, "connect")
    def _temp(dbapi_conn, _rec):  # noqa: ANN001
        dbapi_conn.execute("CREATE TEMP TABLE scratch (id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES parent(id))")
    try:
        _same(db_connector._introspect_schema(e), db_connector.introspect_schema(e))
    finally:
        db_connector.dispose_engine(e)
