# Developing DataPilot

## Set up in VS Code

1. Install [VS Code](https://code.visualstudio.com/), Python 3.11–3.13 and Ollama
   ([INSTALLATION.md](INSTALLATION.md#1-prerequisites)).
2. `git clone https://github.com/jamalalkattan1/DataPilot.git` and open the folder in VS Code (*File → Open Folder*).
3. Accept **Install recommended extensions**: Python, Pylance, Python Debugger, Ruff, EditorConfig and Markdown Mermaid
   (`.vscode/extensions.json`).
4. *Terminal → Run Task… → DataPilot: setup (Windows)* or *(Linux/macOS)*. This creates `.venv` and `.env`.
5. VS Code picks `.venv` automatically (`.vscode/settings.json`). If it does not: *Ctrl+Shift+P → Python: Select
   Interpreter → .venv*.
6. `ollama pull qwen2.5-coder:7b`, then *Run and Debug → Check local model (Ollama)*.
7. *Run and Debug → DataPilot: development server (debug)*, then open http://127.0.0.1:5003. Breakpoints work in
   `app.py` and `core/`.

| Launch configuration | Runs |
|---|---|
| DataPilot: development server (debug) | `app.py`: Flask development server, auto-reload, loopback only |
| DataPilot: waitress server | `serve.py`: as in production |
| Check local model (Ollama) | `scripts/check_llm.py` |
| Tests: current file | pytest on the open test file, model off |

The **Testing** panel discovers the pytest suite (`tests/`).

## Project layout

```
app.py, serve.py, worker.py     entry points (web app, production server, indexing worker)
config.py, models.py            settings and the application database
core/                           all application logic (see docs/ARCHITECTURE.md)
templates/, static/             web interface (Jinja templates, plain JS/CSS, no build step)
tests/                          pytest suite
evaluation/                     benchmark generators and runners (synthetic data, generated on demand)
sample_databases/               synthetic demo database and its generator
scripts/                        setup/start scripts, checks, model-data builders, ops scripts
deploy/                         reverse proxy and Tailscale templates
third_party/                    vendored Apache-2.0 code with licences and provenance tools
docs/                           documentation and screenshots
```

The code uses a flat layout (`from core import ...` from the project root) and runs from the project folder. There is no
package to install and no front-end build.

## Tests

```bash
# Windows
powershell -ExecutionPolicy Bypass -File scripts\windows\run_tests.ps1
# Linux / macOS
bash scripts/unix/run_tests.sh
# any platform, with the venv active
python -m pytest -q tests                    # everything
python -m pytest -q tests/test_security.py   # one file
python -m pytest -q -k "mfa or tenancy"      # by keyword
```

- The suite takes 20–40 minutes for the full run, depending on the machine. It needs **no Ollama**: the run scripts set
  `LLM_PROVIDER=none`, and tests that exercise the model use scripted responses or are skipped.
- **Server databases** (opt-in): start PostgreSQL / MySQL / MariaDB and set
  `DATAPILOT_TEST_PG=host:port:db:user:password` (likewise `DATAPILOT_TEST_MYSQL`, `DATAPILOT_TEST_MYSQL8`).
  `scripts/dbservers.sh` starts local test servers on Debian-like systems. CI runs these against service containers.
- **SQL Server and MongoDB** tests are unit and mock tests (in-memory stand-ins for the drivers). They need neither a
  server nor `pyodbc` / `pymongo`. There is no automated live-server test for these two engines yet; contributions are
  welcome.
- **Browser tests** (`tests/test_ui_*browser*.py`, `test_password_reset_browser.py`) need
  `pip install playwright && python -m playwright install chromium`; otherwise they are skipped.
- **Live model tests** are opt-in and need Ollama running.

Test rules:
- Tests create their own temporary databases. Never use real data in tests or fixtures.
- Security behaviour (authorisation, isolation, validation, masking) must keep its tests. Add a test for every fix.

## Lint

```bash
python -m ruff check .                                  # the CI gate (syntax errors, undefined names)
python -m ruff check . --select F,B --statistics        # wider clean-up backlog, not yet a gate
```

## Useful scripts

| Script | Purpose |
|---|---|
| `scripts/check_llm.py` | verify the local model setup |
| `scripts/verify_offline_local_ai.py` | index and answer with every outbound connection blocked, and report attempts |
| `scripts/verify_app_lifecycle.py`, `verify_windows_sqlite_lifecycle.py` | start/stop and file-lock checks |
| `scripts/hitl_demo.py` | human-in-the-loop approval flow over real HTTP with a scripted model |
| `scripts/dr_drill.py` | backup, destroy, restore and verify drill on temporary data |
| `scripts/create_platform_admin.py` | create a platform administrator (multi-organisation hosting) |
| `scripts/build_sentence_model.py`, `build_word_vectors.py`, `build_general_lexicon.py` | rebuild the bundled model data in `core/rag/data` (need extra downloads; see each script) |
| `scripts/make_auth_art.py` | regenerate the sign-in artwork |
| `third_party/wrenai/tools/build_vendored.py` | regenerate `core/planning/date_windows.py` from the vendored WrenAI sources |

## Making a change

1. Create a branch.
2. Make the change, with tests.
3. Run the relevant tests and `ruff check .`.
4. Update the docs if behaviour or settings change, and add a line to `CHANGELOG.md` under *Unreleased*.
5. Open a pull request ([CONTRIBUTING.md](../CONTRIBUTING.md)).
