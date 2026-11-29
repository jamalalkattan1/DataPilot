# Security policy

DataPilot connects AI-generated queries to real databases, so we take security reports seriously.

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report privately through GitHub: on the repository page, open **Security → Report a vulnerability** (private
vulnerability reporting). Include:

- what an attacker could do and under which conditions (role, configuration, database type);
- the steps to reproduce, using synthetic data;
- the DataPilot version or commit, OS and Python version.

We aim to acknowledge reports within 7 days and to agree on a fix and disclosure timeline with you. Please give us
reasonable time to fix the problem before disclosing it. We credit reporters who wish to be named.

## Scope

In scope:
- authentication, MFA, SSO, sessions;
- authorisation, roles and grants;
- tenant isolation;
- SQL / pipeline validation bypasses (writes, file access, cost or time limits);
- masking and aggregate-only bypasses;
- secret handling;
- SSRF through database hosts;
- XSS / CSRF;
- audit-chain integrity;
- any path by which data or prompts leave the machine unexpectedly.

Out of scope:
- vulnerabilities in third-party software (Ollama, databases, Python packages); please report those upstream;
- denial of service needing authenticated, high-volume use;
- findings that require an already-compromised host or administrator account.

## Supported versions

Security fixes are made on the latest release and the `main` branch.

## Hardening

See [docs/SECURITY_AND_PRIVACY.md](docs/SECURITY_AND_PRIVACY.md) for the security model and a hardening checklist for
shared deployments.
