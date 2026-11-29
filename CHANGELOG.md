# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.0] - first open-source release

First public release of DataPilot.

### Features
- Plain-language questions over SQLite, PostgreSQL, Microsoft SQL Server and MongoDB (MySQL/MariaDB implemented, off by
  default), answered by a **local** model through Ollama (default `qwen2.5-coder:7b`).
- Database understanding:
  - schema indexing with a bundled sentence model;
  - relationship discovery from declared keys and data evidence;
  - value linking;
  - industry vocabulary packs.
- Validated, read-only execution: single-statement parsing, blocked functions, semantic and financial checks, cost gates,
  timeouts and row caps.
- Results, CSV/Excel/PDF export, dashboards, insights, database overview and data dictionary.
- Accounts and governance:
  - accounts with TOTP two-factor sign-in, OIDC single sign-on and password reset;
  - access levels and fine-grained roles, per-database grants with access requests;
  - organisation isolation, masking and aggregate-only roles;
  - four-eyes approval of shared knowledge, a hash-chained audit log, encrypted secrets with key rotation and optional
    AWS KMS.
- Production server (waitress), optional indexing worker, and HTTPS deployment templates (Caddy, Tailscale).

### Fixed
- MySQL / MariaDB (legacy engines): the server's own `information_schema`, `performance_schema`, `mysql` and `sys` schemas
  are no longer discovered and indexed as user data. Before, their columns could satisfy the validator's column check.
  Found by the first CI run against MySQL 8.
- The PostgreSQL read-only probe test no longer uses `%` in driver-level SQL.

### Open-source preparation
- New repository with a fresh history.
- Apache-2.0 licence, NOTICE and third-party notices.
- New original branding: the logo, conversation mark and sign-in artwork. The earlier images had unclear provenance and
  were not published.
- The introduction video is no longer bundled. The sign-in page offers it only when `static/media/datapilot-intro.mp4` is
  present.
- New documentation: installation, local AI, configuration, databases, architecture, security and privacy, deployment,
  development, evaluation, troubleshooting.
- Setup, start and test scripts for Windows, Linux and macOS; VS Code workspace settings, launch configurations and tasks.
- Requirements split into runtime, optional (MongoDB, SQL Server, PDF, AWS KMS) and development files.
- First-run flow: the first account registered in the browser becomes its workspace administrator. Creating a platform
  administrator is now opt-in (`setup.ps1 -CreatePlatformAdmin`).
- GitHub Actions CI (tests on Linux and Windows, database service containers, lint gate, dependency audit), issue and
  pull request templates.
- Deployment templates use placeholders instead of machine-specific names.
