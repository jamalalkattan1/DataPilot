"""Engine adapter registry (Phase 5.5). `get_adapter(dialect)` returns the adapter for an SQLAlchemy dialect name."""
from core.engines.base import EngineAdapter
from core.engines.mssql import MSSQLAdapter
from core.engines.relational import MySQLAdapter, PostgreSQLAdapter, RelationalAdapter, SQLiteAdapter

_ADAPTERS = {"sqlite": SQLiteAdapter(), "postgresql": PostgreSQLAdapter(), "mssql": MSSQLAdapter(),
             "mysql": MySQLAdapter(), "mariadb": MySQLAdapter()}
_GENERIC = RelationalAdapter()


class MongoDBAdapter(EngineAdapter):
    """Document engine (5.7): catalog and queries in core/engines/mongodb.py and core/mongo_query.py."""
    name = "mongodb"
    kind = "document"
    sqlglot_dialect = None


_ADAPTERS["mongodb"] = MongoDBAdapter()


def register(adapter: EngineAdapter) -> None:
    _ADAPTERS[adapter.name] = adapter


def get_adapter(dialect: str) -> EngineAdapter:
    return _ADAPTERS.get((dialect or "").lower(), _GENERIC)


__all__ = ["EngineAdapter", "get_adapter", "register"]
