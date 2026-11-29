# Stops the DataPilot production processes started by start-production.ps1 (only those: their PIDs are in instance\run).
#   powershell -ExecutionPolicy Bypass -File scripts\ops\stop-production.ps1
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$run = Join-Path $Root "instance\run"
foreach ($n in "caddy", "app") {
    $pf = Join-Path $run "$n.pid"
    if (-not (Test-Path $pf)) { Write-Host "${n}: not running (no PID file)"; continue }
    $procId = [int](Get-Content $pf)
    $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
    if ($p) { Stop-Process -Id $procId -Force; Write-Host "$n stopped (PID $procId)" } else { Write-Host "${n}: PID $procId was not running" }
    Remove-Item $pf -Force
}
