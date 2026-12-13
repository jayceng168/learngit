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
$ErrorActionPreference = "Continue"
function Say($m) { Write-Host $m }
function Ok($m)  { Write-Host "   [ok]   $m" -ForegroundColor Green }
function Skip($m){ Write-Host "   [skip] $m" -ForegroundColor DarkGray }

Say "xcapi-gateway uninstall"

# 1. stop processes
Say ""
Say "== 1/3 stop gateway"
$killed = 0
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue | ForEach-Object {
  if ($_.CommandLine -and (
      $_.CommandLine -like "*$Dest\run.py*" -or $_.CommandLine -like "*$Dest\gateway.py*" -or
      $_.CommandLine -like "*$MagpieDest\run.py*" -or $_.CommandLine -like "*$MagpieDest\gateway.py*" -or
      $_.CommandLine -like "*$MagpieDest\config_watch.py*")) {
    try { Stop-Process -Id $_.ProcessId -Force; $killed++ } catch { }
  }
}
if ($killed) { Ok "stopped $killed process(es)" } else { Skip "nothing running" }

# 2. autostart
Say ""
Say "== 2/3 autostart"
foreach ($name in @("xcapi-gateway.vbs", "xcapi-gateway-magpie.vbs", "xcapi-config-watch.vbs")) {
  $vbs = Join-Path ([Environment]::GetFolderPath("Startup")) $name
  if (Test-Path $vbs) { Remove-Item $vbs -Force; Ok "removed $vbs" } else { Skip "no $name" }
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
