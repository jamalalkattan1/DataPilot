# Starts DataPilot on http://127.0.0.1:5003 (waitress). Use -Dev for the Flask development server, -VenvDir to pick the environment.
param([switch]$Dev, [int]$Port = 5003, [string]$VenvDir = ".venv")
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))
$venvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $venvPy)) { Write-Host "No environment at $VenvDir. Run scripts\windows\setup.ps1 first." -ForegroundColor Red; exit 1 }
Write-Host "Using $venvPy ($(& $venvPy --version))"
$env:PORT = "$Port"
if ($Dev) { & $venvPy app.py } else { & $venvPy serve.py }
