# Installing DataPilot

This guide takes you from nothing to a running DataPilot on **Windows**, **Linux** or **macOS**.

**What runs where:**
- Everything runs on your computer: DataPilot (a Python web app), the language model (Ollama) and the small databases
  DataPilot keeps for itself (accounts, indexes, conversations).
- The internet is needed only to download Python packages and the model, once.
- Your own databases can be local files (SQLite) or servers you can reach (PostgreSQL, SQL Server, MongoDB).

## 1. Prerequisites

| What | Why | Get it |
|---|---|---|
| **Python 3.11, 3.12 or 3.13** | runs DataPilot (3.12 recommended; CI tests 3.11 and 3.12) | [python.org](https://www.python.org/downloads/). On Windows, tick *Add python.exe to PATH*. On macOS, `brew install python@3.12`. On Ubuntu/Debian, `sudo apt install python3 python3-venv` |
| **Ollama** | runs the language model locally | [ollama.com/download](https://ollama.com/download) |
| **Git** | to clone the repository (or download the ZIP from GitHub) | [git-scm.com](https://git-scm.com/downloads) |
| Disk | ~1 GB for DataPilot and its packages, ~4.7 GB for the default model | |
| Memory | 16 GB RAM recommended for the default 7B model (8 GB works with a smaller model, see [LOCAL_AI.md](LOCAL_AI.md)) | |

Optional, only if you use them:
- **Microsoft ODBC Driver 17 or 18 for SQL Server**, for SQL Server connections.
- A MongoDB or PostgreSQL server.
- **VS Code**, for development.

## 2. Get the code

```bash
git clone https://github.com/jamalalkattan1/DataPilot.git
cd DataPilot
```

## 3. Install

### Windows (PowerShell)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1
```

The script:
- picks Python 3.12, 3.11 or 3.13 (in that order) and creates `.venv`;
- installs `requirements-dev.txt` (the application plus test tools);
- creates `.env` with a random `FLASK_SECRET_KEY`. An existing `.env` is never changed.

Useful options:

| Option | Effect |
|---|---|
| `-Python C:\Path\to\python.exe` | use a specific interpreter |
| `-VenvDir .venv2` | install into another folder |
| `-SystemTrustStore` | pip verifies HTTPS with the Windows certificate store. Needed when antivirus HTTPS scanning or a company proxy re-signs traffic and pip reports `CERTIFICATE_VERIFY_FAILED` |
| `-CreatePlatformAdmin` | also create a *platform* administrator (only for hosting several organisations; see [CONFIGURATION.md](CONFIGURATION.md#organisations-and-accounts)) |

### Linux and macOS

```bash
bash scripts/unix/setup.sh
```

To use a specific interpreter: `PYTHON=python3.12 bash scripts/unix/setup.sh`. The script creates `.env` with a random
secret and permissions `600`.

### Manual installation (any platform)

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Linux/macOS:  source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt        # the application
pip install -r requirements-dev.txt    # optional: tests and lint
cp .env.example .env                    # Windows: copy .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # paste the output as FLASK_SECRET_KEY in .env
```

### Optional drivers and features

```bash
pip install -r requirements-optional.txt     # or pick single lines from it
```

| Package | Enables |
|---|---|
| `pymongo` | MongoDB connections |
| `pyodbc` | SQL Server connections. Also install Microsoft's *ODBC Driver 17 or 18 for SQL Server* for your OS; for driver 18 set `MSSQL_ODBC_DRIVER=ODBC Driver 18 for SQL Server` in `.env` |
| `pypdf` | PDF company documents |
| `boto3` | AWS KMS envelope encryption of keys (`DATAPILOT_KMS_PROVIDER=aws`) |

## 4. Set up the local model

```bash
ollama pull qwen2.5-coder:7b
```

Then check that DataPilot can reach it. This only talks to the local Ollama.

```bash
# Windows:      .venv\Scripts\python scripts\check_llm.py
# Linux/macOS:  .venv/bin/python scripts/check_llm.py
```

A working setup ends with `"ok": true`. The model, other model sizes and hardware notes are covered in
[LOCAL_AI.md](LOCAL_AI.md).

## 5. Start DataPilot

| | Command |
|---|---|
| Windows | `powershell -ExecutionPolicy Bypass -File scripts\windows\start.ps1` |
| Linux / macOS | `bash scripts/unix/start.sh` |
| Any (manual) | `python serve.py` with the virtual environment active |

These commands start the production-grade **waitress** server on `http://127.0.0.1:5003`, which is reachable only from your
computer. To use another port: `start.ps1 -Port 5010`, or `PORT=5010 bash scripts/unix/start.sh`.

**Development mode** (`start.ps1 -Dev`, `start.sh --dev` or `python app.py`) runs Flask's development server with
auto-reload and the interactive debugger. It is refused on any address other than loopback, because the debugger can run
code.

## 6. First use

1. Open **http://127.0.0.1:5003** and click **Create an account**. The first account becomes the **administrator** of its
   workspace.
2. Optional, recommended: **Account → Two-factor sign-in → Set up an authenticator app**.
3. **Database connections:** upload `sample_databases/demo_company.db`. It is a small synthetic company database
   (departments, employees, customers, products, orders). Tick *Save this connection* so it can be shared and reopened.
4. DataPilot reads and indexes the database. This takes seconds for the demo, and longer for large schemas.
5. Ask in **Chat**, for example:
   - *How many employees are in each department?*
   - *What is the total order quantity for each product category?*
   - *How many orders were placed by customers in each city?*

   Columns DataPilot recognises as personal (such as people's names) are masked in results by default, for example
   `C****`. This is the data-protection feature at work.

Other people on the same installation register on the same page. They join your workspace as **Normal Users**; you raise
their access level under **Admin**. To stop self-registration, set `ALLOW_SELF_REGISTRATION=false` in `.env` and create
accounts from the Admin page.

## 7. Run the tests (optional)

| | Command |
|---|---|
| Windows | `powershell -ExecutionPolicy Bypass -File scripts\windows\run_tests.ps1` |
| Linux / macOS | `bash scripts/unix/run_tests.sh` |

The tests do not need Ollama: the model is switched off and tests that need it are skipped. Tests for PostgreSQL, SQL
Server and MongoDB servers run only when those servers are configured ([DEVELOPMENT.md](DEVELOPMENT.md#tests)).

## 8. Updating

```bash
git pull
# then re-run the setup script: it reuses .venv, installs new dependencies and leaves .env alone
```

Your accounts, connections, indexes and conversations live in the runtime files listed in
[CONFIGURATION.md](CONFIGURATION.md#where-datapilot-keeps-its-data). Git ignores them, so updating does not touch them.
Back them up before major upgrades.

## 9. Uninstalling

1. Stop DataPilot.
2. Delete the project folder. That removes `.venv`, `.env` and the runtime databases, if you kept them in the project
   folder.
3. Remove the model with `ollama rm qwen2.5-coder:7b`, and uninstall Ollama if you no longer need it.

Problems? See [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
