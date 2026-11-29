# Starts DataPilot for access over Tailscale (2026-11-29): waitress (serve.py) on 127.0.0.1:5003 + Caddy HTTPS bound ONLY to this
# device's Tailscale address, with a certificate from Caddy's INTERNAL CA for its ts.net name (no Tailscale or public CA certificate,
# nothing published). Exports only the PUBLIC root certificate to instance\tls\ for clients. Run from any folder:
#   powershell -ExecutionPolicy Bypass -File scripts\ops\start-production.ps1
#   ... -HttpsPort 5443 -VenvDir .venv-test -CaddyExe C:\Tools\caddy.exe
# Development is unchanged: `python app.py` (127.0.0.1 only, .env only). Production loads .env.production on top of .env.
# Nothing here touches data: users, connections, indexes and conversations stay where they are; no re-indexing is started.
param([int]$HttpsPort = 5443, [int]$AppPort = 5003, [string]$VenvDir = ".venv-test", [string]$CaddyExe = "")
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $Root
function Fail([string]$m) { Write-Host "START FAILED: $m" -ForegroundColor Red; exit 1 }
$run = Join-Path $Root "instance\run"; $logs = Join-Path $Root "instance\logs"; $cdir = Join-Path $Root "instance\caddy"; $tdir = Join-Path $Root "instance\tls"
New-Item -ItemType Directory -Force $run, $logs, $cdir, $tdir | Out-Null

# already running?
foreach ($n in "app", "caddy") {
    $pf = Join-Path $run "$n.pid"
    if ((Test-Path $pf) -and (Get-Process -Id (Get-Content $pf) -ErrorAction SilentlyContinue)) { Fail "DataPilot is already running ($n, PID $(Get-Content $pf)). Use scripts\ops\stop-production.ps1 first." }
}
if (Get-NetTCPConnection -State Listen -LocalPort $AppPort -ErrorAction SilentlyContinue) { Fail "Port $AppPort is in use (a development server?). Stop it first." }
if (Get-NetTCPConnection -State Listen -LocalPort $HttpsPort -ErrorAction SilentlyContinue) { Fail "Port $HttpsPort is in use." }

# Tailscale: connected, this device's ts.net name and IPv4 address
$ts = "C:\Program Files\Tailscale\tailscale.exe"
if (-not (Test-Path $ts)) { $c = Get-Command tailscale -ErrorAction SilentlyContinue; if ($c) { $ts = $c.Source } else { Fail "Tailscale is not installed." } }
$st = & $ts status --json 2>$null | ConvertFrom-Json
if (-not $st -or $st.BackendState -ne "Running") { Fail "Tailscale is not connected (state: $($st.BackendState)). Open Tailscale and log in." }
$name = ($st.Self.DNSName).TrimEnd(".")
$tsIp = $st.Self.TailscaleIPs | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' } | Select-Object -First 1
if (-not $name -or -not $tsIp) { Fail "Could not read this device's Tailscale name/address." }

# Caddy's internal CA lives in its data directory (%AppData%\Caddy, outside this project); its private keys never leave it
$caRoot = Join-Path $env:APPDATA "Caddy\pki\authorities\local\root.crt"

# environment: .env (secrets, read by config.py) + .env.production on top
$prodEnv = Join-Path $Root ".env.production"
if (-not (Test-Path $prodEnv)) { Copy-Item (Join-Path $Root ".env.production.example") $prodEnv; Write-Host "Created .env.production from the example." }
foreach ($line in Get-Content $prodEnv) {
    if ($line -match '^\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*)\s*$') { Set-Item -Path "Env:$($Matches[1])" -Value $Matches[2] }
}
$env:PORT = "$AppPort"; $env:DATAPILOT_HOST = "127.0.0.1"; $env:DATAPILOT_BEHIND_PROXY = "1"; $env:DATAPILOT_ENV = "production"
$env:PUBLIC_BASE_URL = "https://${name}:$HttpsPort"

# Python environment and Caddy
$py = Join-Path $Root "$VenvDir\Scripts\python.exe"
if (-not (Test-Path $py)) { Fail "No Python environment at $VenvDir." }
if (-not $CaddyExe) { $c = Get-Command caddy -ErrorAction SilentlyContinue; if ($c) { $CaddyExe = $c.Source } }
if (-not $CaddyExe) {
    $w = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Recurse -Filter caddy.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($w) { $CaddyExe = $w.FullName }
}
if (-not $CaddyExe -or -not (Test-Path $CaddyExe)) { Fail "Caddy not found. Install it (winget install CaddyServer.Caddy) or pass -CaddyExe <path>." }

# 1) the app (waitress) on loopback
$app = Start-Process -FilePath $py -ArgumentList "serve.py" -WorkingDirectory $Root -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs "app.out.log") -RedirectStandardError (Join-Path $logs "app.err.log")
Set-Content (Join-Path $run "app.pid") $app.Id
$ok = $false
for ($i = 0; $i -lt 90; $i++) {
    Start-Sleep -Seconds 2
    if ($app.HasExited) { break }
    try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$AppPort/api/health"; if ($r.StatusCode -eq 200) { $ok = $true; break } } catch { }
}
if (-not $ok) { Fail "The app did not become healthy. See instance\logs\app.err.log." }

# 2) Caddy: HTTPS for the ts.net name, listening only on the Tailscale address
$fwd = { param($p) $p -replace '\\', '/' }
$tpl = Get-Content (Join-Path $Root "deploy\Caddyfile.template") -Raw
$conf = $tpl.Replace("{{SITE}}", "https://${name}:$HttpsPort").Replace("{{BIND}}", $tsIp).Replace("{{UPSTREAM}}", "127.0.0.1:$AppPort").Replace("{{ACCESS_LOG}}", (& $fwd (Join-Path $logs "caddy.access.log")))
$cfile = Join-Path $cdir "Caddyfile"
[System.IO.File]::WriteAllText($cfile, $conf)
# Caddy logs to stderr; in Windows PowerShell 5.1 a redirected stderr line is an error record, which "Stop" would turn into a fatal
# error - so the exit code is what decides here (2026-11-29 fix)
$ErrorActionPreference = "Continue"
& $CaddyExe validate --config $cfile --adapter caddyfile 2>&1 | Out-File (Join-Path $logs "caddy.validate.log")
$validateExit = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($validateExit -ne 0) { Fail "Caddy rejected the configuration. See instance\logs\caddy.validate.log." }
$caddy = Start-Process -FilePath $CaddyExe -ArgumentList "run", "--config", "`"$cfile`"", "--adapter", "caddyfile" -WorkingDirectory $cdir `
    -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logs "caddy.out.log") -RedirectStandardError (Join-Path $logs "caddy.err.log")
Set-Content (Join-Path $run "caddy.pid") $caddy.Id
# Strict HTTPS self-check (2026-11-29): scripts\ops\https_selfcheck.py (Python ssl/OpenSSL) trusts ONLY the exported public root,
# requires a valid chain and the exact hostname, then GET /api/health must return 200. Windows' curl is not used: its Schannel
# backend insists on an online revocation check that a private CA cannot answer, and bypassing that is not acceptable.
$pub = Join-Path $tdir "datapilot-local-root-ca.crt"      # the PUBLIC root certificate only (never a key)
$check = Join-Path $Root "scripts\ops\https_selfcheck.py"
$ok = $false; $checkOut = "Caddy's root certificate was not created."
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    if ($caddy.HasExited) { $checkOut = "Caddy exited."; break }
    if (-not (Test-Path $caRoot)) { continue }   # created by Caddy on its first start
    Copy-Item $caRoot $pub -Force
    $ErrorActionPreference = "Continue"
    $checkOut = (& $py -I $check --host $name --port $HttpsPort --cafile $pub --path /api/health 2>&1 | Out-String).Trim()
    $checkExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($checkExit -eq 0) { $ok = $true; break }
}
Set-Content (Join-Path $logs "https-selfcheck.log") $checkOut
if (-not $ok) { Fail "Strict HTTPS self-check failed for ${name}: $checkOut (also in instance\logs\https-selfcheck.log; Caddy log: instance\logs\caddy.err.log)" }

# fingerprints of the exported public root, to compare on the client before trusting it
$x = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $pub
$sha256 = (Get-FileHash -Algorithm SHA256 $pub).Hash

Write-Host ""
Write-Host "DataPilot is running (production, Tailscale)." -ForegroundColor Green
Write-Host "  Address (this laptop and shared devices): https://${name}:$HttpsPort"
Write-Host "  Listening only on $tsIp (Tailscale); not on Wi-Fi/LAN."
Write-Host "  HTTPS self-check: $checkOut"
Write-Host "  Public root certificate for clients: $pub"
Write-Host "    subject: $($x.Subject)   valid until: $($x.NotAfter)"
Write-Host "    thumbprint (SHA-1, shown by Windows when installing): $($x.Thumbprint)"
Write-Host "    file SHA-256: $sha256"
Write-Host "  Stop with: scripts\ops\stop-production.ps1"
