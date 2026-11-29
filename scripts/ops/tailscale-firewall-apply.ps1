# DataPilot - Windows Firewall rules for the Tailscale adapter ONLY (prepared 2026-11-29). Run in an ADMINISTRATOR PowerShell:
#   powershell -ExecutionPolicy Bypass -File scripts\ops\tailscale-firewall-apply.ps1
# Undo with scripts\ops\tailscale-firewall-rollback.ps1 (removes exactly the rules of group "DataPilot-Tailscale").
#
# Why: Tailscale's installer adds "Tailscale-In" rules that allow ALL inbound traffic to this machine's Tailscale addresses. The
# tailnet access policy (deploy/tailscale-policy.hujson) already limits shared users to TCP 5443; these rules are a second,
# independent layer on this machine. In Windows Firewall a BLOCK rule wins over any ALLOW rule, so each listed service stays
# closed over Tailscale even if another product adds an allow rule later.
# Scope of every rule: interface "Tailscale" + remote addresses 100.64.0.0/10 and fd7a:115c:a1e0::/48 (Tailscale's ranges).
# Wi-Fi, Ethernet, the existing rules (including Tailscale's own) and all other adapters are NOT touched. No rule is deleted
# except this script's own group (so it can be re-run).
param([string]$Caddy = "")
$ErrorActionPreference = "Stop"
$Group = "DataPilot-Tailscale"
$If = "Tailscale"
$Remote = @("100.64.0.0/10", "fd7a:115c:a1e0::/48")

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Write-Host "Run this in an Administrator PowerShell." -ForegroundColor Red; exit 1 }
if (-not (Get-NetAdapter -Name $If -ErrorAction SilentlyContinue)) { Write-Host "No network adapter named '$If' (is Tailscale installed?)." -ForegroundColor Red; exit 1 }
if (-not $Caddy) {
    $c = Get-Command caddy -ErrorAction SilentlyContinue
    if ($c) { $Caddy = $c.Source } else {
        $w = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Recurse -Filter caddy.exe -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($w) { $Caddy = $w.FullName }
    }
}
if (-not $Caddy -or -not (Test-Path $Caddy)) { Write-Host "caddy.exe not found; pass -Caddy <path>." -ForegroundColor Red; exit 1 }

# TCP services listening on all interfaces of this laptop (identified 2026-11-29), plus services that must never be reachable
$tcp = [ordered]@{
    "135"         = "RPC Endpoint Mapper (RpcSs) - remote management entry point"
    "445"         = "SMB file and printer sharing (System)"
    "2869"        = "UPnP / SSDP device host (System, http.sys) - network discovery"
    "3389"        = "Remote Desktop (disabled today; kept closed)"
    "5003"        = "DataPilot waitress (loopback only; kept closed)"
    "5040"        = "Connected Devices Platform (CDPSvc) - Phone Link / nearby sharing"
    "5357"        = "Web Services for Devices (WSDAPI, System) - network discovery"
    "5432"        = "PostgreSQL 18 (listens on all interfaces)"
    "6646"        = "McAfee Management Service Host (MMSSHost.exe)"
    "7680"        = "Delivery Optimization (DoSvc) - Windows Update peer sharing"
    "11434"       = "Ollama (loopback only; kept closed)"
    "23232"       = "Samsung Easy Connection to Screen (Service.exe) - screen mirroring"
    "49152-65535" = "Windows dynamic RPC range (lsass, Task Scheduler, Event Log, Print Spooler, services.exe)"
}
$udp = [ordered]@{
    "500"   = "IKE / IPsec (IKEEXT)"
    "3702"  = "WS-Discovery (Function Discovery) - network discovery"
    "4500"  = "IPsec NAT traversal (IKEEXT)"
    "5050"  = "Connected Devices Platform (CDPSvc)"
    "5353"  = "mDNS"
    "5355"  = "LLMNR name resolution (DNS Client)"
    "6646"  = "McAfee Management Service Host"
    "7680"  = "Delivery Optimization"
    "23232" = "Samsung Easy Connection to Screen"
}

Get-NetFirewallRule -Group $Group -ErrorAction SilentlyContinue | Remove-NetFirewallRule   # only this script's own rules
$common = @{ Group = $Group; Direction = "Inbound"; InterfaceAlias = $If; RemoteAddress = $Remote; Profile = "Any" }
New-NetFirewallRule @common -DisplayName "DataPilot via Tailscale: ALLOW TCP 5443 (Caddy HTTPS)" -Action Allow -Protocol TCP -LocalPort 5443 -Program $Caddy | Out-Null
foreach ($p in $tcp.Keys) { New-NetFirewallRule @common -DisplayName "DataPilot via Tailscale: block TCP $p - $($tcp[$p])" -Action Block -Protocol TCP -LocalPort $p | Out-Null }
foreach ($p in $udp.Keys) { New-NetFirewallRule @common -DisplayName "DataPilot via Tailscale: block UDP $p - $($udp[$p])" -Action Block -Protocol UDP -LocalPort $p | Out-Null }

Write-Host "Rules in group '$Group':" -ForegroundColor Green
Get-NetFirewallRule -Group $Group | ForEach-Object {
    $i = $_ | Get-NetFirewallInterfaceFilter; $pf = $_ | Get-NetFirewallPortFilter
    "{0,-6} {1,-4} {2,-12} interface={3}" -f $_.Action, $pf.Protocol, ($pf.LocalPort -join ','), ($i.InterfaceAlias -join ',')
}
Write-Host "Done. Undo with scripts\ops\tailscale-firewall-rollback.ps1"
