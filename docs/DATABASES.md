# Connecting databases

DataPilot only **reads** your data. Every query is validated as a single read-only statement and run with a timeout and a
row cap. Still, the strongest protection is a **database account that can only read**: please give DataPilot one.

Connections are made under **Database connections**:
1. Choose the type and enter the details.
2. Optionally tick **Save this connection**. A saved connection can be reopened, shared with other people through
   per-database grants, and keeps its index.
3. Saved passwords are stored encrypted.

## SQLite

- Upload a `.db`, `.sqlite` or `.sqlite3` file (up to `MAX_UPLOAD_MB`, default 100 MB).
- DataPilot opens it with `PRAGMA query_only = ON` and a query cost gate that refuses plans estimated to visit too many
  rows.
- Try it with `sample_databases/demo_company.db`, a synthetic database you can regenerate with
  `python sample_databases/create_sample_db.py`.

## PostgreSQL

Fields: host, port (5432), database, user, password. The driver (`psycopg2-binary`) is installed by default.

Each query runs in a `READ ONLY` transaction with a `statement_timeout`. Recommended account:

```sql
CREATE ROLE datapilot_reader LOGIN PASSWORD '<a strong password>';
GRANT CONNECT ON DATABASE yourdb TO datapilot_reader;
GRANT USAGE ON SCHEMA public TO datapilot_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO datapilot_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO datapilot_reader;
```

Every non-system schema is discovered by default (`DISCOVERY_NAMESPACES=all`).

## Microsoft SQL Server

> SQL Server and MongoDB support was checked against real servers during development. The automated tests cover them
> with in-memory stand-ins for the drivers only, so please report any problem with a real server.

Requirements:
- `pip install pyodbc`;
- Microsoft **ODBC Driver 17 or 18 for SQL Server** for your operating system. For driver 18, set
  `MSSQL_ODBC_DRIVER=ODBC Driver 18 for SQL Server`.

Fields: host, port (1433), database, user, password.

- **Encryption is always requested.** The server certificate is validated. `MSSQL_TRUST_SERVER_CERTIFICATE=true` accepts a
  self-signed certificate; use it only when you know the server.
- **SQL Server has no read-only session mode**, so DataPilot checks the login at connect time and **refuses logins with
  `sysadmin` or `db_owner` rights** (override: `MSSQL_ALLOW_PRIVILEGED_LOGIN=true`, not recommended). Use a login that is
  only in `db_datareader`:

  ```sql
  CREATE LOGIN datapilot_reader WITH PASSWORD = '<a strong password>';
  USE yourdb;
  CREATE USER datapilot_reader FOR LOGIN datapilot_reader;
  ALTER ROLE db_datareader ADD MEMBER datapilot_reader;
  ```

- **Windows (integrated) authentication** would run as DataPilot's own Windows account, so it is off by default
  (`MSSQL_ALLOW_WINDOWS_AUTH=true` to allow).
- Plans estimated above `MSSQL_MAX_PLAN_ROWS` rows are refused before they run.

## MongoDB

Requirement: `pip install pymongo`.

Fields: host, port (27017), database, user, password. The user authenticates against the named database.

DataPilot samples documents to discover fields (`MONGO_SAMPLE_DOCS`, default 1000 per collection). Questions are answered
with **aggregation pipelines**, not SQL. Pipelines are validated (no stages that write, such as `$out` or `$merge`) and run
with `maxTimeMS` (`MONGO_MAX_TIME_MS`). Give DataPilot a user with the built-in `read` role on that database only:

```javascript
use yourdb
db.createUser({ user: "datapilot_reader", pwd: "<a strong password>", roles: [{ role: "read", db: "yourdb" }] })
```

## MySQL and MariaDB (outside the current scope)

These engines are fully implemented and tested in CI, but are outside the project's current support scope. They are
hidden unless `DATAPILOT_ENABLE_LEGACY_ENGINES=1`. Sessions run with `SET SESSION TRANSACTION READ ONLY`.

## Network safety (SSRF guard)

Users with permission to add connections choose the host. DataPilot refuses hosts that resolve to link-local or
cloud-metadata addresses by default (`DATAPILOT_DB_HOST_DENY`). On a shared server, also:
- deny your internal admin networks (e.g. add `127.0.0.0/8` if no database runs on the DataPilot host);
- or set an allow-list with `DATAPILOT_DB_HOST_ALLOW`.

## Large schemas

Indexing time grows with the number of tables and with `SEMANTIC_LLM_ENABLED` (one model call per table, up to
`SEMANTIC_LLM_MAX_TABLES`). For very large databases:
- grant DataPilot access only to the schemas people need;
- or set `DISCOVERY_NAMESPACES` to a comma-separated list of schemas.
