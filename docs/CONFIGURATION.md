# Configuration

DataPilot reads its settings from the **process environment** and from a **`.env` file** in the project folder.
`.env.example` lists every common setting with a comment. The setup scripts copy it to `.env` with a random secret key.
`.env` is never committed (see `.gitignore`).

If a variable is set in both the environment and `.env`, **the environment wins**. Set `DATAPILOT_DOTENV_OVERRIDE=true` to
make `.env` win instead.

## The essentials

| Setting | Default | What to know |
|---|---|---|
| `FLASK_SECRET_KEY` | `dev-secret-change-me` | Signs session cookies. In development it also derives the key that encrypts saved database passwords. **Set a long random value.** Production refuses to start with a short or default value. Changing it later makes saved connection passwords unreadable unless `DATAPILOT_MASTER_KEY` is used (below) |
| `DATAPILOT_ENV` | `development` | `production` turns on secure cookies, turns off self-registration by default, requires SMTP for password resets, and refuses weak secrets |
| `PORT` / `DATAPILOT_HOST` | `5003` / `127.0.0.1` | where the app listens. Keep `127.0.0.1` unless a reverse proxy is in front ([DEPLOYMENT.md](DEPLOYMENT.md)) |
| `LLM_MODEL` | `qwen2.5-coder:7b` | local model ([LOCAL_AI.md](LOCAL_AI.md)) |
| `MAX_RESULT_ROWS` | `500` | most rows any query returns |
| `QUERY_TIMEOUT_SECONDS` | `15` | longest time a query may run on your database |

## Organisations and accounts

DataPilot is multi-tenant. Every account belongs to an **organisation** (shown as *workspace*), and connections,
indexes, conversations and learned knowledge are isolated per organisation.

| Setting | Default | Meaning |
|---|---|---|
| `ALLOW_SELF_REGISTRATION` | `true` in development, `false` in production | whether the *Create an account* page works |
| `SELF_REGISTRATION_MODE` | `join` | `join`: a new account joins an existing organisation as a Normal User; the very first account creates the organisation and becomes its administrator. `own_workspace`: every new account gets its own organisation |
| `SELF_REGISTRATION_TENANT` | empty | with `join`, the organisation's slug (default: the oldest organisation) |
| `SELF_REGISTRATION_ROLE` | `business_user` | role given to self-registered accounts |
| `LOGIN_MAX_FAILURES` / `LOGIN_WINDOW_SECONDS` | `5` / `900` | sign-in lockout window |

**Access levels** (set by an administrator under *Admin → Users*) map to built-in roles:

| Access level | Roles | Can |
|---|---|---|
| Normal User | `business_user` | ask questions on databases granted to them |
| Expert | `data_engineer`, `data_analyst` | also manage connections and indexing, see query details, export, approve corrections |
| Admin | `bank_admin` | also manage users, roles, organisation settings and policies; read the audit log |

Further built-in roles (`security_admin`, `auditor`, `data_steward`, `read_only`) and custom roles can be assigned through
the API. A **platform administrator** (`scripts/create_platform_admin.py`) manages organisations only and has no access to
any organisation's data.

**Two-factor sign-in:** each person enables it under *Account*. An administrator can require it for everyone under *Admin →
Organisation settings*.

**Single sign-on (OIDC):** an organisation administrator configures the issuer, client ID and client secret with
`POST /api/admin/sso`. The secret is stored encrypted. Sign-in then starts at `/api/auth/sso/<organisation-slug>/start`.

## Password reset

| Setting | Meaning |
|---|---|
| `PASSWORD_RESET_DELIVERY` | `outbox` (development default) writes reset e-mails as `.eml` files to `instance/outbox/`. `smtp` sends them (production default) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_STARTTLS`, `SMTP_FROM` | your mail server |
| `PUBLIC_BASE_URL` | address used in the e-mailed link, e.g. `https://datapilot.example.org` |
| `PASSWORD_RESET_TTL_MINUTES` | link lifetime (default 30) |
| `SUPPORT_EMAIL` | where database-access requests are addressed; empty = the organisation's admins and experts |

## Keys and encryption

| Setting | Meaning |
|---|---|
| `DATAPILOT_MASTER_KEY` | Master key for encrypting saved credentials (per-organisation keys derived with HKDF). **Set this in production.** It decouples encryption from `FLASK_SECRET_KEY` |
| `DATAPILOT_MASTER_KEY_PREVIOUS` | comma-separated old master keys during rotation |
| `AUDIT_HMAC_KEY` | key of the audit hash chain (defaults to `FLASK_SECRET_KEY`) |
| `DATAPILOT_KMS_PROVIDER=aws`, `DATAPILOT_KMS_KEY_ID`, `AWS_REGION` | optional AWS KMS envelope encryption (needs `boto3`) |

In production, put keys in the service's environment or a secrets manager rather than in `.env`.

## Query safety and quality

| Setting | Default | Meaning |
|---|---|---|
| `SQL_CANDIDATES` | `5` (`.env.example`) | SQL candidates generated per question; the best validated one is executed |
| `SQL_MAX_REPAIR_ATTEMPTS` | `2` | repair rounds after a validation or execution error |
| `SQL_SEMANTIC_CHECKS` | `true` | semantic checks of generated SQL (wrong joins, grain, missing filters) |
| `FINANCIAL_CHECKS` | `true` | refuse sums of money across currencies without grouping by currency |
| `EXPLAIN_VALIDATION` | `true` | let the database plan the query before running it |
| `MAX_ESTIMATED_COST` | `0` | PostgreSQL planner-cost limit (0 = off). SQLite and SQL Server have their own plan-row limits |
| `MAX_QUESTION_CHARS` | `2000` | longest accepted question |
| `RATE_LIMIT_*` | on | per-process request limits for sign-in, questions and everything else |

## Indexing and retrieval

| Setting | Default | Meaning |
|---|---|---|
| `RAG_ENABLED` | `true` | semantic index of each database |
| `INDEX_SAMPLE_ROWS` | `500` | rows sampled per table for profiling |
| `INDEX_SAMPLE_VALUES` | `true` | `false` keeps sample values out of embeddings and prompts |
| `SEMANTIC_LLM_ENABLED` | `true` | let the local model describe tables during indexing |
| `SCHEMA_CHECK_INTERVAL_SECONDS` | `60` | how often a schema change is detected |
| `DATAPILOT_JOB_EXECUTION` | `inline` | `worker`: indexing of saved connections runs in a separate `python worker.py` process |

## Database connections

| Setting | Meaning |
|---|---|
| `DATAPILOT_DB_HOST_DENY` | CIDRs database hosts may never resolve to (default blocks link-local and cloud metadata addresses) |
| `DATAPILOT_DB_HOST_ALLOW` | if set, every database host must resolve inside these CIDRs |
| `MSSQL_ODBC_DRIVER` | `ODBC Driver 17 for SQL Server` by default |
| `MSSQL_TRUST_SERVER_CERTIFICATE` | `false`. Set `true` only for a known self-signed server certificate |
| `MSSQL_ALLOW_WINDOWS_AUTH`, `MSSQL_ALLOW_PRIVILEGED_LOGIN` | both `false`; see [DATABASES.md](DATABASES.md) |
| `MONGO_MAX_TIME_MS` | server-side time limit of every MongoDB read |
| `DATAPILOT_ENABLE_LEGACY_ENGINES` | `1` re-enables MySQL / MariaDB |

## Where DataPilot keeps its data

By default these files are created **in the project folder** on first start. They are all ignored by Git.

| File / folder | Contents | Setting to move it |
|---|---|---|
| `app_data.db` | accounts, password hashes, MFA secrets, organisations, saved connections (encrypted passwords), conversations, grants | `DATAPILOT_APP_DB` |
| `vector_index.db` | the semantic index of each database | `VECTOR_STORE_PATH` |
| `audit_chain.db`, `audit_log.jsonl` | the audit trail | `AUDIT_DB_PATH`, `AUDIT_LOG_PATH` |
| `feedback_memory.db`, `history_knowledge.db`, `business_rules.db`, `company_docs.db` | learned and company knowledge | `FEEDBACK_DB_PATH`, `HISTORY_DB_PATH`, `BUSINESS_RULES_DB_PATH`, `COMPANY_DOCS_DB_PATH` |
| `query_cache.db`, `catalog_versions.db` | caches and schema history | `QUERY_CACHE_PATH`, `CATALOG_DB_PATH` |
| `uploaded_sqlite/` | uploaded SQLite files | — |
| `instance/` | profile pictures, password-reset outbox, production run files | `AVATAR_DIR`, `PASSWORD_RESET_OUTBOX_DIR` |

These files contain personal data and credentials (encrypted, but still sensitive). Keep them out of shared folders, back
them up together, and restrict who can read them. On a server, point the paths at a dedicated data directory owned by the
service account.
