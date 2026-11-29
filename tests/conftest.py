import os
import re
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="datapilot_tests_")
os.environ["DATAPILOT_APP_DB"] = os.path.join(_TMP, "app_data.db")
os.environ["FLASK_SECRET_KEY"] = "test-secret-key"
os.environ["DATAPILOT_UPLOAD_DIR"] = os.path.join(_TMP, "uploads")
os.environ["DATAPILOT_HISTORY_BACKFILL"] = "0"   # tests call history_knowledge.backfill_from_messages explicitly
# The suite's fixtures register throwaway accounts that each administer their own organisation (the behaviour before
# 2026-11-21). The product default is now "join" (a new account is a Normal User in the organisation); it has its own tests in
# tests/test_ui_features_2026_11_21.py, which switch the mode explicitly.
os.environ["SELF_REGISTRATION_MODE"] = "own_workspace"
# Every persistent state store points into the session temp dir BEFORE `config` is imported, so no test (and nothing created at
# import time) can open the real project databases or index (P-32: a run used to rewrite the real vector_index.db).
# The per-test fixtures below still give each test its own audit/feedback/cache/rules files.
for _var, _name in (("VECTOR_STORE_PATH", "vector_index.db"), ("FEEDBACK_DB_PATH", "feedback_memory.db"),
                    ("AUDIT_LOG_PATH", "audit_log.jsonl"), ("AUDIT_DB_PATH", "audit_chain.db"),
                    ("QUERY_CACHE_PATH", "query_cache.db"), ("BUSINESS_RULES_DB_PATH", "business_rules.db"), ("HISTORY_DB_PATH", "history_knowledge.db"),
                    ("COMPANY_DOCS_DB_PATH", "company_docs.db"),
                    ("CATALOG_DB_PATH", "catalog_versions.db"), ("SHARD_ROOT", "knowledge_shards")):
    os.environ[_var] = os.path.join(_TMP, _name)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from config import Config  # noqa: E402
from core import db_connector, llm_engine  # noqa: E402
from core.rag import embeddings, indexer  # noqa: E402
from core.rag.vector_store import VectorStore  # noqa: E402
from evaluation import databases  # noqa: E402


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(Config, "EMBEDDING_PROVIDER", "local")
    monkeypatch.setattr(Config, "RAG_ENABLED", True)
    monkeypatch.setattr(Config, "SCHEMA_CHECK_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(Config, "RAG_LLM_QUERY_EXPANSION", False)
    # Tests are offline: a local model is "configured" but its endpoint (loopback port 9) answers nothing, so a test that forgets to
    # script the model fails fast with `unavailable` instead of reaching the developer's real model server, whatever .env says.
    monkeypatch.setattr(Config, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(Config, "LLM_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(Config, "LLM_MODEL", "test-model")
    monkeypatch.setattr(Config, "LLM_API_KEY", "")
    monkeypatch.setattr(Config, "LOCAL_LLM_ALLOWED_HOSTS", "")
    monkeypatch.setattr(Config, "LLM_FALLBACK_PROVIDERS", "")
    monkeypatch.setattr(Config, "LLM_BACKOFF_SECONDS", 0.01)
    # One SQL candidate unless a test is about self-consistency (the product default samples several).
    monkeypatch.setattr(Config, "SQL_CANDIDATES", 1)
    # The query cache is tested on its own (tests/test_query_cache.py); elsewhere every question is generated.
    monkeypatch.setattr(Config, "QUERY_CACHE_ENABLED", False)
    # History knowledge likewise (tests/test_history_knowledge.py): earlier test questions must not become examples for later ones.
    monkeypatch.setattr(Config, "HISTORY_KNOWLEDGE", False)
    monkeypatch.setattr(Config, "COMPANY_DOCS", False)   # tests/test_company_docs.py
    llm_engine._cooldown.clear()
    from core import security
    security.limiter.reset()


@pytest.fixture(autouse=True)
def _feedback_path(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "AUDIT_LOG_PATH", str(tmp_path / "audit_log.jsonl"))
    monkeypatch.setattr(Config, "AUDIT_DB_PATH", str(tmp_path / "audit_chain.db"))
    from core import security
    security.throttle._fails.clear()
    monkeypatch.setattr(Config, "FEEDBACK_DB_PATH", str(tmp_path / "feedback_memory.db"))
    monkeypatch.setattr(Config, "QUERY_CACHE_PATH", str(tmp_path / "query_cache.db"))
    monkeypatch.setattr(Config, "HISTORY_DB_PATH", str(tmp_path / "history_knowledge.db"))
    monkeypatch.setattr(Config, "COMPANY_DOCS_DB_PATH", str(tmp_path / "company_docs.db"))
    monkeypatch.setattr(Config, "BUSINESS_RULES_DB_PATH", str(tmp_path / "business_rules.db"))
    monkeypatch.setattr(Config, "CATALOG_DB_PATH", str(tmp_path / "catalog_versions.db"))
    monkeypatch.setattr(Config, "SHARD_ROOT", str(tmp_path / "knowledge_shards"))


@pytest.fixture(scope="session")
def db_dir():
    return tempfile.mkdtemp(prefix="datapilot_dbs_", dir=_TMP)


@pytest.fixture(scope="session")
def shop_path(db_dir):
    return databases.build_shop_db(os.path.join(db_dir, "shop.db"))


@pytest.fixture(scope="session")
def obf_path(db_dir):
    return databases.build_obfuscated_db(os.path.join(db_dir, "obf.db"), "fk")


@pytest.fixture(scope="session")
def obf_bare_path(db_dir):
    return databases.build_obfuscated_db(os.path.join(db_dir, "obf_bare.db"), "none")


@pytest.fixture(scope="session")
def large_path(db_dir):
    return databases.build_large_db(os.path.join(db_dir, "large.db"))


@pytest.fixture()
def fresh_db(tmp_path):
    return databases.build_shop_db(str(tmp_path / "fresh.db"))


def connect(path):
    engine = db_connector.connect("sqlite", sqlite_path=path)
    return engine, db_connector.introspect_schema(engine)


@pytest.fixture()
def store(tmp_path):
    return VectorStore(str(tmp_path / "vectors.db"))


@pytest.fixture()
def manager(store):
    return indexer.IndexManager(store, provider_factory=embeddings.local_provider, llm_enabled=lambda: False)


def build_index(manager, path, user_id=1, key="k", force=False):
    engine, schema = connect(path)
    manager.ensure(user_id, key, engine, schema, label="sqlite:test", db_type="sqlite", force=force, wait=True)
    return engine, schema


class FakeLLM:
    def __init__(self, sql_fn=None, repair_fn=None):
        self.sql_fn = sql_fn or (lambda question, context: "SELECT 1")
        self.repair_fn = repair_fn
        self.calls = []
        self.contexts = []

    def reset_usage(self):
        self.calls = []

    def get_usage(self):
        return {"calls": len(self.calls), "prompt_tokens": 0, "output_tokens": 0}

    def analyze_question(self, question, history):
        self.calls.append("analyze")
        return {}

    def generate_rag_sql(self, question, context, dialect, history, previous_sql="", today=None, temperature=None, seed=None):
        self.calls.append("rag_sql" if not temperature else "rag_sql_sample")
        self.contexts.append(context)
        if temperature and getattr(self, "sample_fn", None):
            return self.sample_fn(question, context)
        return self.sql_fn(question, context)

    def generate_sql(self, question, schema_text, dialect, history, previous_sql=""):
        self.calls.append("legacy_sql")
        self.contexts.append(schema_text)
        return self.sql_fn(question, schema_text)

    def repair_sql(self, question, context, dialect, failed_sql, error, today=None):
        self.calls.append("repair")
        self.last_error = error
        return self.repair_fn(question, context, failed_sql, error)

    def split_clarification(self, text):
        return llm_engine.split_clarification(text)

    def generate_narration(self, question, columns, rows, row_count, truncated=False, **kw):
        self.narrated_truncated = truncated
        return f"Returned {row_count} row(s)."


class SessionStub:
    def __init__(self, engine, schema, key="k", label="sqlite:test"):
        self.engine, self.schema = engine, schema
        self.connection_key, self.connection_label, self.db_type = key, label, "sqlite"
        self.last_sql, self.last_result = "", None


@pytest.fixture()
def scripted_llm(monkeypatch):
    """Patches the real llm_engine so prompts are formatted by production code
    and answered by a script. Returns a controller to set the SQL responder."""

    class Controller:
        sql_by_question = {}
        semantic_json = None
        prompts = []

    ctl = Controller()
    ctl.prompts = []

    def fake_generate(prompt: str) -> str:
        ctl.prompts.append(prompt)
        if "You are analysing a relational database" in prompt:
            if ctl.semantic_json is None:
                raise RuntimeError("LLM unavailable")
            return ctl.semantic_json
        if "Analyse this question" in prompt:
            return '{"intent": "ranking", "concepts": [], "search_terms": []}'
        if "In 1-3 plain sentences" in prompt:
            return "Here is what I found."
        if "failed for the" in prompt:
            return ctl.sql_by_question.get("__repair__", "SELECT 1")
        m = re.search(r"User's new question: (.*)", prompt)
        question = m.group(1).strip() if m else ""
        for needle, sql in ctl.sql_by_question.items():
            if needle != "__repair__" and needle.lower() in question.lower():
                return sql
        return "SELECT 1"

    monkeypatch.setattr(llm_engine, "_generate", fake_generate)
    return ctl
