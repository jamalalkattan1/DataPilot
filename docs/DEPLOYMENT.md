# Serving DataPilot to a team

For one person on one computer, the [installation guide](INSTALLATION.md) is all you need: DataPilot listens on
`127.0.0.1` only. To let other people use it, put DataPilot behind an **HTTPS reverse proxy**, keep the app itself on
loopback, and harden the configuration first ([SECURITY_AND_PRIVACY.md](SECURITY_AND_PRIVACY.md#hardening-checklist-for-shared-use)).

```mermaid
flowchart LR
    C[Team members' browsers] -- HTTPS --> P[Reverse proxy<br/>Caddy / nginx]
    P -- http://127.0.0.1:5003 --> A[DataPilot<br/>serve.py, waitress]
    A --> O[Ollama 127.0.0.1:11434]
    A --> D[(Databases)]
```

The rules that matter:

- **DataPilot listens on `127.0.0.1` only**, with `DATAPILOT_BEHIND_PROXY=1`, so it trusts exactly one forwarding hop.
  `serve.py` refuses a non-loopback address when this setting is on, because forwarded client addresses could then be
  forged.
- **The proxy terminates HTTPS** and is the only thing reachable from the network.
- **`DATAPILOT_ENV=production`:** secure cookies, self-registration off by default, strong secrets required.
- **Ollama stays on loopback.**

`.env.production.example` contains the production overlay. Copy it to `.env.production`. Secrets stay in `.env` or, better,
in the service environment.

## Option A: Windows host shared over Tailscale (scripts included)

This is the setup the project uses and tests. It suits a small team in different places without opening anything to the
internet:

- [Tailscale](https://tailscale.com) connects the devices;
- [Caddy](https://caddyserver.com) serves HTTPS **only on the Tailscale address**, with a certificate from Caddy's own
  local certificate authority. No public certificate is requested, so the host name is not published.

| File | Purpose |
|---|---|
| `scripts/ops/start-production.ps1` | starts waitress on `127.0.0.1:5003` and Caddy on the Tailscale IP, then runs a strict HTTPS self-check |
| `scripts/ops/stop-production.ps1` | stops both |
| `scripts/ops/https_selfcheck.py` | verifies the chain and the host name, trusting only the exported root |
| `deploy/Caddyfile.template` | Caddy configuration (filled in by the start script) |
| `deploy/tailscale-policy.example.hujson` | access policy: people the server is shared with reach **TCP 5443 only** |
| `scripts/ops/tailscale-apply-policy.ps1` | validates, then applies the policy through the Tailscale API (token asked in a hidden prompt, never stored) |
| `scripts/ops/tailscale-firewall-apply.ps1` / `-rollback.ps1` | optional Windows Firewall rules scoped to the Tailscale interface |

Steps:

1. Install Tailscale, sign in, and note the machine's Tailscale name (`tailscale status`).
2. Install Caddy: `winget install CaddyServer.Caddy`.
3. Copy `deploy/tailscale-policy.example.hujson` to `deploy/tailscale-policy.hujson`, replace `SERVER_TAILSCALE_IP` with
   your server's address (`tailscale ip -4`), and apply it with `scripts\ops\tailscale-apply-policy.ps1`.
4. Configure `.env` (production secrets) and `.env.production`, then run:
   `powershell -ExecutionPolicy Bypass -File scripts\ops\start-production.ps1`
5. The script prints the address (`https://<name>.<tailnet>.ts.net:5443`) and the **public** root certificate at
   `instance\tls\datapilot-local-root-ca.crt` with its fingerprints.
6. Each client installs that root certificate **for websites only**, after comparing the fingerprint through a separate
   channel. Then they open the address.
7. Share the server device with each person from the Tailscale admin console.

**Never** distribute anything from Caddy's data directory other than the public root certificate. The private keys stay on
the server.

## Option B: Linux server with Caddy or nginx (example)

This example has not been tested by the project; adapt it to your environment.

`/etc/systemd/system/datapilot.service`:

```ini
[Unit]
Description=DataPilot
After=network.target

[Service]
User=datapilot
WorkingDirectory=/opt/datapilot
EnvironmentFile=/etc/datapilot/datapilot.env
Environment=DATAPILOT_ENV=production DATAPILOT_HOST=127.0.0.1 PORT=5003 DATAPILOT_BEHIND_PROXY=1
ExecStart=/opt/datapilot/.venv/bin/python serve.py
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Caddy with a public name (automatic HTTPS):

```caddyfile
datapilot.example.org {
    encode gzip
    request_body {
        max_size 110MB
    }
    reverse_proxy 127.0.0.1:5003
}
```

Put the runtime data in a directory owned by the `datapilot` user. Set the `*_PATH` and `DATAPILOT_APP_DB` settings from
[CONFIGURATION.md](CONFIGURATION.md#where-datapilot-keeps-its-data), and set `PUBLIC_BASE_URL` and the SMTP settings for
password resets.

## Separate indexing worker (optional)

Indexing a large database is CPU-heavy. With `DATAPILOT_JOB_EXECUTION=worker`, the web process only records indexing jobs,
and `python worker.py` (same configuration) runs them, so questions stay responsive.

## Backups

Stop DataPilot, or use SQLite's online backup, and copy every runtime file together, plus `.env` and your keys. Together
they let anyone read saved connection passwords, so store backups encrypted. `scripts/dr_drill.py` demonstrates a
backup-destroy-restore cycle on temporary data.

## Upgrades

`git pull`, re-run the setup script, restart. Database schema migrations of `app_data.db` run automatically at start
(`core/migrations.py`). Take a backup first.
