"""MySQL / MariaDB system schemas are never discovered as user data (no server needed). CI found that, with
DISCOVERY_NAMESPACES=all, MySQL 8's information_schema was indexed and its columns satisfied the validator's column check."""
from core.engines import get_adapter


def test_mysql_and_mariadb_declare_their_system_schemas():
    for dialect in ("mysql", "mariadb", "MySQL"):
        a = get_adapter(dialect)
        for ns in ("information_schema", "INFORMATION_SCHEMA", "performance_schema", "mysql", "sys"):
            assert a.is_system_namespace(ns), (dialect, ns)
        assert not a.is_system_namespace("shop")


def test_system_schemas_are_not_discovered(monkeypatch):
    from config import Config
    monkeypatch.setattr(Config, "DISCOVERY_NAMESPACES", "all", raising=False)
    names = ["dp_test", "information_schema", "performance_schema", "mysql", "sys", "sales"]
    assert get_adapter("mysql").extra_namespaces(names, "dp_test") == ["sales"]
