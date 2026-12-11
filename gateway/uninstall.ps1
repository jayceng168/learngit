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
  if ($_.CommandLine -and ($_.CommandLine -like "*$Dest\run.py*" -or $_.CommandLine -like "*$Dest\gateway.py*")) {
    try { Stop-Process -Id $_.ProcessId -Force; $killed++ } catch { }
  }
}
if ($killed) { Ok "stopped $killed process(es)" } else { Skip "nothing running" }

# 2. autostart
Say ""
Say "== 2/3 autostart"
$vbs = Join-Path ([Environment]::GetFolderPath("Startup")) "xcapi-gateway.vbs"
if (Test-Path $vbs) { Remove-Item $vbs -Force; Ok "removed $vbs" } else { Skip "no autostart entry" }

# 3. restore backups
Say ""
Say "== 3/3 restore patched files"
$roots = @(
  "$env:USERPROFILE\.dsh\profiles",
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
  if (Test-Path $Dest) {
    Remove-Item $Dest -Recurse -Force
    Ok "removed $Dest"
  }
} else { Skip "kept $Dest" }

Say ""
Say "done. restart DSH / Codex to pick up the restored config."
