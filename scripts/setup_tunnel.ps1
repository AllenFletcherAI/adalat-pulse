<#
.SYNOPSIS
  Puts Adalat-Pulse on a public HTTPS hostname through a Cloudflare Tunnel.

.DESCRIPTION
  Uses the cf CLI (Cloudflare API) and cloudflared (the connector). Run it once,
  from an ADMIN PowerShell, after you have signed in with `cf auth login`.
  It creates a remotely managed tunnel, points the hostname at 127.0.0.1:8000,
  adds the proxied DNS record and installs cloudflared as a Windows service.
  The tunnel token is passed straight to cloudflared and never printed.

  The app must listen on 127.0.0.1 only, so the tunnel is the one way in:
    .\.venv\Scripts\uvicorn.exe src.main:app --host 127.0.0.1 --port 8000

.EXAMPLE
  .\scripts\setup_tunnel.ps1 -Hostname pulse.example.org -Zone example.org -AccountId <32-hex id>
  .\scripts\setup_tunnel.ps1 ... -DryRun     # print the API requests, change nothing
#>
param(
    [Parameter(Mandatory)] [string] $Hostname,
    [Parameter(Mandatory)] [string] $Zone,
    [Parameter(Mandatory)] [string] $AccountId,
    [string] $TunnelName = "adalat-pulse",
    [string] $Origin = "http://127.0.0.1:8000",
    [switch] $DryRun
)
$ErrorActionPreference = "Stop"
$env:CLOUDFLARE_ACCOUNT_ID = $AccountId

function Invoke-Cf {
    param([string[]] $CfArgs)
    if ($DryRun) { $CfArgs += "--dry-run" }
    # PowerShell before 7.3 drops embedded double quotes when it calls node.exe, which breaks --body JSON.
    if ($PSVersionTable.PSVersion -lt [version]"7.3") { $CfArgs = $CfArgs | ForEach-Object { $_ -replace '"', '\"' } }
    $out = & cf @CfArgs
    if ($LASTEXITCODE -ne 0) { throw "cf $($CfArgs[0..2] -join ' ') failed (exit $LASTEXITCODE)" }
    return ($out | Out-String)
}

function Get-Id($json) {
    $obj = $json | ConvertFrom-Json
    if ($obj.result) { $obj = $obj.result }
    return $obj.id
}

if (-not $DryRun) {
    & cf auth whoami | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Not signed in. Run: cf auth login" }
    if (-not (Get-Command cloudflared -ErrorAction SilentlyContinue)) { throw "cloudflared is not installed." }
}

# 1. Tunnel: reuse one with this name, otherwise create a remotely managed one.
$tunnelId = $null
if (-not $DryRun) {
    $existing = (Invoke-Cf @("tunnels", "list", "--name", $TunnelName, "--is-deleted", "false")) | ConvertFrom-Json
    if ($existing.result) { $existing = $existing.result }
    $tunnelId = @($existing)[0].id
}
if ($tunnelId) {
    Write-Host "Reusing tunnel $TunnelName ($tunnelId)"
} else {
    $created = Invoke-Cf @("tunnels", "create", "--name", $TunnelName, "--config-src", "cloudflare")
    $tunnelId = if ($DryRun) { "00000000-0000-0000-0000-000000000000" } else { Get-Id $created }
    Write-Host "$(if ($DryRun) { 'Would create' } else { 'Created' }) tunnel $TunnelName ($tunnelId)"
}

# 2. Ingress: the hostname goes to the local app; everything else gets 404.
$ingress = @{ config = @{ ingress = @(
    @{ hostname = $Hostname; service = $Origin },
    @{ service = "http_status:404" }
) } } | ConvertTo-Json -Depth 5 -Compress
Invoke-Cf @("tunnels", "config", "update", $tunnelId, "--body", $ingress) | Out-Null
Write-Host "Ingress: $Hostname -> $Origin"

# 3. DNS: proxied CNAME to the tunnel.
$record = @{ type = "CNAME"; name = $Hostname; content = "$tunnelId.cfargotunnel.com"; proxied = $true } |
    ConvertTo-Json -Compress
Invoke-Cf @("dns", "records", "create", "-z", $Zone, "--body", $record) | Out-Null
Write-Host "DNS: $Hostname -> $tunnelId.cfargotunnel.com (proxied)"

if ($DryRun) { Write-Host "Dry run: nothing was changed and no service was installed."; exit 0 }

# 4. Connector: install cloudflared as a Windows service with the tunnel token.
$tokenJson = (Invoke-Cf @("tunnels", "token", "get", $tunnelId)) | ConvertFrom-Json
$token = if ($tokenJson.result) { $tokenJson.result } else { $tokenJson }
& cloudflared service install $token | Out-Null
$token = $null
if ($LASTEXITCODE -ne 0) { throw "cloudflared service install failed. Run this script as Administrator." }
Write-Host "cloudflared service installed. Open https://$Hostname once the server is running on 127.0.0.1:8000."
