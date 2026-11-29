"""I1 (date scope) x 5.5 (namespaces): date windows on namespaced tables are read and attributed to the right namespace."""
import sqlite3

from sqlalchemy import event

from core import db_connector
from core.planning import date_scope


def _two_ns(tmp_path, same_name=True):
    main, sales = str(tmp_path / "main.db"), str(tmp_path / "sales.db")
    c = sqlite3.connect(main)
    c.executescript("CREATE TABLE orders (id INTEGER PRIMARY KEY, created_on DATE, amount REAL);" if same_name else
                    "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);")
    c.close()
    c = sqlite3.connect(sales)
    c.executescript("CREATE TABLE orders (id INTEGER PRIMARY KEY, order_date DATE, shipped_date DATE, amount REAL);")
    c.close()
    eng = db_connector.connect("sqlite", sqlite_path=main)

    @event.listens_for(eng, "connect")
    def _attach(dbapi_conn, _rec):  # noqa: ANN001
        dbapi_conn.execute(f"ATTACH DATABASE '{sales}' AS sales")
    return eng


def test_window_on_a_namespaced_table_is_read(tmp_path):
    eng = _two_ns(tmp_path, same_name=False)
    s = db_connector.introspect_schema(eng)
    dcols = date_scope.date_columns(s, {})
    assert ("sales.orders", "order_date") in dcols
    w, _ = date_scope.read_windows("SELECT SUM(amount) FROM sales.orders WHERE order_date >= '2025-01-01' AND order_date < '2025-02-01'",
                                   s, "sqlite", dcols)
    assert [x["column"] for x in w] == ["sales.orders.order_date"], w
    w, _ = date_scope.read_windows("SELECT SUM(amount) FROM sales.orders WHERE strftime('%Y-%m', order_date) = '2025-01'",
                                   s, "sqlite", dcols)
    assert [x["column"] for x in w] == ["sales.orders.order_date"], w


def test_same_table_name_in_two_namespaces_is_not_confused(tmp_path):
    eng = _two_ns(tmp_path, same_name=True)
    s = db_connector.introspect_schema(eng)
    dcols = date_scope.date_columns(s, {})
    w, _ = date_scope.read_windows("SELECT SUM(o.amount) FROM sales.orders o WHERE o.order_date LIKE '2025-01%'", s, "sqlite", dcols)
    assert [x["column"] for x in w] == ["sales.orders.order_date"], w
    w, _ = date_scope.read_windows("SELECT SUM(amount) FROM orders WHERE created_on >= '2025-01-01' AND created_on < '2025-02-01'",
                                   s, "sqlite", dcols)
    assert [x["column"] for x in w] == ["orders.created_on"], w


def test_introspection_cache_is_identical_with_namespaces(tmp_path):
    """The per-introspection sqlite_master cache (main) on attached namespaces (wt55): same SchemaInfo as the dialect's lookups."""
    import dataclasses
    eng = _two_ns(tmp_path, same_name=True)
    a, b = db_connector._introspect_schema(eng), db_connector.introspect_schema(eng)
    assert dataclasses.asdict(a) == dataclasses.asdict(b) and "sales.orders" in b.tables
