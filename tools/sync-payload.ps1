# Copies the gateway payload into the DSH bundle so the plugin ships the exact
# code the standalone installer ships. Run after editing gateway/gateway.py.
[CmdletBinding()]
param([switch]$Check)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$src = Join-Path $root "gateway"
$dst = Join-Path $root "dsh-plugin\gateway"
$files = @("gateway.py", "run.py", "gateway_config.json")

if (-not (Test-Path $dst)) { New-Item -ItemType Directory -Force $dst | Out-Null }

$drift = 0
foreach ($f in $files) {
  $a = Join-Path $src $f
  $b = Join-Path $dst $f
  if (-not (Test-Path $a)) { Write-Host "missing $a"; exit 1 }
  $same = (Test-Path $b) -and ((Get-FileHash $a).Hash -eq (Get-FileHash $b).Hash)
  if (-not $same) {
    $drift++
    if ($Check) { Write-Host "drift: $f" } else { Copy-Item $a $b -Force; Write-Host "synced: $f" }
  }
}

if ($Check) {
  if ($drift -gt 0) { Write-Host "$drift file(s) out of sync"; exit 1 }
  Write-Host "in sync"
}
