# Applies deploy/tailscale-policy.hujson as the tailnet access policy through the official Tailscale API.
#   powershell -ExecutionPolicy Bypass -File scripts\ops\tailscale-apply-policy.ps1
# You are asked for an API access token in a HIDDEN prompt. Create it at https://login.tailscale.com/admin/settings/keys
# ("Generate access token", expiry 1 day) and revoke it on the same page afterwards. The token is used only in memory for the two
# requests below; it is never printed, logged or written to disk, and nobody else sees it.
# Order: 1) validate (Tailscale checks syntax and runs the policy tests; nothing changes)  2) only if valid: apply.
param([string]$PolicyFile = "")
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
if (-not $PolicyFile) { $PolicyFile = Join-Path $Root "deploy\tailscale-policy.hujson" }
if (-not (Test-Path $PolicyFile)) { Write-Host "Policy file not found: $PolicyFile" -ForegroundColor Red; exit 1 }
$body = [System.IO.File]::ReadAllText($PolicyFile)
if ($body -split "`n" | Where-Object { $_ -notmatch '^\s*//' } | Where-Object { $_ -match "SERVER_TAILSCALE_IP|SHARED_USER_LOGIN|_TAILSCALE_LOGIN" }) {
    Write-Host "The policy still contains a placeholder (SERVER_TAILSCALE_IP or a login) outside comments; fill it in first." -ForegroundColor Red; exit 1
}
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$sec = Read-Host -Prompt "Tailscale API access token (input hidden)" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
try {
    $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    if (-not $token) { Write-Host "No token entered; nothing changed." -ForegroundColor Yellow; exit 1 }
    $headers = @{ Authorization = "Bearer $token" }
    $api = "https://api.tailscale.com/api/v2/tailnet/-/acl"
    $bytes = [Text.Encoding]::UTF8.GetBytes($body)

    Write-Host "1/2 Validating the policy with Tailscale (no change yet)..."
    try { $v = Invoke-RestMethod -Method Post -Uri "$api/validate" -Headers $headers -ContentType "application/hujson" -Body $bytes }
    catch { Write-Host "Validation request failed: $($_.Exception.Message) $($_.ErrorDetails.Message)" -ForegroundColor Red; exit 1 }
    if ($v -and ($v.message -or $v.data)) {
        Write-Host "Tailscale rejected the policy; NOTHING was changed:" -ForegroundColor Red
        $v | ConvertTo-Json -Depth 8 | Write-Host
        exit 1
    }
    Write-Host "    valid (syntax and tests passed)." -ForegroundColor Green

    Write-Host "2/2 Applying the policy..."
    try { $null = Invoke-RestMethod -Method Post -Uri $api -Headers $headers -ContentType "application/hujson" -Body $bytes }
    catch { Write-Host "Apply failed; the previous policy stays in force: $($_.Exception.Message) $($_.ErrorDetails.Message)" -ForegroundColor Red; exit 1 }
    Write-Host "Applied. Now revoke the token at https://login.tailscale.com/admin/settings/keys" -ForegroundColor Green
}
finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    Remove-Variable token, headers -ErrorAction SilentlyContinue
}
