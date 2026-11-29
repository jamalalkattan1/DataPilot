# Windows verification: SQLite file-lifecycle check (WinError 32), then the full test suite. Writes windows_verification.json.
param([string]$VenvDir = ".venv")
$ErrorActionPreference = "Continue"
Set-Location (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
$venvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $venvPy)) { Write-Host "No environment at $VenvDir. Run scripts\windows\setup.ps1 first." -ForegroundColor Red; exit 1 }
Write-Host "Using $venvPy ($(& $venvPy --version))"
$env:EMBEDDING_PROVIDER = "local"; $env:LLM_PROVIDER = "none"
& $venvPy scripts\verify_windows_sqlite_lifecycle.py
$lifecycle = $LASTEXITCODE
& $venvPy scripts\verify_app_lifecycle.py
$applife = $LASTEXITCODE
& $venvPy -m pytest -q -p no:cacheprovider tests --junitxml=windows_junit.xml
$tests = $LASTEXITCODE
$result = @{ os = [System.Environment]::OSVersion.VersionString; python = (& $venvPy --version); sqlite_lifecycle_exit = $lifecycle; app_lifecycle_exit = $applife;
             pytest_exit = $tests; at = (Get-Date).ToUniversalTime().ToString("o") }
$result | ConvertTo-Json | Set-Content windows_verification.json -Encoding UTF8
if ($lifecycle -eq 0 -and $applife -eq 0 -and $tests -eq 0) { Write-Host "WINDOWS VERIFICATION PASSED" } else { Write-Host "WINDOWS VERIFICATION FAILED (see output, windows_junit.xml)"; exit 1 }
