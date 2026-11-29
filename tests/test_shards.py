"""Phase 5.4 (ADR-002): per-tenant knowledge shards, routing, isolation, deletion and migration."""
import hashlib
import os
import sqlite3

import pytest

from config import Config
from core import db_connector
from core.rag import embeddings, indexer, retriever
from core.rag.vector_store import VectorStore
from core.storage import shards

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.path.join(ROOT, "sample_databases", "demo_company.db")


@pytest.fixture
def sharded(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "STORAGE_LAYOUT", "sharded")
    monkeypatch.setattr(Config, "SHARD_ROOT", str(tmp_path / "shards"))
    shards.clear_tenant_cache()
    indexer.set_manager(None)
    yield str(tmp_path / "shards")
    indexer.set_manager(None)
    shards.clear_tenant_cache()


def _two_tenants():
    from tests.test_tenancy_security import _bank, _mk_user
    ta, tb = _bank(), _bank()
    return ta, _mk_user(ta, ["data_analyst"])[1], tb, _mk_user(tb, ["data_analyst"])[1]


def _users_in(path, table="vs_indexes"):
    con = sqlite3.connect(path)
    try:
        return {r[0] for r in con.execute(f"SELECT user_id FROM {table}")}
    finally:
        con.close()


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


# UT-SHD-01: shard ids
def test_shard_ids():
    assert shards.shard_for_tenant(7) == "t7" and shards.shard_for_tenant("7") == "t7"
    assert shards.shard_for_tenant("user:12") == "u12"
    assert shards.shard_for_tenant("../../etc") .startswith("x") and "/" not in shards.shard_for_tenant("../../etc")
    assert shards.shard_for_user(-5) == "t5"          # tenant-scope knowledge owner (core/approvals.py)
    assert shards.shard_for_user(0) == "platform"     # platform scope, shared by design
    assert shards.shard_for_user(987654321) == "u987654321"   # no such user: a private shard, never another tenant's
    with pytest.raises(ValueError):
        shards.shard_for_tenant(None)


@pytest.mark.skipif(bool(os.environ.get("STORAGE_LAYOUT")), reason="layout overridden for this run")
def test_default_layout_is_unchanged():
    indexer.set_manager(None)
    try:
        assert Config.STORAGE_LAYOUT == "single"
        assert isinstance(indexer.get_manager().store, VectorStore)
    finally:
        indexer.set_manager(None)


# ST-ISO (shards): two organisations' indexes live in two files; neither file holds the other's rows
def test_vector_indexes_are_physically_separated(sharded):
    ta, ua, tb, ub = _two_tenants()
    m = indexer.get_manager()
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    for uid in (ua, ub):
        m.ensure(uid, "saved:1", eng, s, label="demo", db_type="sqlite", wait=True)
    pa, pb = os.path.join(sharded, f"t{ta}", "vector_index.db"), os.path.join(sharded, f"t{tb}", "vector_index.db")
    assert _users_in(pa) == {ua} and _users_in(pb) == {ub}
    assert _users_in(pa, "vs_docs") == {ua} and _users_in(pb, "vs_docs") == {ub}
    ia, ib = m.store.get_index(ua, "saved:1"), m.store.get_index(ub, "saved:1")
    assert ia["id"] == ib["id"]                       # same local id in different files...
    assert m.store.get_docs(ub, ia["id"]) and all(d.get("user_id", ub) == ub for d in m.store.get_docs(ub, ia["id"]))
    r = retriever.build_context(m.store, ua, "saved:1", s, "How many employees are in each department?")
    assert not r.insufficient
    m.store.delete_index(ua, "saved:1")
    assert m.store.get_index(ua, "saved:1") is None and m.store.get_index(ub, "saved:1") is not None
    eng.dispose()


def test_sharded_pipeline_matches_single_file_layout(sharded, tmp_path):
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    out = []
    for store in (VectorStore(str(tmp_path / "single.db")), shards.vector_store()):
        m = indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
        m.ensure(1, "k", eng, s, label="demo", db_type="sqlite", wait=True)
        r = retriever.build_context(store, 1, "k", s, "What is the average salary by department?")
        idx = store.get_index(1, "k")
        out.append((idx["status"], idx["doc_count"], r.context, r.tables, r.columns_included))
    assert out[0] == out[1]
    eng.dispose()


def test_query_cache_rules_and_feedback_are_per_tenant(sharded):
    from core import business_rules, feedback, query_cache
    ta, ua, tb, ub = _two_tenants()
    rs = business_rules.get_store()
    rs.upsert(ta, "k", "active customer", "status = 'A'", ["customers"], ua)
    assert rs.active(ta, "k") and not rs.active(tb, "k")
    assert os.path.isfile(os.path.join(sharded, f"t{ta}", "business_rules.db"))
    con = sqlite3.connect(os.path.join(sharded, f"t{tb}", "business_rules.db"))   # opened by the read above: empty
    try:
        assert con.execute("SELECT COUNT(*) FROM business_rules").fetchone()[0] == 0
    finally:
        con.close()
    Config.QUERY_CACHE_ENABLED = True
    try:
        qc = query_cache.get_cache()
        qc.store(ta, ua, "k", "how many customers", "SELECT COUNT(*) FROM customers", {"customers": ["fp", ""]}, "")
        assert qc.lookup(ta, ua, "k", "how many customers", lambda ts: {t: ["fp", ""] for t in ts}, lambda ts: "")
        assert qc.lookup(tb, ub, "k", "how many customers", lambda ts: {t: ["fp", ""] for t in ts}, lambda ts: "") is None
    finally:
        Config.QUERY_CACHE_ENABLED = False
    fs = feedback.get_store()
    fid = fs.submit(ua, "k", question="q", sql="SELECT 1", rating="incorrect")
    fid = fid["id"] if isinstance(fid, dict) else fid
    assert fs.list_feedback(ua, "k") and not fs.list_feedback(ub, "k")
    assert fs.render_prompt_section({"examples": [], "notes": []}) == ""   # stateless method through the facade
    assert _users_in(os.path.join(sharded, f"t{ta}", "feedback_memory.db"), "fb_feedback") == {ua}


def test_tenant_deletion_removes_its_shard_files_only(sharded):
    from core import data_lifecycle, rbac
    ta, ua, tb, ub = _two_tenants()
    m = indexer.get_manager()
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    for uid in (ua, ub):
        m.ensure(uid, "saved:1", eng, s, label="demo", db_type="sqlite", wait=True)
    eng.dispose()
    from models import Tenant, get_session
    db = get_session()
    try:
        db.get(Tenant, ta).status = "suspended"
        db.commit()
    finally:
        db.close()
    out = data_lifecycle.delete_tenant(ta)
    assert out["shard_files_removed"] >= 1
    assert not os.path.exists(os.path.join(sharded, f"t{ta}", "vector_index.db"))
    assert m.store.get_index(ub, "saved:1") is not None
    assert rbac is not None


# UT-SHD-02: migration from the single files; sources unchanged; idempotent
def test_migration_copies_everything_and_leaves_sources_unchanged(tmp_path, monkeypatch):
    from core.business_rules import RuleStore
    from core.feedback import FeedbackStore
    from core.query_cache import QueryCache
    ta, ua, tb, ub = _two_tenants()
    single = VectorStore(str(tmp_path / "vector_index.db"))
    m = indexer.IndexManager(single, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)
    eng = db_connector.connect("sqlite", sqlite_path=DEMO)
    s = db_connector.introspect_schema(eng)
    for uid in (ua, ub):
        m.ensure(uid, "saved:1", eng, s, label="demo", db_type="sqlite", wait=True)
    single.put_definition(ua, "saved:1", "employees.salary", "Gross monthly salary in EUR")
    fb = FeedbackStore(str(tmp_path / "feedback_memory.db"))
    fb.submit(ua, "saved:1", question="q", sql="SELECT 1", rating="incorrect")
    rules = RuleStore(str(tmp_path / "business_rules.db"))
    rules.upsert(tb, "saved:1", "senior", "years > 10", ["employees"], ub)
    sources = {"vector_index.db": single.path, "feedback_memory.db": fb.path, "business_rules.db": rules.path,
               "query_cache.db": str(tmp_path / "missing.db")}
    before = {k: _sha(v) for k, v in sources.items() if os.path.isfile(v)}
    root = str(tmp_path / "shards")
    factories = {"vector_index.db": VectorStore, "query_cache.db": QueryCache, "feedback_memory.db": FeedbackStore,
                 "business_rules.db": RuleStore}
    rep = shards.migrate_single_files(sources, root, factories)
    assert rep["vector_index.db:vs_docs"] > 0 and rep["business_rules.db:business_rules"] == 1
    assert {k: _sha(v) for k, v in sources.items() if os.path.isfile(v)} == before      # sources untouched
    again = shards.migrate_single_files(sources, root, factories)
    assert all(v == 0 for v in again.values())                                          # idempotent
    monkeypatch.setattr(Config, "STORAGE_LAYOUT", "sharded")
    monkeypatch.setattr(Config, "SHARD_ROOT", root)
    sv = shards.vector_store()
    for uid in (ua, ub):
        a, b = single.get_index(uid, "saved:1"), sv.get_index(uid, "saved:1")
        assert {k: a[k] for k in ("status", "doc_count", "schema_fingerprint")} == \
               {k: b[k] for k in ("status", "doc_count", "schema_fingerprint")}
        # same matching documents; BM25 scores legitimately differ: the single file computes term statistics over every
        # tenant's documents, a shard only over its own tenant's (no cross-tenant influence on ranking)
        ka = {k for k, _ in single.search_keywords(uid, a["id"], "salary department", k=200)}
        kb = {k for k, _ in sv.search_keywords(uid, b["id"], "salary department", k=200)}
        assert ka == kb and ka
    assert sv.list_definitions(ua, "saved:1") == single.list_definitions(ua, "saved:1")
    assert shards.rules_store().active(tb, "saved:1") and not shards.rules_store().active(ta, "saved:1")
    eng.dispose()
