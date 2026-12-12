#Requires -Version 5.1
<#
  xcapi-gateway uninstaller
  -------------------------
  Stops the gateway, removes autostart and restores every file the installer patched
  (DSH cordis.patch.yml / Codex config.toml / Magpie model json).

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
$roots = @(
  "$env:USERPROFILE\.dsh",
  "$env:USERPROFILE\.codex",
  "$env:USERPROFILE\.cache\magpie\models"
)
$restored = 0
foreach ($root in $roots) {
  if (-not (Test-Path $root)) { continue }
  Get-ChildItem $root -Recurse -File -Filter "*.bak-gw" -ErrorAction SilentlyContinue | ForEach-Object {
    $target = $_.FullName.Substring(0, $_.FullName.Length - 7)
    Copy-Item $_.FullName $target -Force
    Ok "restored $target"
    $restored++
  }
}
if ($restored -eq 0) { Skip "no .bak-gw backups found" }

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
