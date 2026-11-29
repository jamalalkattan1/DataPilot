# Architecture

DataPilot is a single Python web application (Flask) with a browser front end in plain HTML, CSS and JavaScript. It keeps
its own state in local SQLite files, talks to your databases read-only, and talks to a local model server (Ollama).

## Components

```mermaid
flowchart TB
    subgraph Browser
        UI[Web UI<br/>templates/ + static/js]
    end
    subgraph DataPilot["DataPilot process (app.py / serve.py)"]
        API[HTTP API and pages<br/>app.py]
        SEC[Security layer<br/>auth, mfa, sso, rbac, security, audit]
        PIPE[Question pipeline<br/>text_to_sql, llm_engine, sql_validator,<br/>sql_semantics_check, sql_repairs, safety]
        RAG[Understanding and retrieval<br/>core/rag, core/understanding,<br/>core/discovery, core/catalog, core/packs]
        PROT[Data protection<br/>data_protection, financial_checks]
        ENG[Database engines<br/>db_connector, core/engines]
        KNOW[Knowledge and learning<br/>feedback, approvals, business_rules,<br/>history and company documents]
    end
    subgraph Local["Local state (SQLite files)"]
        APPDB[(app_data.db)]
        VEC[(vector_index.db)]
        AUD[(audit_chain.db)]
        KDB[(knowledge stores)]
    end
    OLL[[Ollama<br/>local model]]
    DBS[(Your databases<br/>SQLite, PostgreSQL,<br/>SQL Server, MongoDB)]

    UI <--> API
    API --> SEC --> PIPE
    PIPE --> RAG
    PIPE --> OLL
    PIPE --> ENG --> DBS
    PIPE --> PROT
    RAG --> VEC
    RAG --> ENG
    KNOW --> KDB
    PIPE --> KNOW
    SEC --> APPDB
    SEC --> AUD
```

| Folder / file | Responsibility |
|---|---|
| `app.py` | routes (pages and `/api/*`), request handling, wiring |
| `serve.py`, `worker.py` | production server (waitress); optional background indexing worker |
| `config.py`, `models.py` | settings; application database models (SQLAlchemy) |
| `core/auth.py`, `mfa.py`, `sso.py`, `password_reset.py` | sign-in, TOTP 2FA with recovery codes, OIDC, resets |
| `core/rbac.py`, `db_access.py`, `access_tickets.py` | roles and permissions, per-database grants, access requests |
| `core/security.py`, `safety.py`, `audit.py` | headers, CSRF, rate limits, secret redaction, hash-chained audit |
| `core/crypto_utils.py`, `kms.py` | encryption of stored secrets, key rotation, optional AWS KMS |
| `core/db_connector.py`, `core/engines/` | connections, schema introspection, read-only execution per engine; `mongo_query.py` for pipelines |
| `core/rag/` | indexer, vector store, retriever, relationships, value linking, semantics, bundled sentence model |
| `core/understanding/`, `discovery/`, `catalog/`, `packs/` | table and column meaning, relationship discovery, schema versions, industry vocabularies |
| `core/text_to_sql.py`, `llm_engine.py`, `llm_providers.py`, `local_models.py` | prompt building, candidate generation, local providers, concurrency |
| `core/sql_validator.py`, `sql_semantics_check.py`, `sql_repairs.py`, `sql_postprocess.py`, `sql_cost.py` | validation, semantic checks, repair, cost gate |
| `core/data_protection.py`, `financial_checks.py` | masking, aggregate-only roles, currency rules |
| `core/planning/` | date windows (adapted from WrenAI, Apache-2.0) and date scope |
| `core/dashboard.py`, `answer_summary.py`, `export_utils.py` | charts, written summaries, CSV/Excel/PDF |
| `templates/`, `static/` | the web interface |

## Life of a question

```mermaid
sequenceDiagram
    autonumber
    actor P as Person
    participant A as DataPilot
    participant I as Local index
    participant M as Ollama (local)
    participant D as Database
    P->>A: question (session, CSRF token)
    A->>A: authenticate, 2FA, rate limit, role + grant check
    A->>I: retrieve tables, columns, values, rules, past answers
    A->>D: value linking probes (read-only, time-limited)
    A->>M: prompt with question + relevant schema
    M-->>A: SQL candidates
    A->>A: validate each: single read-only SELECT, blocked functions,<br/>semantic checks, cost estimate
    alt no valid candidate
        A->>M: repair with the validator's reason (bounded)
    end
    A->>D: execute (read-only transaction, timeout, row cap)
    D-->>A: rows
    A->>A: masking / aggregate-only rules, financial checks
    A->>A: summary, chart, audit record, conversation history
    A-->>P: answer + SQL + rows + chart
```

Refusals are explicit. A question that cannot be answered from the schema, a write attempt, or a query that is too
expensive is answered with a reason; DataPilot does not guess.

## Indexing a database

When a connection is opened or saved, DataPilot builds an index for it:

1. **Introspect:** tables, columns, types, keys, schemas or namespaces (or, for MongoDB, collections and sampled fields).
2. **Profile:** sample rows and values (`INDEX_SAMPLE_ROWS`), detect codes, units, dates, money and identifiers.
3. **Understand:** infer table roles (activity, reference list, bridge, ...), column meanings and relationships. Declared
   foreign keys are used first, then data-based evidence, never names alone. Industry packs add vocabulary.
4. **Optionally describe:** the local model writes short table descriptions (`SEMANTIC_LLM_ENABLED`).
5. **Embed:** semantic cards are embedded with the bundled MiniLM model and stored in `vector_index.db`.

The index belongs to the connection. For a saved connection, one index is shared by everyone granted access: only its
owner (or an expert) rebuilds it, and readers never trigger indexing. Schema changes are detected and the index is
refreshed incrementally.

## Multi-tenancy

- Every record carries an organisation (tenant) ID.
- Queries for connections, conversations, indexes, caches and learned knowledge are always scoped to the caller's
  organisation.
- Shared learned knowledge lives in a tenant-owned namespace, so a correction made in one organisation can never be read
  in another.
- The test suite contains adversarial isolation tests (`tests/test_isolation_adversarial.py`,
  `tests/test_tenancy_security.py`, `tests/test_cache_isolation.py`).

## Storage

All of DataPilot's own state is in SQLite files; [CONFIGURATION.md](CONFIGURATION.md#where-datapilot-keeps-its-data) lists
them. The application database uses WAL mode with a busy timeout so the web server and the worker can share it.
`STORAGE_LAYOUT=sharded` splits the knowledge stores per organisation (`scripts/migrate_to_shards.py`).
