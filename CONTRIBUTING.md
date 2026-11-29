# Contributing to DataPilot

Thank you for helping. Bug reports, documentation, tests, translations of the docs and code are all welcome.

## Ground rules

- **No real data, ever.** Do not put real database contents, credentials, connection strings, personal information, host
  names or screenshots of private systems in issues, pull requests, tests or fixtures. Use the synthetic generators in
  `sample_databases/` and `evaluation/`.
- **Local AI only.** DataPilot does not integrate cloud AI services, and pull requests adding one will not be accepted.
- **Security is not traded for convenience.** Changes must not weaken authentication, authorisation, tenant isolation,
  masking, SQL validation or read-only execution. Every security-relevant change needs tests.
- **No telemetry.** DataPilot makes no outbound connections except to the databases and the local model the user configures.
- Be kind and constructive: see the [Code of Conduct](CODE_OF_CONDUCT.md).

## Reporting a bug

Open an issue using the *Bug report* template. Include:
- your OS and Python version;
- the DataPilot version or commit;
- the database type;
- the model you use;
- the steps to reproduce, with the exact error text.

Remove secrets and data first.

**Security vulnerabilities:** do **not** open a public issue. See [SECURITY.md](SECURITY.md).

## Development setup

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). In short:

```bash
git clone https://github.com/jamalalkattan1/DataPilot.git && cd DataPilot
bash scripts/unix/setup.sh            # or: powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1
bash scripts/unix/run_tests.sh        # or: scripts\windows\run_tests.ps1
python -m ruff check .
```

## Pull requests

1. Fork the repository and create a branch from `main`.
2. Keep each pull request focused on one change. Explain *why*, not only *what*.
3. Add or update tests. The suite must pass and `ruff check .` must be clean.
4. Update the documentation and `CHANGELOG.md` (*Unreleased*) when behaviour, settings or setup change.
5. For accuracy changes, describe how you measured them ([docs/EVALUATION.md](docs/EVALUATION.md)). Never tune on
   evaluation questions, and report counts, not only percentages.
6. By submitting a pull request you agree that your contribution is licensed under the
   [Apache License 2.0](LICENSE), the project's licence.

## Style

- Python 3.11+, 4-space indentation, lines up to 130 characters.
- Explain *why* in comments and docstrings, especially for security decisions and refusals.
- User-facing messages: plain language, say what happened and what to do next.
- Front end: plain HTML, CSS and JavaScript, with no build step and no third-party CDNs.
