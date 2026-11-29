# Security and privacy

DataPilot connects language-model output to real databases, so it is built on the assumption that **generated SQL is
untrusted**. This page describes the controls, what they protect against, and what you must still do yourself. To report a
vulnerability, see [SECURITY.md](../SECURITY.md).

## Threat model in brief

| Threat | Main controls |
|---|---|
| The model (or a crafted question) produces SQL that writes, deletes or exfiltrates | single-statement read-only parsing; blocked functions (file access, sleeps, `xp_*`, `load_extension`, ...); engine-level read-only sessions; timeouts, row caps and cost gates; least-privilege database accounts |
| A user reads data they should not | sign-in with optional or required 2FA; role permissions; per-database View/Query grants; organisation isolation; column masking; aggregate-only roles applied **after** execution |
| One organisation sees another's data or knowledge | tenant-scoped storage of connections, indexes, caches, conversations and learned knowledge; adversarial isolation tests |
| Stolen application database | password hashes (Werkzeug); MFA recovery codes hashed; database passwords and SSO secrets encrypted with per-tenant keys from `DATAPILOT_MASTER_KEY` (optional AWS KMS envelope) |
| Session or browser attacks | HttpOnly, SameSite cookies, Secure in production; CSRF tokens; security headers; output escaping (XSS tests with a real browser) |
| Brute force | failed sign-ins throttled per account and client address (`LOGIN_MAX_FAILURES` within `LOGIN_WINDOW_SECONDS`); per-IP request rate limits on the sign-in endpoints |
| Server-side request forgery through "connect to host" | host deny list (link-local, cloud metadata) and optional allow list, checked after DNS resolution |
| Data leaving the machine through the AI | local-only model endpoints; cloud model names refused; bundled embeddings; query results reach the model only if an administrator allows it |
| Tampering with history | hash-chained audit log with a verification button (*Admin → Audit*) |
| Poisoned "learning" | corrections are proposals; shared and financial corrections need a second approver (four-eyes); approvals are audited and revocable |

## What DataPilot sends where

| Destination | What | When |
|---|---|---|
| Your database | read-only queries and small read-only probes (value linking, profiling) | indexing and questions |
| Local model server (Ollama) | question, relevant schema, short descriptions, optionally sample categorical values (`INDEX_SAMPLE_VALUES`), optionally results (organisation setting) | questions and indexing |
| SMTP server | password-reset e-mails, and database-access request e-mails when the requester presses *Send* | only if `PASSWORD_RESET_DELIVERY=smtp`; in development the messages are written to `instance/outbox/` instead |
| OIDC identity provider | standard sign-in redirects | only if SSO is configured |
| AWS KMS | key wrap/unwrap calls | only if `DATAPILOT_KMS_PROVIDER=aws` |

There is **no telemetry, analytics, crash reporting or update check**. The browser UI loads no third-party scripts, fonts
or CDNs; everything is served from `static/`.

## Hardening checklist for shared use

Before other people use your installation:

- [ ] `DATAPILOT_ENV=production`, a long random `FLASK_SECRET_KEY`, and a separate `DATAPILOT_MASTER_KEY`, kept out of
      `.env` if possible.
- [ ] Serve over **HTTPS** through a reverse proxy, with the app bound to `127.0.0.1` and `DATAPILOT_BEHIND_PROXY=1`
      ([DEPLOYMENT.md](DEPLOYMENT.md)). Never expose `python app.py`; the development server is refused on non-loopback
      addresses anyway.
- [ ] `ALLOW_SELF_REGISTRATION=false`; create accounts from *Admin*.
- [ ] *Admin → Organisation settings → Require two-factor sign-in for everyone*.
- [ ] Give DataPilot **read-only database accounts** ([DATABASES.md](DATABASES.md)).
- [ ] Restrict database hosts (`DATAPILOT_DB_HOST_DENY` / `DATAPILOT_DB_HOST_ALLOW`).
- [ ] Keep Ollama on loopback.
- [ ] Protect and back up the runtime data files
      ([CONFIGURATION.md](CONFIGURATION.md#where-datapilot-keeps-its-data)); they hold personal data.
- [ ] Set a retention period (*Admin → Organisation settings*) that matches your policy.
- [ ] Review the audit log regularly, and verify the chain.

## Personal data

DataPilot stores, for each account: username, e-mail, password hash, MFA secret and hashed recovery codes (when enabled),
optional profile picture, roles, grants, and the conversation history (questions, generated SQL, and result previews). You
are the data controller for your installation.

Administrators can deactivate accounts and set retention. A person can delete their own conversations.

## Known limitations

- Rate limits and some metrics are per process. Run one web process per host, or put a shared limiter in front.
- SQL Server has no read-only session mode. Safety there relies on validation plus a least-privilege login, and DataPilot
  refuses privileged logins by default.
- Masking and aggregate-only rules work on the result columns of validated queries. They are not a substitute for
  database-level permissions on truly secret columns: if someone must never see a column, do not grant DataPilot's
  database account access to it.
- The project has not had an independent penetration test.
