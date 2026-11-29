"""F-24 (P-34, blocking): internal source-database probes must run read-only, time-bounded and concurrency-capped.

Tests ST-F24-1 ... ST-F24-6 from internal research notes (not published) §4. The two probe paths are
  P-A  core/rag/relationships.py:_exact_distinct   (COUNT(DISTINCT) during relationship verification)
  P-B  core/rag/value_linking.py:link_values        (per-value LOWER() equality probes at question time)
PostgreSQL variants need a test server (DATAPILOT_TEST_PG); without one they are skipped and reported as a limitation (D8)."""
import ast
import os
import sqlite3
import threading
import time

import pytest
from sqlalchemy import event

from config import Config
from core import db_connector
from core.rag import relationships, value_linking

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Places allowed to open raw connections on a *source* engine: the connector itself (connection check, the read-only wrapper)
# and migrations of DATAPILOT's own application database. core/engines/* is reserved for future engine adapters.
_ALLOWED = {("core/db_connector.py", "connect"), ("core/db_connector.py", "read_only_connection"),
            ("core/migrations.py", "apply"), ("core/migrations.py", "current_version")}
_ALLOWED_PREFIXES = ("core/engines/",)


def _make_db(path: str, rows: int = 2000, text_rows: int = 0) -> str:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, c INTEGER, name TEXT)")
    con.execute("CREATE TABLE p (k INTEGER PRIMARY KEY, label TEXT)")
    con.execute("WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM s WHERE i < ?) "
                "INSERT INTO t (id, c, name) SELECT i, i % 97, 'n' || (i % 50) FROM s", (rows,))
    con.execute("INSERT INTO p (k, label) VALUES (1, 'Alpha'), (2, 'Beta'), (3, 'Gamma')")
    if text_rows:
        con.execute("CREATE TABLE big (id INTEGER PRIMARY KEY, title TEXT, city TEXT, region TEXT)")
        con.execute("WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM s WHERE i < ?) "
                    "INSERT INTO big (id, title, city, region) SELECT i, 'title ' || i, 'city ' || (i % 1000), 'r' || (i % 7) FROM s",
                    (text_rows,))
    con.commit()
    con.close()
    return path


def _engine(tmp_path, **kw):
    path = _make_db(str(tmp_path / "src.db"), **kw)
    return db_connector.connect("sqlite", sqlite_path=path), path


# ------------------------------------------------------------------------------------------------------------------ ST-F24-1
def test_st_f24_1_no_raw_source_connections_outside_the_executor():
    """Static AST scan: no `<engine>.connect()/begin()/raw_connection()` in core/ outside the allowed places."""
    offenders = []
    for dp, _dn, fn in os.walk(os.path.join(ROOT, "core")):
        for f in fn:
            if not f.endswith(".py"):
                continue
            full = os.path.join(dp, f)
            rel = os.path.relpath(full, ROOT).replace("\\", "/")
            if rel.startswith(_ALLOWED_PREFIXES):
                continue
            tree = ast.parse(open(full, encoding="utf-8").read(), filename=rel)
            for func in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                for node in ast.walk(func):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and node.func.attr in ("connect", "begin", "raw_connection")):
                        recv = node.func.value
                        name = recv.id if isinstance(recv, ast.Name) else (recv.attr if isinstance(recv, ast.Attribute) else "")
                        if "engine" in name.lower() and (rel, func.name) not in _ALLOWED:
                            offenders.append(f"{rel}:{node.lineno} in {func.name}()")
    assert offenders == [], "raw source-engine connections outside the read-only executor: " + ", ".join(sorted(set(offenders)))


# ------------------------------------------------------------------------------------------------------------------ ST-F24-2
def test_st_f24_2_probes_run_in_a_read_only_session_sqlite(tmp_path):
    engine, _ = _engine(tmp_path)
    schema = db_connector.introspect_schema(engine)
    seen = []

    @event.listens_for(engine, "before_cursor_execute")
    def _probe_state(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        up = statement.upper()
        if "COUNT(DISTINCT" in up or "LOWER(" in up:
            seen.append(cursor.connection.execute("PRAGMA query_only").fetchone()[0])

    assert relationships._exact_distinct(engine, "t", "c") == 97
    hits = value_linking.link_values(engine, schema, "Which rows belong to 'Alpha'?", budget_s=5)
    assert any(h["table"] == "p" and h["value"] == "Alpha" for h in hits)
    assert seen, "no probe statement was observed"
    assert all(v == 1 for v in seen), f"probe ran outside a read-only session: query_only values {seen}"


@pytest.mark.skipif(not os.environ.get("DATAPILOT_TEST_PG"), reason="PostgreSQL test server not configured (D8 limitation)")
def test_st_f24_2_probes_run_in_a_read_only_session_postgresql():
    host, port, db, user, pw = os.environ["DATAPILOT_TEST_PG"].split(":")
    engine = db_connector.connect("postgresql", host=host, port=port, database=db, username=user, password=pw)
    with engine.begin() as c:
        c.exec_driver_sql("DROP TABLE IF EXISTS f24_t")
        c.exec_driver_sql("CREATE TABLE f24_t (id int primary key, c int, name text)")
        c.exec_driver_sql("INSERT INTO f24_t SELECT g, mod(g, 13), 'v' || g FROM generate_series(1, 500) g")
    seen = []

    @event.listens_for(engine, "before_cursor_execute")
    def _probe_state(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        if "COUNT(DISTINCT" in statement.upper():
            cur = cursor.connection.cursor()
            cur.execute("SHOW transaction_read_only")
            seen.append(cur.fetchone()[0])

    assert relationships._exact_distinct(engine, "f24_t", "c") == 13
    assert seen == ["on"]


# ------------------------------------------------------------------------------------------------------------------ ST-F24-3
def test_st_f24_3_exact_distinct_is_time_bounded(tmp_path, monkeypatch):
    # 6 M rows: COUNT(DISTINCT id) takes 0.23-0.50 s here (measured 50x), so it
    # always exceeds the 0.05 s probe timeout; at 1.5 M rows it took 0.046-0.093 s and sometimes finished inside the timeout.
    engine, _ = _engine(tmp_path, rows=6_000_000)
    monkeypatch.setattr(Config, "SOURCE_PROBE_TIMEOUT_SECONDS", 0.05)
    status: dict = {}
    t0 = time.monotonic()
    value = relationships._exact_distinct(engine, "t", "id", status=status)
    elapsed = time.monotonic() - t0
    assert value is None, "an exact distinct count beyond the timeout must not be returned"
    assert status.get("reason") == "timeout"
    assert elapsed <= 0.05 + 1.0, f"probe took {elapsed:.2f}s"


# ------------------------------------------------------------------------------------------------------------------ ST-F24-4
def test_st_f24_4_value_linking_respects_its_budget_on_large_unindexed_text(tmp_path):
    # 6 M rows: one unindexed LOWER() scan of a `big` text column takes longer than the whole budget (measured on the pre-fix
    # code: 1.28 s for a 0.2 s budget), so only a database-side deadline - not a check between probes - keeps it within budget.
    engine, _ = _engine(tmp_path, text_rows=6_000_000)
    schema = db_connector.introspect_schema(engine)
    budget = 0.2
    t0 = time.monotonic()
    value_linking.link_values(engine, schema, "Show 'Nowhere Value' and Zzz123 for Qqq Rrr", budget_s=budget)
    elapsed = time.monotonic() - t0
    assert elapsed <= budget + 0.5, f"value linking took {elapsed:.2f}s with a {budget}s budget"


# ------------------------------------------------------------------------------------------------------------------ ST-F24-5
def test_st_f24_5_writes_are_impossible_through_the_probe_connection(tmp_path):
    engine, path = _engine(tmp_path)
    with pytest.raises(Exception) as exc:
        with db_connector.read_only_connection(engine, 5) as conn:
            conn.exec_driver_sql("DELETE FROM t")
    assert "readonly" in str(exc.value).lower() or "read-only" in str(exc.value).lower()
    con = sqlite3.connect(path)
    assert con.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2000
    con.close()


# ------------------------------------------------------------------------------------------------------------------ ST-F24-6
def test_st_f24_6_concurrent_probes_are_capped_and_audited(tmp_path, monkeypatch):
    engine, _ = _engine(tmp_path, text_rows=50_000)
    schema = db_connector.introspect_schema(engine)
    cap = int(Config.SOURCE_PROBE_MAX_CONCURRENCY)
    lock, active, peak = threading.Lock(), [0], [0]

    @event.listens_for(engine, "before_cursor_execute")
    def _start(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        if "LOWER(" in statement.upper():
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.002)

    @event.listens_for(engine, "after_cursor_execute")
    def _end(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        if "LOWER(" in statement.upper():
            with lock:
                active[0] -= 1

    # A probe interrupted by its deadline raises: after_cursor_execute does not fire, so it ends here. Without this the counter
    # leaked under CPU load and reported a peak above the cap that never happened (reproduced with budget 0.05 s: counted 3,
    # true peak 2).
    @event.listens_for(engine, "handle_error")
    def _err(ctx):  # noqa: ANN001
        if ctx.statement and "LOWER(" in ctx.statement.upper():
            with lock:
                active[0] -= 1

    records = []
    from core import audit
    monkeypatch.setattr(audit, "record", lambda event_name, **kw: records.append((event_name, kw)) or None)
    errors = []

    def ask():
        try:
            value_linking.link_values(engine, schema, "Which rows mention 'Alpha' or 'city 7'?", budget_s=3)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=ask) for _ in range(20)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    assert not errors
    assert peak[0] <= cap, f"{peak[0]} concurrent probe statements on one connection (cap {cap})"
    batches = [r for r in records if r[0] == "source_probe_batch"]
    assert len(batches) >= 1, "probe batches were not audited"
    assert all(b[1].get("probes", 0) >= 0 for b in batches)
