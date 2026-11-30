<p align="center">
  <img src="docs/images/banner.svg" alt="DataPilot: ask your databases in plain language, answered by a local AI" width="100%">
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-17634d"></a>
  <img alt="Python 3.11 to 3.13" src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-17634d">
  <img alt="Local AI with Ollama" src="https://img.shields.io/badge/AI-local%20(Ollama)-17634d">
  <img alt="No telemetry" src="https://img.shields.io/badge/telemetry-none-17634d">
</p>

**DataPilot** lets people ask questions about a database in plain language and get answers they can check. It reads the
database's structure, writes SQL with a **language model that runs on your own machine** (through
[Ollama](https://ollama.com)), checks that SQL is safe and read-only, runs it, and shows the answer, the SQL, the rows and a
chart.

No question, schema, row or credential is sent to a cloud AI service. DataPilot has no telemetry.

<p align="center">
  <img src="docs/images/chat-answer.png" alt="DataPilot answering a question about the demo database with a table and a chart" width="88%">
</p>

**Demo video (Arabic narration):** [Watch the DataPilot demo, narrated in Arabic](docs/media/DATAPILOT_FINAL_ARABIC_DUBBED_EXTENDED_NARRATED.mp4)
(MP4, 1080p, 1 min 27 s, 36.5 MB).

---

## Contents

- [Why DataPilot](#why-datapilot)
- [Features](#features)
- [Quick start](#quick-start)
- [Screenshots](#screenshots)
- [How it works](#how-it-works)
- [Supported databases](#supported-databases)
- [Security and privacy](#security-and-privacy)
- [Measured quality and known limitations](#measured-quality-and-known-limitations)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [License](#license)

## Why DataPilot

| | |
|---|---|
| **Private by design** | The model runs locally through Ollama. DataPilot refuses model endpoints that are not on the local machine or private network, and refuses cloud model names. Cloud API keys in the environment are ignored. |
| **Answers you can verify** | Every answer comes with the generated SQL, the rows, how long it took and how the database was understood. Nothing is hidden behind a summary. |
| **Safe by default** | Only read-only `SELECT` queries run. Each query is parsed, classified, cost-checked, time-limited and row-capped before it touches your data. |
| **Built for teams** | Accounts, two-factor sign-in, roles and per-database access grants. Organisations are isolated from each other, sensitive columns can be masked, and roles can be limited to aggregated results. |
| **Understands real schemas** | It indexes tables, columns, relationships, codes and sample values. People can review and correct that understanding, with four-eyes approval for shared knowledge. |

## Features

- **Chat with your data:** questions in plain language, answered with a summary, a result table and a suggested chart.
  Conversations are kept per user.
- **Database overview:** a plain-language description of what a database contains and how its tables connect.
- **Results, dashboard and insights:** sortable and searchable results, CSV, Excel and PDF export, automatic dashboards,
  and written insights.
- **Data dictionary:** what DataPilot understood about every table, column and relationship, with confidence labels.
  You can confirm or correct it.
- **Learning with approval:** corrections are proposals. Shared or financial corrections need a second person to approve
  them ("maker-checker").
- **Company knowledge:** optional business rules, company documents (text, .docx, optional PDF) and past questions improve
  retrieval.
- **Accounts and access:**
  - registration (optional) and password reset;
  - two-factor sign-in (TOTP authenticator apps) and OIDC single sign-on;
  - access levels (Normal User, Expert, Admin) on top of fine-grained roles;
  - per-database View and Query grants, with access requests and tickets.
- **Administration:**
  - user management;
  - organisation settings (require 2FA, retention period);
  - a tamper-evident audit chain you can verify;
  - a system health check.
- **Deployment:** runs on one laptop (`127.0.0.1`) or as a small team server behind HTTPS (Caddy templates included,
  optionally over Tailscale).

## Quick start

You need **Python 3.11–3.13**, **[Ollama](https://ollama.com/download)** and about **6 GB of free disk space** (most of it
for the model). A GPU helps but is not required.

**1. Get the code and install it**

```bash
git clone https://github.com/jamalalkattan1/DataPilot.git
cd DataPilot
```

| Windows (PowerShell) | Linux / macOS |
|---|---|
| `powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1` | `bash scripts/unix/setup.sh` |

The setup script:
- creates a virtual environment in `.venv`;
- installs the dependencies;
- creates `.env` from `.env.example` with a random secret key. An existing `.env` is never changed.

**2. Download the local model** (once, about 4.7 GB)

```bash
ollama pull qwen2.5-coder:7b
```

Check it: `.venv\Scripts\python scripts\check_llm.py` on Windows, or `.venv/bin/python scripts/check_llm.py` on Linux and
macOS.

**3. Start DataPilot**

| Windows | Linux / macOS |
|---|---|
| `powershell -ExecutionPolicy Bypass -File scripts\windows\start.ps1` | `bash scripts/unix/start.sh` |

Then:
1. Open **http://127.0.0.1:5003** and create an account. The first account becomes the administrator of its workspace.
2. Go to **Database connections** and upload `sample_databases/demo_company.db` to try DataPilot on synthetic demo data.
3. Ask a question, for example *"What is the total order quantity for each product category?"*

Using **VS Code**? Open the folder and accept the recommended extensions. The *Run and Debug* panel has ready-made launch
configurations, and the tests appear in the Testing panel. See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

Step-by-step instructions for every platform, including manual installation and the optional SQL Server and MongoDB
drivers, are in [docs/INSTALLATION.md](docs/INSTALLATION.md).

## Screenshots

All screenshots are from DataPilot running locally on the bundled synthetic demo database.

| | |
|---|---|
| <img src="docs/images/database-overview.png" alt="Database overview"><br>**Database overview:** what the database holds, in plain words | <img src="docs/images/results.png" alt="Results"><br>**Results:** search, sort and export (CSV, Excel, PDF) |
| <img src="docs/images/dashboard.png" alt="Dashboard"><br>**Dashboard:** key figures and charts from the latest query | <img src="docs/images/data-dictionary.png" alt="Data dictionary"><br>**Data dictionary:** review what DataPilot understood |
| <img src="docs/images/admin.png" alt="Administration"><br>**Administration:** users, access levels, organisation settings | <img src="docs/images/account-security.png" alt="Account"><br>**Account:** two-factor sign-in, password, roles |

## How it works

```mermaid
flowchart LR
    U([Person in a browser]) -->|question| W[DataPilot web app<br/>Flask + waitress]
    W --> G{Sign-in, 2FA,<br/>role and grant checks}
    G --> R[Retrieve relevant tables,<br/>columns, values and knowledge<br/>from the local index]
    R --> L[[Local model<br/>Ollama on this machine]]
    L -->|SQL candidates| V{Validate:<br/>read-only parser, safety rules,<br/>semantic checks, cost limit}
    V -->|rejected| X[Repair or refuse<br/>with a reason]
    V -->|accepted| E[(Your database<br/>read-only, timeout, row cap)]
    E --> P[Data protection:<br/>masking, aggregate-only roles]
    P --> A[Answer, table, chart,<br/>SQL and audit record]
    A --> U
```

More detail, including indexing, the knowledge stores and the request lifecycle: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Supported databases

| Database | Status | Driver |
|---|---|---|
| **SQLite** | Supported (upload a `.db` / `.sqlite` file) | built in |
| **PostgreSQL** | Supported | `psycopg2-binary` (installed by default) |
| **Microsoft SQL Server** | Supported¹ | `pyodbc` + Microsoft ODBC Driver 17/18 (optional) |
| **MongoDB** | Supported¹: questions become MongoDB aggregation pipelines | `pymongo` (optional) |
| MySQL / MariaDB | Implemented but outside the current scope, off by default (`DATAPILOT_ENABLE_LEGACY_ENGINES=1`) | `PyMySQL` |

¹ Checked against real servers during development. The automated test suite covers their logic with in-memory stand-ins
for the drivers, not against live servers, so please report any problem you meet.

Connection details, required permissions and read-only accounts: [docs/DATABASES.md](docs/DATABASES.md).

## Security and privacy

- **Local AI only:**
  - the model endpoint must be loopback, a private address or an explicitly allowed host;
  - cloud model names are refused;
  - embeddings come from a sentence model bundled with DataPilot.
- **Read-only execution:**
  - generated SQL is parsed (sqlglot) and must be a single `SELECT`;
  - write, DDL and multi-statement queries are refused, along with dangerous functions;
  - queries run with a timeout and a row cap.
- **Accounts:**
  - salted password hashing;
  - TOTP two-factor sign-in with recovery codes;
  - login rate limiting, CSRF protection, secure session cookies in production.
- **Authorisation:**
  - role-based permissions;
  - per-database grants;
  - organisation (tenant) isolation of connections, indexes, conversations and learned knowledge.
- **Data protection:** column masking and aggregate-only roles, applied to results before they are shown.
- **Secrets at rest:** saved database passwords are encrypted, with an optional AWS KMS envelope.
- **Auditing:** a hash-chained audit log, verifiable from the Admin page.
- **No telemetry:** DataPilot makes no outbound connections except to the databases and the local model you configure.

Read [docs/SECURITY_AND_PRIVACY.md](docs/SECURITY_AND_PRIVACY.md) before exposing DataPilot to other people. Please report
vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

## Measured quality and known limitations

DataPilot is a working system, not a finished product. These are the numbers from the project's own evaluation with the
default local model, `qwen2.5-coder:7b`:

- On a 100-table banking benchmark database with 241 answerable questions, **66.4 %** of SQL results were exactly correct.
  That database is not included in this repository.
- On the same benchmark:
  - **93.8 %** of questions retrieved every table they needed;
  - **75.4 %** of question intents were understood correctly.
- On five smaller synthetic databases the project had never seen before (98 answerable questions), **86.7 %** of answers
  were correct. On the hardest of them, an operations database, the figure was **67.6 %**.
- Unanswerable questions were declined in every case: 21 of 21.

What this means for you:

- **Always check the SQL and the rows for important decisions.** DataPilot shows both for exactly this reason.
- Larger local models answer better but need more memory. You can change the model in `.env` (`LLM_MODEL`).
- Answer time depends on your hardware: from seconds with a GPU to a few minutes on a laptop CPU.

How these numbers were measured, and how to run the benchmarks yourself, is in [docs/EVALUATION.md](docs/EVALUATION.md).
Known limitations are listed in [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md#known-limitations).

## Documentation

| Guide | What it covers |
|---|---|
| [Installation](docs/INSTALLATION.md) | Windows, Linux and macOS step by step; optional drivers |
| [Local AI](docs/LOCAL_AI.md) | Ollama, choosing a model, hardware, offline use |
| [Configuration](docs/CONFIGURATION.md) | Every important setting in `.env` |
| [Databases](docs/DATABASES.md) | Connecting SQLite, PostgreSQL, SQL Server and MongoDB safely |
| [Architecture](docs/ARCHITECTURE.md) | Components, data flow, storage |
| [Security and privacy](docs/SECURITY_AND_PRIVACY.md) | Threat model, controls, hardening checklist |
| [Deployment](docs/DEPLOYMENT.md) | Serving a team over HTTPS (Caddy, Tailscale) |
| [Development](docs/DEVELOPMENT.md) | VS Code, tests, linting, project layout |
| [Evaluation](docs/EVALUATION.md) | Benchmarks and how to run them |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | Common problems and known limitations |

## Contributing

Contributions are welcome: bug reports, documentation, tests and code. Please read [CONTRIBUTING.md](CONTRIBUTING.md) and
the [Code of Conduct](CODE_OF_CONDUCT.md). Do not put real data, credentials or personal information in issues, tests or
pull requests.

## License

DataPilot is licensed under the [Apache License 2.0](LICENSE). It includes third-party code and data under their own
licences (Apache-2.0, MIT, WordNet, CC BY-SA 4.0 for one word list, and the SIL Open Font License); see [NOTICE](NOTICE) and
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
