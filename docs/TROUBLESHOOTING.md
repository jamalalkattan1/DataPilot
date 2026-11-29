# Troubleshooting

Start with the two built-in checks:

```bash
python scripts/check_llm.py                 # is the local model reachable and answering?
curl http://127.0.0.1:5003/api/health       # is DataPilot up? (app db, audit chain, vector store, model)
```

## Installation

| Symptom | Cause and fix |
|---|---|
| `py` / `python` not found (Windows) | Install Python 3.12 from python.org and tick *Add python.exe to PATH*, or pass `-Python C:\path\to\python.exe` to `setup.ps1` |
| `running scripts is disabled on this system` | Run scripts as shown: `powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1`. This applies to that one run only |
| `Python 3.x is outside the supported range` | Install 3.12 (or 3.11 / 3.13). `-AllowUnsupportedPython` / `ALLOW_UNSUPPORTED_PYTHON=1` let you try anyway |
| pip: `CERTIFICATE_VERIFY_FAILED` | Antivirus HTTPS scanning or a company proxy re-signs traffic with its own root certificate. Windows: `setup.ps1 -SystemTrustStore`. Other systems: `pip install --use-feature=truststore -r requirements-dev.txt`. Do not disable certificate verification |
| pip: `WinError 10054`, timeouts | Transient network reset. Re-run the setup script; finished packages are kept |
| `error: Microsoft Visual C++ 14.0 is required` | A package had no wheel for your Python version. Use Python 3.12 (wheels exist for every dependency) |
| `ensurepip is not available` (Debian/Ubuntu) | `sudo apt install python3-venv` (or `python3.12-venv`) |

## Starting

| Symptom | Cause and fix |
|---|---|
| `Address already in use` / port 5003 busy | Another DataPilot (or program) uses the port. Stop it, or start with another port (`start.ps1 -Port 5010`, `PORT=5010 bash scripts/unix/start.sh`) |
| `FLASK_SECRET_KEY must be set to a random value of at least 24 characters in production` | Production refuses weak secrets. Set a long random value in the environment or `.env` |
| `Refusing to start the development server with debug mode on '0.0.0.0'` | By design: the Flask debugger must never be reachable from the network. Use `serve.py` behind a proxy ([DEPLOYMENT.md](DEPLOYMENT.md)) |
| `Refusing to listen on ... with DATAPILOT_BEHIND_PROXY=1` | By design: with proxy mode on, the app must listen on `127.0.0.1` |
| Saved connections suddenly fail to decrypt | `FLASK_SECRET_KEY` (or `DATAPILOT_MASTER_KEY`) changed. Restore the previous key, or add it to `DATAPILOT_MASTER_KEY_PREVIOUS` |
| *Create an account* says registration is closed | `ALLOW_SELF_REGISTRATION=false` (the default in production). An administrator creates accounts under *Admin* |

## Local model

| Symptom | Cause and fix |
|---|---|
| `check_llm.py`: runtime not reachable | Start Ollama (the tray app on Windows/macOS, `ollama serve` on Linux) and check `LLM_BASE_URL` (default `http://127.0.0.1:11434`) |
| `model ... not found` | `ollama pull qwen2.5-coder:7b`, or set `LLM_MODEL` to a model you have (`ollama list`) |
| `not a local endpoint` | `LLM_BASE_URL` points outside the machine or private network. By design only local endpoints are used. For an inference server on your network, add its host to `LOCAL_LLM_ALLOWED_HOSTS` |
| Answers take minutes / time out | CPU-only inference. Use a smaller model (`qwen2.5-coder:3b`), lower `SQL_CANDIDATES`, raise `LLM_TIMEOUT_SECONDS`, or use a GPU |
| `context_overflow`: the prompt is larger than the server's context window | The schema context exceeds `LLM_NUM_CTX`. Raise it (more memory), or ask about fewer tables at once |
| Cloud API keys reported as *ignored* | Expected: DataPilot never uses cloud AI; the keys are listed so you know they have no effect |

## Databases

| Symptom | Cause and fix |
|---|---|
| SQL Server: `Data source name not found` | Install Microsoft ODBC Driver 17/18 and set `MSSQL_ODBC_DRIVER` to its exact name |
| SQL Server: certificate error | Install a certificate the client trusts. For a known self-signed server only: `MSSQL_TRUST_SERVER_CERTIFICATE=true` |
| SQL Server: login refused as privileged | Use a `db_datareader` login ([DATABASES.md](DATABASES.md#microsoft-sql-server)) |
| MongoDB / SQL Server option missing or *needs the 'pymongo' package* | `pip install -r requirements-optional.txt` |
| `Database host ... resolves to a blocked address range` / `is not in the allowed address ranges` | The host resolves to a denied range (`DATAPILOT_DB_HOST_DENY`) or outside `DATAPILOT_DB_HOST_ALLOW` |
| A question is refused as too expensive | The query plan exceeds the cost limit. Add a filter (date range, category) or ask for an aggregate |
| `Only read-only SELECT queries are allowed` | By design. DataPilot never modifies data |
| Indexing a large database is slow | See [DATABASES.md](DATABASES.md#large-schemas); consider `DATAPILOT_JOB_EXECUTION=worker` |

## Known limitations

- **Accuracy:** about two in three answers are exactly right on a large, complex schema with the default 7B model
  ([EVALUATION.md](EVALUATION.md)). Check the SQL and rows for important decisions.
- **Engines:**
  - SQL Server and MongoDB are covered by automated tests with in-memory driver stand-ins only, not live servers.
  - MySQL/MariaDB are implemented but outside the current scope and off by default.
  - Oracle is not supported.
- **Scaling:** rate limits and metrics are per process. Run one web process per host, or add a shared limiter in front.
- **Answer languages:** answers and the UI are in English. Questions in other languages depend on the model and are not
  evaluated.
- **Security review:** there has been no independent penetration test.
- **Code health:** some modules are very large (`app.py`, `core/sql_semantics_check.py`, `core/text_to_sql.py`), and a lint
  clean-up backlog remains (see [DEVELOPMENT.md](DEVELOPMENT.md#lint)).

Still stuck? Open an issue with your OS, Python version, the command you ran and the error text. Remove passwords, host
names and any data first.
