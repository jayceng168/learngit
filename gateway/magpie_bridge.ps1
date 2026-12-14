#Requires -Version 5.1
<#
  Magpie bridge for xcapi-gateway.

  Magpie's gateway port is discovered at runtime from
  ~/.config/magpie/gateway.json (falling back to the live listener owned by the
  Magpie process).  The bridge listens on a free loopback port chosen at install
  and stored in bridge_state.json.  No port is assumed by the client watcher.
#>
[CmdletBinding()]
param(
  [int]$Port = 0,
  [string]$Upstream = "",
  [string]$Dest = "$env:LOCALAPPDATA\xcapi-gateway-magpie",
  [string]$MainDest = "$env:LOCALAPPDATA\xcapi-gateway",
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $Here 'safe_gateway.ps1')
function Say($m) { Write-Host $m }
function Ok($m) { Write-Host "   [ok]   $m" -ForegroundColor Green }
function Skip($m) { Write-Host "   [skip] $m" -ForegroundColor DarkGray }
function Warn($m) { Write-Host "   [warn] $m" -ForegroundColor Yellow }

function Write-Utf8($path, $text) {
  [System.IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding($false)))
}

function Find-PythonExe {
  $exe = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
  if ($exe -and (Test-Path $exe)) { return $exe }
  $pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
  if ($pythonw) {
    $candidate = Join-Path (Split-Path $pythonw) "python.exe"
    if (Test-Path $candidate) { return $candidate }
  }
  $roots = @(
    (Join-Path $env:LOCALAPPDATA "Programs\Python"),
    (Join-Path $env:ProgramFiles "Python")
  )
  foreach ($root in $roots) {
    if (-not (Test-Path $root)) { continue }
    foreach ($dir in Get-ChildItem $root -Directory -ErrorAction SilentlyContinue) {
      $candidate = Join-Path $dir.FullName "python.exe"
      if (Test-Path $candidate) { return $candidate }
    }
  }
  return $null
}

function Find-PythonwExe($python) {
  $pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
  if ($pythonw -and (Test-Path $pythonw)) { return $pythonw }
  if ($python) {
    $candidate = Join-Path (Split-Path $python) "pythonw.exe"
    if (Test-Path $candidate) { return $candidate }
  }
  return $null
}

function Get-Discovery($python) {
  if (-not $python) { return $null }
  try {
    $raw = & $python (Join-Path $Here "magpie_discover.py") --json 2>$null
    if (-not $raw) { return $null }
    return ($raw | ConvertFrom-Json)
  } catch { return $null }
}

$python = Find-PythonExe
$pythonw = Find-PythonwExe $python
if (-not $python -and $pythonw) { $python = Join-Path (Split-Path $pythonw) "python.exe" }
if (-not $python -or -not (Test-Path $python)) {
  Warn "python.exe not found; cannot discover Magpie's port"
  return
}
if (-not $pythonw) { $pythonw = $python }

$fixedUpstream = [bool]$Upstream
if (-not $Upstream) {
  $discovery = Get-Discovery $python
  if ($discovery -and $discovery.upstream) {
    $Upstream = [string]$discovery.upstream
  } else {
    Warn "Magpie gateway not found; start Magpie first (or pass -Upstream)"
    return
  }
}

try { $u = [Uri]$Upstream } catch { Warn "invalid upstream: $Upstream"; return }
$magpiePort = $u.Port
$magpieHost = $u.Host
$magpieScheme = $u.Scheme

# Prefer the existing bridge port if it is still healthy; otherwise let the OS
# choose a free loopback port.  This is our own port, not Magpie's.
if ($Port -le 0 -or ($magpiePort -gt 0 -and $Port -eq $magpiePort)) {
  $existing = $null
  $existingPath = Join-Path $Dest "gateway_config.json"
  if (Test-Path $existingPath) {
    try { $existing = Get-Content $existingPath -Raw | ConvertFrom-Json } catch { $existing = $null }
  }
  if ($existing -and [int]$existing.listen_port -gt 0 -and [int]$existing.listen_port -ne $magpiePort) {
    $Port = [int]$existing.listen_port
  } else {
    $Port = 0
  }
  if ($Port -le 0) {
    $Port = [int](& $python (Join-Path $Here "magpie_discover.py") --free-port 0)
  }
}

if ($DryRun) {
  Say "   would configure Magpie bridge: $Upstream -> 127.0.0.1:$Port"
  return
}

$prepared = Invoke-GatewayLifecycle $Dest 'prepare-update'
Show-GatewayLifecycle $prepared
if (-not $prepared.success) { Warn 'bridge update pending; active files and client configuration were left intact'; exit 2 }
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
foreach ($f in @('gateway.py', 'run.py', 'lifecycle.py', 'safe_gateway.ps1', 'manage.ps1', 'config_watch.py', 'magpie_discover.py')) {
  $src = Join-Path $Here $f
  if (Test-Path -LiteralPath $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $Dest $f) -Force }
}

$cfgPath = Join-Path $Dest "gateway_config.json"
$cfg = Get-Content (Join-Path $Here "gateway_config.json") -Raw | ConvertFrom-Json
if (Test-Path $cfgPath) {
  try {
    $existingCfg = Get-Content $cfgPath -Raw | ConvertFrom-Json
    foreach ($prop in $existingCfg.PSObject.Properties) { $cfg | Add-Member -NotePropertyName $prop.Name -NotePropertyValue $prop.Value -Force }
  } catch { throw "Existing gateway configuration could not be read; refusing to overwrite it: $cfgPath" }
}
$cfg.listen_port = $Port
$cfg.up_scheme = $u.Scheme
$cfg.up_host = $u.Host
$cfg.up_port = if ($u.IsDefaultPort) { if ($u.Scheme -eq "https") { 443 } else { 80 } } else { $u.Port }
Write-Utf8 $cfgPath ($cfg | ConvertTo-Json -Depth 100)

$mainPort = 0
$mainCfgPath = Join-Path $MainDest "gateway_config.json"
if (Test-Path $mainCfgPath) {
  try { $mainPort = [int]((Get-Content $mainCfgPath -Raw | ConvertFrom-Json).listen_port) } catch { $mainPort = 0 }
}
$statePath = Join-Path $Dest "bridge_state.json"
$knownMagpiePorts = @()
$knownBridgePorts = @($Port)
if (Test-Path $statePath) {
  try {
    $oldState = Get-Content $statePath -Raw | ConvertFrom-Json
    if ($oldState.known_magpie_ports) { $knownMagpiePorts = @($oldState.known_magpie_ports | ForEach-Object { [int]$_ }) }
    if ($oldState.known_bridge_ports) { $knownBridgePorts = @($oldState.known_bridge_ports | ForEach-Object { [int]$_ }) }
    if ($oldState.magpie_port) { $knownMagpiePorts += [int]$oldState.magpie_port }
    if ($oldState.bridge_port) { $knownBridgePorts += [int]$oldState.bridge_port }
  } catch { }
}
if (-not ($knownMagpiePorts -contains $magpiePort)) { $knownMagpiePorts += $magpiePort }
if (-not ($knownBridgePorts -contains $Port)) { $knownBridgePorts += $Port }
$nextState = [ordered]@{
  fixed_upstream = $fixedUpstream
  bridge_port = $Port
  magpie_port = $magpiePort
  magpie_host = $magpieHost
  magpie_scheme = $magpieScheme
  main_port = $mainPort
  main_config = $mainCfgPath
  upstream = $Upstream
  known_magpie_ports = @($knownMagpiePorts)
  known_bridge_ports = @($knownBridgePorts)
}
$state = [ordered]@{}
if ($oldState) {
  foreach ($prop in $oldState.PSObject.Properties) { $state[$prop.Name] = $prop.Value }
}
foreach ($key in $nextState.Keys) { $state[$key] = $nextState[$key] }
Write-Utf8 $statePath ($state | ConvertTo-Json -Depth 100)
Ok "magpie bridge config: 127.0.0.1:$Port -> $Upstream"

$startup = [Environment]::GetFolderPath("Startup")
$vbs = Join-Path $startup "xcapi-gateway-magpie.vbs"
$line = 'CreateObject("WScript.Shell").Run """' + $pythonw + '"" ""' + (Join-Path $Dest "run.py") + '""", 0, False'
Set-Content -Path $vbs -Value $line -Encoding ASCII
Ok "startup -> $vbs"

$watchVbs = Join-Path $startup "xcapi-config-watch.vbs"
$watch = Join-Path $Dest "config_watch.py"
$watchLine = 'CreateObject("WScript.Shell").Run """' + $pythonw + '"" ""' + $watch + '"" --state ""' + $statePath + '"" --log ""' + (Join-Path $Dest "config_watch.log") + '""", 0, False'
Set-Content -Path $watchVbs -Value $watchLine -Encoding ASCII
Ok "startup -> $watchVbs"

$started = Invoke-GatewayLifecycle $Dest 'start'
Show-GatewayLifecycle $started
if (-not $started.success) { Warn "bridge activation pending; see $Dest\gateway.log"; exit 2 }

# Apply the rewrite immediately; the watcher repeats it and adapts when
# Magpie changes its own port later.
& $python $watch --once --state $statePath --log (Join-Path $Dest "config_watch.log") | Out-Null
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like "*$watch*" }
if (-not $running) {
  Start-Process -FilePath $pythonw -ArgumentList "`"$watch`" --state `"$statePath`" --log `"$Dest\config_watch.log`"" -WindowStyle Hidden
  Ok "config watcher started"
} else { Skip "config watcher already running" }
Say "magpie bridge ready (port $Port -> $Upstream)"
