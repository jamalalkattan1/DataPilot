"""Database server connections that die under DataPilot (server restart, idle timeout, a DBA killing sessions) must not break the
user's session: the next query either succeeds on a fresh connection (pre-ping) or fails with a clean message, and the one after
succeeds. Runs against the local PostgreSQL / MariaDB / MySQL 8 test servers; skipped when they are not running."""
import pytest

from core import db_connector, query_executor
from tests.test_multi_engine import mysql8_engine, mysql_engine, pg_engine


def _kill_other_sessions(admin, kind):
    with admin.connect() as c:
        if kind == "postgresql":
            c.exec_driver_sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = current_user AND pid <> pg_backend_pid()")
        else:
            me = c.exec_driver_sql("SELECT CONNECTION_ID()").scalar()
            for (pid, user) in c.exec_driver_sql("SELECT ID, USER FROM information_schema.PROCESSLIST").fetchall():
                if pid != me and user == c.exec_driver_sql("SELECT SUBSTRING_INDEX(CURRENT_USER(), '@', 1)").scalar():
                    try:
                        c.exec_driver_sql(f"KILL {int(pid)}")
                    except Exception:  # noqa: BLE001
                        pass


@pytest.mark.parametrize("factory,kind", [(pg_engine, "postgresql"), (mysql_engine, "mysql"), (mysql8_engine, "mysql")])
def test_query_recovers_after_server_side_disconnect(factory, kind):
    engine, admin = factory(), factory()
    if engine is None or admin is None:
        pytest.skip(f"{kind} test server not running")
    try:
        assert query_executor.execute_query(engine, "SELECT 1 AS x")["rows"][0]["x"] == 1  # a pooled connection now exists
        _kill_other_sessions(admin, kind)
        outcomes = []
        for _ in range(2):
            try:
                outcomes.append(query_executor.execute_query(engine, "SELECT 2 AS x")["rows"][0]["x"])
            except query_executor.ExecutionError as exc:
                assert "password" not in str(exc).lower()
                outcomes.append("error")
        assert outcomes[-1] == 2, outcomes
    finally:
        db_connector.dispose_engine(engine)
        db_connector.dispose_engine(admin)


def test_unreachable_server_gives_a_clean_error_without_credentials():
    with pytest.raises(Exception) as e:
        eng = db_connector.connect("postgresql", host="127.0.0.1", port="1", database="x", username="u", password="s3cr3t-pw")
        with eng.connect() as c:
            c.exec_driver_sql("SELECT 1")
    assert "s3cr3t-pw" not in str(e.value)
