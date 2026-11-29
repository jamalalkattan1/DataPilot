# Removes ONLY the DataPilot Tailscale firewall rules (group "DataPilot-Tailscale"). Run in an ADMINISTRATOR PowerShell:
#   powershell -ExecutionPolicy Bypass -File scripts\ops\tailscale-firewall-rollback.ps1
# Tailscale's own rules (Tailscale-In, Tailscale-Process) and every other rule are left exactly as they are.
$ErrorActionPreference = "Stop"
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Write-Host "Run this in an Administrator PowerShell." -ForegroundColor Red; exit 1 }
$rules = Get-NetFirewallRule -Group "DataPilot-Tailscale" -ErrorAction SilentlyContinue
$n = @($rules).Count
$rules | Remove-NetFirewallRule
Write-Host "Removed $n DataPilot-Tailscale rule(s). Other firewall rules unchanged."
