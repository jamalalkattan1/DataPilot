import logging
import os

import core  # noqa: F401  (caps BLAS threads before numpy is first imported; see core/__init__.py)
import truststore
from dotenv import dotenv_values, find_dotenv, load_dotenv

# The process environment wins over .env, so a script or test that sets e.g. GEMINI_API_KEY="" or SEMANTIC_LLM_ENABLED=false for
# a child process really gets that value (with override=True the local .env silently replaced it, and "offline" verification runs
# called the live API). Keys whose process value differs from .env are logged by NAME only. DATAPILOT_DOTENV_OVERRIDE=true restores
# the old behaviour (.env wins).
_DOTENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if not os.path.exists(_DOTENV_PATH):
    _DOTENV_PATH = find_dotenv(usecwd=True)
_DOTENV_VALUES = dotenv_values(_DOTENV_PATH) if _DOTENV_PATH else {}
_DOTENV_OVERRIDE = (os.getenv("DATAPILOT_DOTENV_OVERRIDE") or _DOTENV_VALUES.get("DATAPILOT_DOTENV_OVERRIDE") or "").strip().lower()     in ("1", "true", "yes", "on")
if _DOTENV_PATH and not _DOTENV_OVERRIDE:
    _shadowed = sorted(k for k, v in _DOTENV_VALUES.items() if k in os.environ and v is not None and os.environ[k] != v)
    if _shadowed:
        logging.getLogger("datapilot.config").warning("Process environment overrides .env for: %s", ", ".join(_shadowed))
load_dotenv(_DOTENV_PATH or None, override=_DOTENV_OVERRIDE)


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


# Some local setups (antivirus/corporate HTTPS-scanning proxies, e.g. Avast) intercept TLS with their own root certificate.
# truststore verifies against the OS trust store (used by HTTPS calls that remain, e.g. an organisation's OIDC identity provider).
truststore.inject_into_ssl()

# Local-only AI policy: external AI services are not supported. Keys for them that are still present in the environment are ignored
# and reported by NAME so an administrator can remove them.
IGNORED_EXTERNAL_AI_SETTINGS = sorted(k for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
                                      if (os.getenv(k) or "").strip())
if IGNORED_EXTERNAL_AI_SETTINGS:
    logging.getLogger("datapilot.config").warning("Ignored (external AI is not supported; local models only): %s",
                                                  ", ".join(IGNORED_EXTERNAL_AI_SETTINGS))


class Config:
    # Local model runtime. LLM_PROVIDER=ollama (native API, default) or openai_compatible (llama.cpp server / vLLM at LLM_BASE_URL,
    # e.g. http://127.0.0.1:8080/v1). LLM_BASE_URL must be local: loopback, a private address, or a host in LOCAL_LLM_ALLOWED_HOSTS.
    LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").strip().lower()
    LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://127.0.0.1:11434").strip().rstrip("/")
    LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5-coder:7b").strip()
    LLM_API_KEY = os.getenv("LLM_API_KEY", "")
    LOCAL_LLM_ALLOWED_HOSTS = os.getenv("LOCAL_LLM_ALLOWED_HOSTS", "").strip()
    # ADR-010: "private" (default, unchanged behaviour: this machine or a private-network inference host) or "loopback"
    # (only this machine plus LOCAL_LLM_ALLOWED_HOSTS). Changing the default is pending the owner's decision.
    LLM_ENDPOINT_POLICY = os.getenv("LLM_ENDPOINT_POLICY", "private").strip().lower()
    # ADR-011: optional JSON file of approved local models {"name": {"licence", "commercial", "evidence"}}; production refuses
    # unregistered or non-commercial models; development warns.
    LOCAL_MODEL_REGISTRY_PATH = os.getenv("LOCAL_MODEL_REGISTRY_PATH", "").strip()
    # Context window sent with every Ollama request; a prompt that does not fit is refused, never silently truncated.
    LLM_NUM_CTX = _env_int("LLM_NUM_CTX", 8192)
    # auto: reasoning models (capability "thinking", e.g. qwen3) reason in a separate channel, other models get no thinking flag;
    # true/false force it. The reasoning is never part of the answer.
    LLM_THINK = os.getenv("LLM_THINK", "auto").strip().lower()
    LLM_KEEP_ALIVE = os.getenv("LLM_KEEP_ALIVE", "30m").strip()
    LLM_TIMEOUT_SECONDS = _env_float("LLM_TIMEOUT_SECONDS", 300.0)
    LLM_MAX_RETRIES = _env_int("LLM_MAX_RETRIES", 2)
    LLM_BACKOFF_SECONDS = _env_float("LLM_BACKOFF_SECONDS", 1.0)
    LLM_BACKOFF_MAX_SECONDS = _env_float("LLM_BACKOFF_MAX_SECONDS", 20.0)
    # Inference resource management on the central host: concurrent model calls overall and per organisation, and how long a request
    # may wait for a slot before it is refused (backpressure).
    LLM_MAX_CONCURRENCY = _env_int("LLM_MAX_CONCURRENCY", 1)
    LLM_TENANT_MAX_CONCURRENCY = _env_int("LLM_TENANT_MAX_CONCURRENCY", 1)
    LLM_QUEUE_TIMEOUT_SECONDS = _env_float("LLM_QUEUE_TIMEOUT_SECONDS", 600.0)
    # Optional second LOCAL model used when the first is unavailable (e.g. `ollama:qwen3:1.7b`). Never an external service.
    LLM_FALLBACK_PROVIDERS = os.getenv("LLM_FALLBACK_PROVIDERS", "").strip()
    LLM_FALLBACK_ON = os.getenv("LLM_FALLBACK_ON", "unavailable").strip()
    LLM_MAX_COMPLETION_TOKENS_CAP = _env_int("LLM_MAX_COMPLETION_TOKENS_CAP", 8192)
    # Optional ISO date: the data is a snapshot taken on this date, so relative questions ("overdue", "last month") are answered as of
    # it instead of today's date.
    AS_OF_DATE = os.getenv("DATAPILOT_AS_OF_DATE", "").strip()
    SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")
    MAX_RESULT_ROWS = int(os.getenv("MAX_RESULT_ROWS", "500"))
    QUERY_TIMEOUT_SECONDS = int(os.getenv("QUERY_TIMEOUT_SECONDS", "15"))
    APP_NAME = "DataPilot"
    PRODUCTION = os.getenv("DATAPILOT_ENV", "development").strip().lower() == "production"
    # Where a self-registered account goes. "join" (default): it joins the organisation (SELF_REGISTRATION_TENANT slug, or the
    # oldest organisation) as a Normal User (SELF_REGISTRATION_ROLE); an administrator raises its access on the Admin page. Only
    # the very first account of an empty installation creates the organisation and becomes its administrator.
    # "own_workspace": the earlier behaviour, every account gets its own organisation as its administrator.
    SELF_REGISTRATION_MODE = os.getenv("SELF_REGISTRATION_MODE", "join").strip().lower()
    SELF_REGISTRATION_TENANT = os.getenv("SELF_REGISTRATION_TENANT", "").strip()
    SELF_REGISTRATION_ROLE = os.getenv("SELF_REGISTRATION_ROLE", "business_user").strip()
    ALLOW_SELF_REGISTRATION =_env_bool("ALLOW_SELF_REGISTRATION", os.getenv("DATAPILOT_ENV", "development").strip().lower() != "production")
    COOKIE_SECURE = _env_bool("SESSION_COOKIE_SECURE", False)
    # Behind a TLS reverse proxy on this machine (deploy/Caddyfile, 2026-11-29): trust ONE proxy hop for the client address, scheme and
    # host (X-Forwarded-For / -Proto / -Host), so rate limits, audit and the same-origin check see the real client and https.
    # Only safe when the app listens on loopback, which serve.py enforces when this is on.
    BEHIND_PROXY = _env_bool("DATAPILOT_BEHIND_PROXY", False)
    MAX_UPLOAD_MB = _env_int("MAX_UPLOAD_MB", 100)
    MAX_QUESTION_CHARS = _env_int("MAX_QUESTION_CHARS", 2000)
    LOGIN_MAX_FAILURES = _env_int("LOGIN_MAX_FAILURES", 5)
    LOGIN_WINDOW_SECONDS = _env_int("LOGIN_WINDOW_SECONDS", 900)
    # Self-service password reset (core/password_reset.py, docs/CONFIGURATION.md). The emailed link is valid for
    # PASSWORD_RESET_TTL_MINUTES and only once. Delivery: "smtp" (SMTP_* settings) or "outbox" (each email is written as a file to
    # PASSWORD_RESET_OUTBOX_DIR - for local development and demonstrations; refused when DATAPILOT_ENV=production).
    # PUBLIC_BASE_URL is the address used in the link (required in production; never taken from the request's Host header there).
    PASSWORD_RESET_TTL_MINUTES = _env_int("PASSWORD_RESET_TTL_MINUTES", 30)
    PASSWORD_RESET_MAX_REQUESTS = _env_int("PASSWORD_RESET_MAX_REQUESTS", 5)        # per identifier + address, per window
    PASSWORD_RESET_WINDOW_SECONDS = _env_int("PASSWORD_RESET_WINDOW_SECONDS", 900)
    PASSWORD_RESET_COOLDOWN_SECONDS = _env_int("PASSWORD_RESET_COOLDOWN_SECONDS", 60)  # no second email within this time
    PASSWORD_RESET_DELIVERY = os.getenv("PASSWORD_RESET_DELIVERY", "").strip().lower() or (
        "smtp" if os.getenv("DATAPILOT_ENV", "development").strip().lower() == "production" else "outbox")
    PASSWORD_RESET_OUTBOX_DIR = os.getenv("PASSWORD_RESET_OUTBOX_DIR", "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "instance", "outbox")
    PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    # Profile pictures: re-encoded to a 256x256 PNG per user (core/avatars.py); the uploaded file itself is never kept.
    AVATAR_DIR = os.getenv("AVATAR_DIR", "").strip() or os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance", "avatars")
    AVATAR_MAX_BYTES = _env_int("AVATAR_MAX_BYTES", 2 * 1024 * 1024)
    SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
    SMTP_PORT = _env_int("SMTP_PORT", 587)
    SMTP_USER = os.getenv("SMTP_USER", "").strip()
    SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
    SMTP_STARTTLS = _env_bool("SMTP_STARTTLS", True)
    SMTP_FROM = os.getenv("SMTP_FROM", "").strip()
    # Database access requests ("Open a ticket", core/access_tickets.py). The draft goes to SUPPORT_EMAIL when it is set, otherwise
    # to the email addresses of the organisation's Admins and SQL Experts (their accounts). It is sent with the delivery above
    # (smtp, or the development outbox) and only when the requester presses Send.
    SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "").strip()
    RATE_LIMIT_ENABLED = _env_bool("RATE_LIMIT_ENABLED", True)
    RATE_LIMIT_AUTH_PER_MIN = _env_int("RATE_LIMIT_AUTH_PER_MIN", 60)
    RATE_LIMIT_QUERY_PER_MIN = _env_int("RATE_LIMIT_QUERY_PER_MIN", 30)
    RATE_LIMIT_DEFAULT_PER_MIN = _env_int("RATE_LIMIT_DEFAULT_PER_MIN", 300)
    AUDIT_LOG_PATH = os.getenv("AUDIT_LOG_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_log.jsonl"))
    AUDIT_DB_PATH = os.getenv("AUDIT_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_chain.db"))
    AUDIT_STORE_SQL_TEXT = _env_bool("AUDIT_STORE_SQL_TEXT", True)

    RAG_ENABLED = _env_bool("RAG_ENABLED", True)
    VECTOR_STORE_PATH = os.getenv(
        "VECTOR_STORE_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "vector_index.db"))
    FEEDBACK_DB_PATH = os.getenv(
        "FEEDBACK_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "feedback_memory.db"))
    # Versioned query cache (validated SQL only, never results) and the versioned business-rules registry.
    QUERY_CACHE_ENABLED = _env_bool("QUERY_CACHE_ENABLED", True)
    QUERY_CACHE_PATH = os.getenv("QUERY_CACHE_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "query_cache.db"))
    # Historical questions / SQL / answers as retrieval knowledge (core/rag/history_knowledge.py): the organisation's answered
    # questions of the last HISTORY_LOOKBACK_DAYS days, per tenant and connection, re-validated against the current schema.
    HISTORY_KNOWLEDGE = _env_bool("HISTORY_KNOWLEDGE", True)
    HISTORY_DB_PATH = os.getenv("HISTORY_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "history_knowledge.db"))
    HISTORY_LOOKBACK_DAYS = _env_int("HISTORY_LOOKBACK_DAYS", 365)
    HISTORY_MAX_EXAMPLES = _env_int("HISTORY_MAX_EXAMPLES", 3)
    HISTORY_MAX_SCAN = _env_int("HISTORY_MAX_SCAN", 20000)
    # thresholds chosen on the DEV split of evaluation/rag_knowledge (sentence-model similarity): relevant >= 0.35, unrelated <= 0.22
    HISTORY_MIN_SIMILARITY = _env_float("HISTORY_MIN_SIMILARITY", 0.30)
    HISTORY_RELATIVE_CUTOFF = _env_float("HISTORY_RELATIVE_CUTOFF", 0.80)
    # Company documents (core/rag/company_docs.py): uploaded files chunked, embedded and retrieved per tenant with their source.
    COMPANY_DOCS = _env_bool("COMPANY_DOCS", True)
    COMPANY_DOCS_DB_PATH = os.getenv("COMPANY_DOCS_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "company_docs.db"))
    COMPANY_DOCS_MAX_MB = _env_int("COMPANY_DOCS_MAX_MB", 20)
    COMPANY_DOCS_MAX_CHUNKS = _env_int("COMPANY_DOCS_MAX_CHUNKS", 2000)
    COMPANY_DOCS_MAX_SCAN = _env_int("COMPANY_DOCS_MAX_SCAN", 50000)
    COMPANY_DOCS_MAX_PASSAGES = _env_int("COMPANY_DOCS_MAX_PASSAGES", 3)
    COMPANY_DOCS_MIN_SCORE = _env_float("COMPANY_DOCS_MIN_SCORE", 0.30)
    COMPANY_DOCS_CONTEXT_CHARS = _env_int("COMPANY_DOCS_CONTEXT_CHARS", 1800)
    BUSINESS_RULES_DB_PATH = os.getenv("BUSINESS_RULES_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "business_rules.db"))
    # ADR-002 (Phase 5.4): "single" (default, unchanged: the four files above) or "sharded" (one file per store per tenant under
    # SHARD_ROOT; migrate existing data with scripts/migrate_to_shards.py). Changing the default is the owner's decision.
    STORAGE_LAYOUT = os.getenv("STORAGE_LAYOUT", "single").strip().lower()
    SHARD_ROOT = os.getenv("SHARD_ROOT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "knowledge_shards"))
    # Versioned catalog store (Phase 5.2, ADR-013); per-tenant shards replace this single file in 5.4.
    CATALOG_DB_PATH = os.getenv("CATALOG_DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog_versions.db"))
    # Embeddings are computed in-process (local hashing embedder for the vector index; the bundled MiniLM sentence model for meaning).
    EMBEDDING_PROVIDER = os.getenv("EMBEDDING_PROVIDER", "local").strip().lower()
    LOCAL_EMBEDDING_DIM = _env_int("LOCAL_EMBEDDING_DIM", 512)

    INDEX_SAMPLE_ROWS = _env_int("INDEX_SAMPLE_ROWS", 500)
    INDEX_SAMPLE_VALUES = _env_bool("INDEX_SAMPLE_VALUES", True)
    # Profile sample spread over the whole table (SQLite: every k-th row by rowid) instead of its first rows: time-ordered data
    # shows only its oldest values in the first rows (Understanding stage 2, 2026-11-14).
    PROFILE_SPREAD_SAMPLE = _env_bool("PROFILE_SPREAD_SAMPLE", True)
    # Value sketches (core/rag/profiler.py, 5.8): for tables larger than the row sample, low-cardinality categorical columns get
    # their EXACT value domain and frequencies from one bounded GROUP BY each (read-only, statement timeout, at most
    # VALUE_SKETCH_MAX_COLUMNS columns, only when the table has at most VALUE_SKETCH_MAX_ROWS rows). The first-N row sample misses
    # values that occur only in later rows. Sensitive columns are never sketched. Off by default.
    # Research: internal research notes (not published)
    VALUE_SKETCHES = _env_bool("VALUE_SKETCHES", False)
    # Data-derived semantics (core/rag/data_semantics.py, messy2 2026-11-14): table / column meanings inferred from values,
    # date lifecycles and the relationship graph (never from names); confident data concepts replace name-based readings.
    DATA_SEMANTICS = _env_bool("DATA_SEMANTICS", False)
    # Data-first retrieval (messy2, 2026-11-14): when names carry no evidence (most column names unrecognisable), retrieval
    # never refuses for lack of name matches (a schema of <= RAG_SMALL_SCHEMA_TABLES tables is shown whole), answerability
    # does not decline on missing name evidence, and the model is told to identify columns by their data. Off by default.
    DATA_FIRST_RETRIEVAL = _env_bool("DATA_FIRST_RETRIEVAL", False)
    RAG_SMALL_SCHEMA_TABLES = _env_int("RAG_SMALL_SCHEMA_TABLES", 10)
    # Ten-stage data understanding (core/understanding, 2026-11-13): data-first relationships, roles, kinds, concepts and rules,
    # names only as the last resort; applied to the index with data priority. SQLite.
    DATA_UNDERSTANDING = _env_bool("DATA_UNDERSTANDING", False)
    VALUE_SKETCH_MAX_ROWS = _env_int("VALUE_SKETCH_MAX_ROWS", 1_000_000)   # measured: ~1 s per column per 2M rows (SQLite)
    VALUE_SKETCH_MAX_COLUMNS = _env_int("VALUE_SKETCH_MAX_COLUMNS", 25)
    INDEX_MINMAX_MAX_ROWS = _env_int("INDEX_MINMAX_MAX_ROWS", 2_000_000)
    INDEX_MAX_RELATIONSHIP_PROBES = _env_int("INDEX_MAX_RELATIONSHIP_PROBES", 1000)
    # Indexing jobs: at most INDEX_MAX_WORKERS at once on the host, at most INDEX_TENANT_MAX_CONCURRENCY per organisation.
    INDEX_MAX_WORKERS = _env_int("INDEX_MAX_WORKERS", 2)
    INDEX_TENANT_MAX_CONCURRENCY = _env_int("INDEX_TENANT_MAX_CONCURRENCY", 1)
    # Admission control for background jobs: beyond these, a new job is refused with an explicit "busy" status (0 = unlimited).
    INDEX_MAX_QUEUED = _env_int("INDEX_MAX_QUEUED", 1000)
    INDEX_TENANT_MAX_QUEUED = _env_int("INDEX_TENANT_MAX_QUEUED", 20)
    # ADR-001 process roles (Phase 5.3): "inline" (default, unchanged) runs indexing jobs inside the web process; "worker" records
    # them durably and a separate `python worker.py` process runs them (saved connections only; ad-hoc connections, whose
    # credentials are never stored, stay inline). Heartbeat / staleness of worker jobs in seconds.
    JOB_EXECUTION = os.getenv("DATAPILOT_JOB_EXECUTION", "inline").strip().lower()
    WORKER_HEARTBEAT_SECONDS = _env_float("WORKER_HEARTBEAT_SECONDS", 5.0)
    WORKER_STALE_AFTER_SECONDS = _env_float("WORKER_STALE_AFTER_SECONDS", 60.0)
    INDEX_MAX_COLUMN_DOCS_PER_TABLE = _env_int("INDEX_MAX_COLUMN_DOCS_PER_TABLE", 80)
    SEMANTIC_LLM_ENABLED = _env_bool("SEMANTIC_LLM_ENABLED", True)
    SEMANTIC_LLM_MAX_TABLES = _env_int("SEMANTIC_LLM_MAX_TABLES", 80)
    SCHEMA_CHECK_INTERVAL_SECONDS = _env_int("SCHEMA_CHECK_INTERVAL_SECONDS", 60)
    # AC-EVO-1 schema-version guard: where the engine keeps a cheap schema-change counter (SQLite PRAGMA schema_version), it is
    # compared with the one recorded when the schema was read: at the start of every question (a change -> the schema is read
    # again before anything is generated, instead of waiting for SCHEMA_CHECK_INTERVAL_SECONDS) and right before execution (a
    # change during the question -> nothing is run; the user is asked to ask again). Off by default.
    SCHEMA_VERSION_GUARD = _env_bool("SCHEMA_VERSION_GUARD", False)
    # P-46 (Phase 5.5): namespaces discovered besides the default schema: "all" (every non-system namespace), "default" (only
    # the default schema, the behaviour before 5.5) or a comma list of namespace names.
    DISCOVERY_NAMESPACES = os.getenv("DISCOVERY_NAMESPACES", "all").strip()
    # Phase 5.6 SQL Server (core/engines/mssql.py). Encryption is always on; certificate validation stays on unless the operator
    # explicitly trusts a self-signed server certificate. Windows (integrated) authentication runs as the DATAPILOT process's
    # own Windows identity, so it is off by default. A login with sysadmin / db_owner rights is refused unless allowed, because
    # SQL Server has no per-session read-only mode: least privilege (db_datareader) is the database-level read-only guarantee.
    MSSQL_ODBC_DRIVER = os.getenv("MSSQL_ODBC_DRIVER", "ODBC Driver 17 for SQL Server").strip()
    MSSQL_TRUST_SERVER_CERTIFICATE = _env_bool("MSSQL_TRUST_SERVER_CERTIFICATE", False)
    MSSQL_ALLOW_WINDOWS_AUTH = _env_bool("MSSQL_ALLOW_WINDOWS_AUTH", False)
    MSSQL_ALLOW_PRIVILEGED_LOGIN = _env_bool("MSSQL_ALLOW_PRIVILEGED_LOGIN", False)
    MSSQL_LOGIN_TIMEOUT_SECONDS = _env_int("MSSQL_LOGIN_TIMEOUT_SECONDS", 5)
    # cost gate on SQL Server's own estimate (SHOWPLAN_XML StatementEstRows of the final statement); 0 disables
    MSSQL_MAX_PLAN_ROWS = _env_float("MSSQL_MAX_PLAN_ROWS", 5e7)
    # Phase 5.7 MongoDB (core/engines/mongodb.py, core/mongo_query.py): documents sampled per collection for field discovery and
    # profiling, the reference-probe budget, and the server-side time limit of every read.
    MONGO_SAMPLE_DOCS = _env_int("MONGO_SAMPLE_DOCS", 1000)
    MONGO_MAX_TIME_MS = _env_int("MONGO_MAX_TIME_MS", 15000)
    MONGO_MAX_FIELDS_PER_COLLECTION = _env_int("MONGO_MAX_FIELDS_PER_COLLECTION", 300)
    MONGO_MAX_REFERENCE_PROBES = _env_int("MONGO_MAX_REFERENCE_PROBES", 200)

    RAG_TOP_K = _env_int("RAG_TOP_K", 40)
    RAG_MAX_TABLES = _env_int("RAG_MAX_TABLES", 8)
    # Weight budget of each per-index retrieval cache (number of tables / documents held across all cached indexes; LRU).
    RAG_CACHE_MAX_WEIGHT = _env_int("RAG_CACHE_MAX_WEIGHT", 60000)
    # Precision stage: keep the smallest set of retrieved tables that explains every question concept (core/rag/retriever.py).
    RAG_PRUNE_TO_COVER = _env_bool("RAG_PRUNE_TO_COVER", False)  # off: A/B c5_01 vs c5_02 - costs 2.2 pts SQL correctness
    # Value linking: probe the live data (read-only, parameterised) for values the question names, within this time budget.
    VALUE_LINKING = _env_bool("VALUE_LINKING", True)
    VALUE_LINKING_BUDGET_SECONDS = _env_float("VALUE_LINKING_BUDGET_SECONDS", 1.5)
    # F-24: every internal probe of a *source* database runs read-only with a database-side timeout, and at most this many
    # probe statements run at once against one connection (protects the customer database under concurrent questions).
    SOURCE_PROBE_TIMEOUT_SECONDS = _env_float("SOURCE_PROBE_TIMEOUT_SECONDS", 8.0)
    SOURCE_PROBE_MAX_CONCURRENCY = _env_int("SOURCE_PROBE_MAX_CONCURRENCY", 2)
    # ADR-020: SQLite plans estimated to visit more rows than this are refused before running (schemagraph's calibrated
    # threshold; 0 disables). PostgreSQL keeps MAX_ESTIMATED_COST.
    SQLITE_MAX_PLAN_ROWS = _env_float("SQLITE_MAX_PLAN_ROWS", 1e11)
    # ADR-017 / D2: MySQL and MariaDB are outside the current scope; their implementation is kept and re-enabled with 1.
    LEGACY_ENGINES_ENABLED = _env_bool("DATAPILOT_ENABLE_LEGACY_ENGINES", False)
    # Decline a question that asks FOR an attribute this database does not record (core/answerability.py)
    ANSWERABILITY_CHECK = os.getenv("ANSWERABILITY_CHECK", "1") == "1"
    RAG_CONTEXT_MAX_CHARS = _env_int("RAG_CONTEXT_MAX_CHARS", 14000)
    # OPT-1 (2026-11-27): compact context lines (short types, no per-column confidence, short relationship labels), so the
    # stored code values and more columns fit the same character budget instead of being the first thing cut
    RAG_COMPACT_CONTEXT = _env_bool("RAG_COMPACT_CONTEXT", True)
    # E8 (2026-11-28): the context header names how other tables refer to a table ("other tables refer to it as CR_ACCT_ID
    # (12 tables)"); replay of 70 questions on the DEV1 index: +2 / -0 (within noise, no loss)
    RAG_REFERENCED_AS = _env_bool("RAG_REFERENCED_AS", True)
    # OPT-2 (2026-11-27): contrastive second reading of table meanings while indexing: "generic" (only generic or colliding
    # readings; measured on the RC-26 readings: 70 -> 77 of 100, none lost, 4 min), "every" (each table beside its name-prefix
    # siblings: 78, but it rewrites 98 readings) or "off"
    SEMANTIC_REFINE = os.getenv("SEMANTIC_REFINE", "generic").strip().lower()
    # OPT-5 (2026-11-27): the model reads the stored codes of coded columns once while indexing ("DCL (declined)" in the context)
    CODE_GLOSSARY = _env_bool("CODE_GLOSSARY", False)   # measured: no net gain (E5: -1, E5b: 0 correct, -2 intent); off
    # which readings the context shows: "matched" (only codes whose reading the question names) or "all"
    CODE_GLOSSARY_SHOW = os.getenv("CODE_GLOSSARY_SHOW", "matched").strip().lower()
    RAG_MIN_SIMILARITY = _env_float("RAG_MIN_SIMILARITY", 0.25)
    RAG_LLM_QUERY_EXPANSION = _env_bool("RAG_LLM_QUERY_EXPANSION", True)
    LEGACY_FULL_SCHEMA_MAX_TABLES = _env_int("LEGACY_FULL_SCHEMA_MAX_TABLES", 40)

    FINANCIAL_CHECKS = _env_bool("FINANCIAL_CHECKS", True)
    # E11 (2026-11-28): the mixed-currency check pairs an amount with the currency column sharing its name prefix (BLL_AMT/BLL_CCY)
    FIN_PAIR_CURRENCY = _env_bool("FIN_PAIR_CURRENCY", True)
    SQL_MAX_REPAIR_ATTEMPTS = _env_int("SQL_MAX_REPAIR_ATTEMPTS", 2)
    # Per-question time limit: after it no further self-consistency candidate or repair attempt is started (each step has its own
    # timeout, but 5 candidates x repairs x probes could otherwise add up to many minutes on large databases)
    QUESTION_DEADLINE_SECONDS = _env_float("QUESTION_DEADLINE_SECONDS", 120.0)
    # Deterministic checks for executable-but-wrong SQL (core/sql_semantics_check.py): fan-out totals, filters not in the question.
    SQL_SEMANTIC_CHECKS = _env_bool("SQL_SEMANTIC_CHECKS", True)
    # I1 date scope and date-role checks (core/planning/date_scope.py; WrenAI date-window reader). Off by default; when on, a
    # question that names a period gets its date column checked against evidence and its date range against the period.
    # DATE_SCOPE_TRACE_PATH (optional, evaluation only) appends one JSON line per decision.
    DATE_SCOPE_CHECKS = _env_bool("DATE_SCOPE_CHECKS", False)
    # Temporal-intent warnings (core/planning/temporal_checks.py): requested time grain, requested period / range, date filters
    # the question did not ask for, grain words that name a column or category. WARNINGS ONLY: never blocks, rewrites or
    # repairs SQL. Off by default. Research: internal research notes (not published)
    TEMPORAL_INTENT_CHECKS = _env_bool("TEMPORAL_INTENT_CHECKS", False)
    # Data-first discovery engines (core/discovery; SQLite only; design internal design notes (not published)).
    # DISCOVERY_ENGINE: references without declared foreign keys (composite keys, self-references, alternate keys, joint decision
    # over candidate parents with confirmed / probable / ambiguous / unestablished / rejected classes; a reference is confirmed only
    # when the data rules out a coincidental containment) replace weaker existing inferences for the columns it evaluates.
    # TEMPORAL_ENGINE: date-column roles from the data in the prompt; when DATE_SCOPE_CHECKS is on, its role resolution uses the
    # engine where the data evidence is decisive (it does not turn the check on). Both off by default; independent of DATA_UNDERSTANDING.
    DISCOVERY_ENGINE = _env_bool("DISCOVERY_ENGINE", False)
    TEMPORAL_ENGINE = _env_bool("TEMPORAL_ENGINE", False)
    # Join paths (Root Cause A, P2): only declared, human-confirmed and STRONG inferred relationships (engine 'confirmed', existing
    # inference tier 'strong') are join paths in the retrieved context; weaker inferred relationships are listed as hypotheses, and a
    # generated join on one is a repair finding on the first attempt (its answer then states the uncertainty). Applies with the
    # discovery engine on or off. JOIN_PATHS_STRONG_ONLY=false restores the previous behaviour (every non-ambiguous inference).
    JOIN_PATHS_STRONG_ONLY = _env_bool("JOIN_PATHS_STRONG_ONLY", True)
    # Answer-evidence record (core/answer_evidence.py): retrieval context, business rules shown, every SQL attempt with its check
    # and execution outcome, warning sources, final outcome. OBSERVABILITY ONLY: no change to SQL, execution, warnings or
    # answers; returned on PipelineResult.evidence (not serialized by the HTTP API), never stored. Off by default.
    ANSWER_EVIDENCE_CAPTURE = _env_bool("ANSWER_EVIDENCE_CAPTURE", False)
    # Business-rule enforcement (core/rule_enforcement.py): VALIDATED rules with a typed declaration (status scope, date role,
    # measure) whose term the question uses are checked against the generated SQL. A violation on the first SQL is a repair hint
    # (like the other heuristic findings); one that remains is a "Check this answer" warning. Never blocks. Off by default.
    # Research and offline evaluation: internal research notes (not published)
    BUSINESS_RULE_CHECKS = _env_bool("BUSINESS_RULE_CHECKS", False)
    DATE_SCOPE_TRACE_PATH = os.getenv("DATE_SCOPE_TRACE_PATH", "").strip()
    # Execution-guided self-consistency: SQL candidates per question (1 = off) and the sampling temperature of the extra ones.
    SQL_CANDIDATES = _env_int("SQL_CANDIDATES", 5)
    # OPT-4 (2026-11-27): schema linking before SQL generation (S60 replay: +7 / -2 correct over OPT-1, no added latency)
    SQL_SCHEMA_LINKING = _env_bool("SQL_SCHEMA_LINKING", True)
    SQL_LINK_MIN_TABLES = _env_int("SQL_LINK_MIN_TABLES", 5)
    # E10 (2026-11-28): a stored code that abbreviates question words (EML 'email', DCL 'declined') counts as asked for
    SQL_GROUND_ABBREVIATIONS = _env_bool("SQL_GROUND_ABBREVIATIONS", True)
    # E12 (2026-11-28): a join that no discovered relationship supports is accepted when the data (unique key, >= 98 % of values
    # contained) and a shared name part show it is a reference
    SQL_JOIN_DATA_CHECK = _env_bool("SQL_JOIN_DATA_CHECK", True)
    SQL_CANDIDATE_TEMPERATURE = _env_float("SQL_CANDIDATE_TEMPERATURE", 0.7)
    # Adaptive self-consistency (OFF by default since 2026-11-15): when on, the extra candidates are skipped for a first SQL that
    # passed every check. That loses the vote's main benefit - correcting a first answer that passes the checks but is wrong
    # (tests/test_sql_semantics_check.py::test_self_consistency_vote) - so the default is to vote, with an exact early stop.
    SQL_CANDIDATES_ADAPTIVE = _env_bool("SQL_CANDIDATES_ADAPTIVE", False)
    # Questions about the database itself (tables, columns, purpose) are answered from the visible catalog (core/catalog_answer.py).
    CATALOG_ANSWERS = _env_bool("CATALOG_ANSWERS", True)
    # Questions that ask for several separate results are split into self-contained parts, each answered on its own
    # (core/planning/decompose.py); at most this many parts.
    MULTI_PART_QUESTIONS = _env_bool("MULTI_PART_QUESTIONS", True)
    # Deterministic split forms (separate breakdowns, opposite rankings) before the model is asked, and rejection of split "parts"
    # written as SQL (core/planning/decompose.py). Off restores the model-only split.
    MULTI_PART_RULES = _env_bool("MULTI_PART_RULES", True)
    # A question asking for "<entity> name / title" whose table the final SQL never reads (and nothing read holds a copy) is a
    # certain finding on every attempt (core/sql_semantics_check.requested_entity_certain_findings); off keeps the soft first-attempt
    # check only.
    REQUESTED_ENTITY_STRICT = _env_bool("REQUESTED_ENTITY_STRICT", True)
    MULTI_PART_MAX = _env_int("MULTI_PART_MAX", 4)
    # Narration sees every returned row up to this many (plus column statistics), and is checked against the result afterwards.
    NARRATION_MAX_ROWS = _env_int("NARRATION_MAX_ROWS", 40)
    # Seed of the first sampled candidate (candidate i uses seed + i): the same question, context and model give the same
    # candidates, so answers and benchmark runs are reproducible. A negative value samples without a seed.
    SQL_CANDIDATE_SEED = _env_int("SQL_CANDIDATE_SEED", 1)
    EXPLAIN_VALIDATION = _env_bool("EXPLAIN_VALIDATION", True)
    MAX_ESTIMATED_COST = _env_float("MAX_ESTIMATED_COST", 0)
