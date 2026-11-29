# DataPilot - Windows setup (PowerShell 5.1+ or PowerShell 7). Run from the DataPilot folder:
#   powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 -VenvDir .venv-test      # install into another environment
#   powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 -Python C:\Python312\python.exe
#   powershell -ExecutionPolicy Bypass -File scripts\windows\setup.ps1 -SystemTrustStore   # pip uses the Windows certificate store
# Creates (or reuses) the virtual environment, installs dependencies, creates .env from .env.example (only if missing, with a random
# secret; an existing .env is never modified). The first account you register in the browser becomes the administrator of its
# workspace. -CreatePlatformAdmin also creates a platform administrator (only needed to manage several organisations).
#
# Supported Python: 3.11 - 3.13 (CI runs 3.12). The py launcher's default can be a newer version (e.g. 3.14), so the interpreter is
# chosen explicitly and printed; the script never switches environments silently. Every native command's exit code is checked, so a
# failed download (e.g. WinSock 10054 "connection forcibly closed") stops the setup instead of continuing to the admin prompt.
param(
    [string]$VenvDir = ".venv",
    [string]$Python = "",
    [switch]$AllowUnsupportedPython,
    [switch]$CreatePlatformAdmin,
    [switch]$SystemTrustStore
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))

function Fail([string]$msg) { Write-Host "SETUP FAILED: $msg" -ForegroundColor Red; exit 1 }
function Get-PyVersion([string]$exe, [string[]]$pre = @()) {
    $v = & $exe @pre -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $v) { return $null }
    return [string]$v
}
function Test-Supported([string]$ver) {
    $p = $ver.Split("."); $maj = [int]$p[0]; $min = [int]$p[1]
    return ($maj -eq 3 -and $min -ge 11 -and $min -le 13)
}

$venvPy = Join-Path $VenvDir "Scripts\python.exe"
if (Test-Path $venvPy) {
    $ver = Get-PyVersion $venvPy
    if (-not $ver) { Fail "$venvPy exists but does not run. Remove $VenvDir or pass -VenvDir <new folder>." }
    Write-Host "Reusing existing environment $VenvDir (Python $ver)"
    if (-not (Test-Supported $ver) -and -not $AllowUnsupportedPython) {
        Fail "$VenvDir uses Python $ver; DataPilot supports 3.11-3.13. Use -VenvDir <new folder> with a supported Python, or -AllowUnsupportedPython. Nothing was changed."
    }
} else {
    $exe = $null; $pre = @(); $ver = $null
    if ($Python) {
        $exe = $Python; $ver = Get-PyVersion $exe
        if (-not $ver) { Fail "-Python $Python does not run." }
    } else {
        $launcher = Get-Command py -ErrorAction SilentlyContinue
        foreach ($cand in @("3.12", "3.11", "3.13")) {
            if ($launcher) { $v = Get-PyVersion "py" @("-$cand"); if ($v) { $exe = "py"; $pre = @("-$cand"); $ver = $v; break } }
        }
        if (-not $exe) {
            $cmd = Get-Command python -ErrorAction SilentlyContinue
            if ($cmd) { $v = Get-PyVersion $cmd.Source; if ($v) { $exe = $cmd.Source; $ver = $v } }
        }
        if (-not $exe) { Fail "No Python found. Install Python 3.12 from python.org (tick 'Add to PATH')." }
    }
    if (-not (Test-Supported $ver) -and -not $AllowUnsupportedPython) {
        Fail "Python $ver is outside the supported range 3.11-3.13. Install 3.12, or pass -Python <path> / -AllowUnsupportedPython."
    }
    Write-Host "Creating $VenvDir with Python $ver ($exe $($pre -join ' '))"
    & $exe @pre -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { Fail "python -m venv failed (exit $LASTEXITCODE)." }
}

$pipArgs = @("--retries", "10", "--timeout", "60", "--disable-pip-version-check")
# -SystemTrustStore: let pip verify HTTPS with the Windows certificate store (needed behind antivirus HTTPS scanning or a company
# proxy that re-signs traffic). Verification stays on; only the list of trusted roots changes.
if ($SystemTrustStore) { $pipArgs += "--use-feature=truststore" }
& $venvPy -m pip install @pipArgs --upgrade pip
if ($LASTEXITCODE -ne 0) { Write-Host "pip self-upgrade failed (continuing with the installed pip)." -ForegroundColor Yellow }
& $venvPy -m pip install @pipArgs -r requirements-dev.txt
if ($LASTEXITCODE -ne 0) {
    Fail "Dependency installation failed (exit $LASTEXITCODE). A network reset (WinError 10054) is usually transient: rerun this script; packages already installed are kept. Nothing else was configured."
}
& $venvPy -c "import flask, sqlalchemy, jwt, boto3, waitress, numpy, sqlglot, segno, cryptography"
if ($LASTEXITCODE -ne 0) { Fail "Dependencies are incomplete in $VenvDir (an import failed). Rerun this script." }
Write-Host "Dependencies OK in $VenvDir ($(& $venvPy --version))"

if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    $bytes = New-Object byte[] 32; [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $secret = [Convert]::ToBase64String($bytes)
    (Get-Content .env) -replace '^FLASK_SECRET_KEY=.*', "FLASK_SECRET_KEY=$secret" | Set-Content .env -Encoding UTF8
    Write-Host "Created .env with a random FLASK_SECRET_KEY. Local AI: install Ollama, run: ollama pull qwen2.5-coder:7b, then check with scripts\check_llm.py (see docs\LOCAL_AI.md)."
} else {
    Write-Host ".env already exists; left unchanged."
}
if ($CreatePlatformAdmin) {
    & $venvPy scripts\create_platform_admin.py
    if ($LASTEXITCODE -ne 0) { Fail "Platform administrator creation failed (exit $LASTEXITCODE)." }
}
Write-Host "Setup complete in $VenvDir. Start with: powershell -ExecutionPolicy Bypass -File scripts\windows\start.ps1 -VenvDir $VenvDir"
Write-Host "Then open http://127.0.0.1:5003 and create your account (the first account becomes the workspace administrator)."
