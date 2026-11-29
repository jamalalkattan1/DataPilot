"""Phase 5.4 adversarial tenant-isolation suite (stores and routing; both storage layouts).
Complements test_tenancy_security.py (HTTP / RBAC level) and test_shards.py (layout basics). Every case is an attempt by tenant B
(or a hostile tenant label) to read or influence tenant A's knowledge; each must fail. Reported in
internal research notes (not published)"""
import os

import pytest

from config import Config
from core import business_rules, feedback, query_cache, rule_enforcement, text_to_sql
from core.storage import shards
from tests.conftest import FakeLLM, SessionStub, build_index

HOSTILE = ["../t1", "..\\t1", "t1", "1 ", " 1", "+1", "1.0", "0x1", "-1", "01", "user:1/../2", "user:-1", "user: 1", "user:1 ",
           "USER:1", "t1/../t2", "/etc/passwd", "C:\\Windows", "", " ", "\x00", "1\x00", "a" * 300, "%2e%2e%2ft1", "t1;DROP TABLE x",
           "١", "１", "user:１", "𝟏", "Ⅰ"]


@pytest.fixture(params=["single", "sharded"])
def layout(request, monkeypatch, tmp_path):
    from core.rag import indexer
    if request.param == "sharded":
        monkeypatch.setattr(Config, "STORAGE_LAYOUT", "sharded")
        monkeypatch.setattr(Config, "SHARD_ROOT", str(tmp_path / "shards"))
    shards.clear_tenant_cache()
    indexer.set_manager(None)
    yield request.param
    indexer.set_manager(None)
    shards.clear_tenant_cache()


# ---------------------------------------------------------------------------------------------- routing
@pytest.mark.parametrize("label", HOSTILE)
def test_hostile_tenant_labels_never_route_to_a_real_tenant_or_escape_the_root(label):
    try:
        s = shards.shard_for_tenant(label)
    except ValueError:
        return
    assert s and "/" not in s and "\\" not in s and ".." not in s and "\x00" not in s and len(s) <= 80
    legit = {"t1", "t2", "u1", "u2", "platform"}
    canonical = {"1": "t1", "01": "t1", "user:1": "u1"}           # the documented canonical forms of tenant 1 / user 1
    if s in legit:
        assert canonical.get(label) == s, f"{label!r} routed to {s}"


def test_distinct_labels_never_share_a_shard():
    labels = ["a/b", "a_b", "a b", "a.b", "a\\b", "a" * 64 + "X", "a" * 64 + "Y", "x", "_x", "t1", "u1"]
    ids = [shards.shard_for_tenant(x) for x in labels]
    assert len(set(ids)) == len(ids), dict(zip(labels, ids))


def test_safe_labels_keep_their_existing_shard_ids():
    assert shards.shard_for_tenant("scheduler-label_1") == "xscheduler-label_1"
    assert shards.shard_for_tenant(7) == "t7" and shards.shard_for_tenant("user:12") == "u12"


def test_a_bool_or_none_tenant_is_refused():
    for bad in (None, True, False):
        with pytest.raises(ValueError):
            shards.shard_for_tenant(bad)


# ---------------------------------------------------------------------------------------------- stores
def test_rules_cache_and_feedback_never_cross_tenants(layout):
    rs = business_rules.get_store()
    rs.upsert(101, "k", "fulfilled order", "delivered or shipped", ["orders"], 1, source="data_owner",
              declaration={"type": "status_scope", "table": "orders", "column": "status", "include": ["delivered"]})
    for other in (102, "102", "user:101", "t101", "101 ", "x101"):
        assert rs.active(other, "k") == [], other
        assert rs.version_of(other, "k", ["orders"]) == "none", other
        assert rs.prompt_section(other, "k", ["orders"]) == "", other
    assert rs.active(101, "k") and rs.active("101", "k")          # the canonical forms of one tenant id
    assert rs.retire(102, "k", "fulfilled order") is False and rs.active(101, "k")   # B cannot retire A's rule
    Config.QUERY_CACHE_ENABLED = True
    try:
        qc = query_cache.get_cache()
        deps = lambda ts: {t: ["fp", ""] for t in ts}  # noqa: E731
        qc.store(101, 1, "k", "how many orders", "SELECT COUNT(*) FROM orders", {"orders": ["fp", ""]}, "")
        assert qc.lookup(101, 1, "k", "how many orders", deps, lambda ts: "")
        for other in (102, "user:1", "t101"):
            assert qc.lookup(other, 1, "k", "how many orders", deps, lambda ts: "") is None, other
        assert qc.purge_connection(102, "k") == 0 and qc.lookup(101, 1, "k", "how many orders", deps, lambda ts: "")
    finally:
        Config.QUERY_CACHE_ENABLED = False
    fs = feedback.get_store()
    fs.submit(201, "k", question="q", sql="SELECT 1", rating="incorrect")
    assert fs.list_feedback(201, "k") and not fs.list_feedback(202, "k")


def test_job_records_are_listed_per_tenant(tmp_path):
    from core import jobs
    st = jobs.JobStore(str(tmp_path / "jobs.db"))
    st.enqueue("index", 101, "k", {"user_id": 1})
    assert st.recent(tenant=101) and st.recent(tenant=102) == [] and st.recent(tenant="101 ") == []


# ---------------------------------------------------------------------------------------------- pipeline
def test_rule_enforcement_and_evidence_are_tenant_scoped_in_the_pipeline(manager, shop_path, monkeypatch, layout):
    """Tenant A's validated rule must never repair, warn on, or appear in the evidence of tenant B's question on the same
    connection key; and a request's bound rules never leak into the next request."""
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    monkeypatch.setattr(Config, "BUSINESS_RULE_CHECKS", True)
    monkeypatch.setattr(Config, "ANSWER_EVIDENCE_CAPTURE", True)
    engine, schema = build_index(manager, shop_path)
    business_rules.get_store().upsert("user:1", "k", "fulfilled order", "delivered or shipped", ["orders"], 1, source="data_owner",
                                      declaration={"type": "status_scope", "table": "orders", "column": "status",
                                                   "include": ["delivered", "shipped"], "terms": ["fulfilled"]})
    q = "How many fulfilled orders are there?"
    gen = lambda q, c: "SELECT COUNT(*) FROM orders"  # noqa: E731
    fixed = lambda *a: "SELECT COUNT(*) FROM orders WHERE status IN ('delivered', 'shipped')"  # noqa: E731
    outs = {}
    for uid in (2, 1, 2):        # B, A, then B again (nothing carried over from A's request)
        out = text_to_sql.run_question(user_id=uid, state=SessionStub(engine, schema), question=q, history=[], manager=manager,
                                       llm=FakeLLM(gen, fixed), narrate=False)
        outs.setdefault(uid, []).append(out)
        assert rule_enforcement.current() == []
    for out in outs[2]:
        assert out.attempts == 1 and not any("organisation rule" in w for w in out.warnings)
        assert not out.evidence.get("business_rules")
        assert all(not a.get("rule_checks") for a in out.evidence["attempts"])
    assert outs[1][0].attempts == 2 and outs[1][0].evidence["attempts"][0]["rule_checks"][0]["outcome"] == "missing"


def test_shard_files_of_other_tenants_are_never_opened(layout, tmp_path):
    if layout != "sharded":
        pytest.skip("physical separation exists only in the sharded layout")
    rs = business_rules.get_store()
    rs.upsert(301, "k", "r", "d", ["t"], 1)
    rs.active(302, "k")
    root = Config.SHARD_ROOT
    assert os.path.isfile(os.path.join(root, "t301", "business_rules.db"))
    import sqlite3
    con = sqlite3.connect(os.path.join(root, "t302", "business_rules.db"))
    try:
        assert con.execute("SELECT COUNT(*) FROM business_rules").fetchone()[0] == 0
    finally:
        con.close()
