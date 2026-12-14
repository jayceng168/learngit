#Requires -Version 5.1
<#
  xcapi-gateway uninstaller
  -------------------------
  Stops the gateway, removes autostart and restores verified client backups.
  Edited files and legacy backups require manual review.

  Usage:
    powershell -ExecutionPolicy Bypass -File uninstall.ps1
    powershell -ExecutionPolicy Bypass -File uninstall.ps1 -KeepFiles
#>
[CmdletBinding()]
param(
  [string]$Dest = "$env:LOCALAPPDATA\xcapi-gateway",
  [string]$MagpieDest = "$env:LOCALAPPDATA\xcapi-gateway-magpie",
  [switch]$KeepFiles
)

. (Join-Path $PSScriptRoot 'client_backup.ps1')
. (Join-Path $PSScriptRoot 'safe_gateway.ps1')
$ErrorActionPreference = "Continue"
function Say($m) { Write-Host $m }
function Ok($m)  { Write-Host "   [ok]   $m" -ForegroundColor Green }
function Skip($m){ Write-Host "   [skip] $m" -ForegroundColor DarkGray }

Say "xcapi-gateway uninstall"

# 1. stop processes
Say ""
Say "== 1/3 stop gateway"
$pending = $false
foreach ($target in @($Dest, $MagpieDest)) {
  if (-not (Test-Path -LiteralPath $target)) { continue }
  $statePath = Join-Path $target 'bridge_state.json'
  if (Test-Path -LiteralPath $statePath) {
    try {
      $state = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
      $state | Add-Member -NotePropertyName 'auto_start' -NotePropertyValue $false -Force
      [IO.File]::WriteAllText($statePath, ($state | ConvertTo-Json -Depth 100), (New-Object Text.UTF8Encoding($false)))
    } catch { Write-Warning "could not disable bridge auto_start: $statePath"; $pending = $true }
  }
  $watcherStopped = Invoke-GatewayLifecycle $target 'stop-watcher'
  Show-GatewayLifecycle $watcherStopped
  if (-not $watcherStopped.success) { $pending = $true }
  $stopped = Invoke-GatewayLifecycle $target 'stop'
  Show-GatewayLifecycle $stopped
  if (-not $stopped.success) { $pending = $true }
}

# 2. autostart
Say ""
Say "== 2/3 autostart"
foreach ($name in @("xcapi-gateway.vbs", "xcapi-gateway-magpie.vbs", "xcapi-config-watch.vbs")) {
  $vbs = Join-Path ([Environment]::GetFolderPath("Startup")) $name
  if (Test-Path $vbs) { Remove-Item $vbs -Force; Ok "removed $vbs" } else { Skip "no $name" }
}

if ($pending) {
  Write-Warning 'uninstall pending/needs-manual: active requests or legacy processes remain; installation files and client backups were kept'
  exit 2
}

# 3. restore backups
Say ""
Say "== 3/3 restore patched files"
$roaming = if ($env:APPDATA) { $env:APPDATA } else { Join-Path $env:USERPROFILE 'AppData\Roaming' }
$restored = Restore-ClientBackups $env:USERPROFILE $roaming
if ($restored -eq 0) { Skip "no verified backups needed restoration" }

if (-not $KeepFiles) {
  foreach ($path in @($Dest, $MagpieDest)) {
    if (Test-Path $path) {
      Remove-Item $path -Recurse -Force
      Ok "removed $path"
    }
  }
} else { Skip "kept $Dest and $MagpieDest" }

Say ""
Say "done. restart DSH / Codex to pick up the restored config."
