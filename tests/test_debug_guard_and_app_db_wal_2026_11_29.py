"""Multi-user deployment, phase 2 (2026-11-29).
1. Debug guard: `python app.py` never serves the Flask debugger beyond this machine.
2. Application database: WAL journal and a 30 s busy timeout, so concurrent requests wait for a write lock instead of failing."""
import os
import subprocess
import sys
import textwrap

import pytest

import app as app_module

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2"])
def test_development_server_with_debug_on_loopback_is_allowed(host):
    assert app_module.dev_server_settings(host, production=False) == {"debug": True, "host": host}


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "10.0.0.5", "my-laptop.local", ""])
def test_development_server_with_debug_on_a_network_address_is_refused(host):
    with pytest.raises(SystemExit) as exc:
        app_module.dev_server_settings(host, production=False)
    assert "debugger" in str(exc.value)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "127.0.0.1"])
def test_production_never_enables_debug(host):
    assert app_module.dev_server_settings(host, production=True) == {"debug": False, "host": host}


def _run(code: str, db_path: str, **env) -> str:
    e = dict(os.environ, DATAPILOT_APP_DB=db_path, **env)
    r = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, env=e, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout.strip().splitlines()[-1]


def test_app_database_uses_wal_and_a_busy_timeout(tmp_path):
    out = _run("""
        import models
        models.Base.metadata.create_all(models._engine)
        with models._engine.connect() as c:
            print(c.exec_driver_sql("PRAGMA journal_mode").scalar(), c.exec_driver_sql("PRAGMA busy_timeout").scalar())
    """, str(tmp_path / "app.db"))
    assert out == "wal 30000"


def test_wal_can_be_left_off(tmp_path):
    out = _run("""
        import models
        models.Base.metadata.create_all(models._engine)
        with models._engine.connect() as c:
            print(c.exec_driver_sql("PRAGMA journal_mode").scalar())
    """, str(tmp_path / "app.db"), DATAPILOT_APP_DB_WAL="0")
    assert out == "delete"


def test_a_write_waits_for_another_writer_instead_of_failing(tmp_path):
    # thread A holds the write lock for 6.5 s, longer than the driver default of 5 s: thread B must wait and succeed
    out = _run("""
        import threading, time
        import models
        from sqlalchemy import text
        models.Base.metadata.create_all(models._engine)
        with models._engine.begin() as c:
            c.exec_driver_sql("CREATE TABLE t (v INTEGER)")
        started, errors = threading.Event(), []
        def a():
            with models._engine.connect() as c:
                c.exec_driver_sql("BEGIN IMMEDIATE"); c.exec_driver_sql("INSERT INTO t VALUES (1)")
                started.set(); time.sleep(6.5); c.exec_driver_sql("COMMIT")
        def b():
            started.wait()
            try:
                with models._engine.begin() as c:
                    c.exec_driver_sql("INSERT INTO t VALUES (2)")
            except Exception as e:
                errors.append(type(e).__name__)
        ta, tb = threading.Thread(target=a), threading.Thread(target=b)
        ta.start(); tb.start(); ta.join(); tb.join()
        with models._engine.connect() as c:
            print(errors or "ok", c.exec_driver_sql("SELECT COUNT(*) FROM t").scalar())
    """, str(tmp_path / "app.db"))
    assert out == "ok 2"
