#Requires -Version 5.1
<#
  Magpie bridge for xcapi-gateway.
  Starts a second gateway instance (default 127.0.0.1:3457) in front of the
  local Magpie OpenAI endpoint (default 127.0.0.1:3425), then points DSH,
  Codex CLI and Magpie configs at that bridge.  This covers Magpie models that
  bypass the main xingchiapi gateway, and the watcher re-applies the base URL
  if the client rewrites it.
#>
[CmdletBinding()]
param(
  [int]$Port = 3457,
  [string]$Upstream = "http://127.0.0.1:3425",
  [string]$Dest = "$env:LOCALAPPDATA\xcapi-gateway-magpie",
  [string]$MainDest = "$env:LOCALAPPDATA\xcapi-gateway",
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
function Say($m) { Write-Host $m }
function Ok($m) { Write-Host "   [ok]   $m" -ForegroundColor Green }
function Skip($m) { Write-Host "   [skip] $m" -ForegroundColor DarkGray }
function Warn($m) { Write-Host "   [warn] $m" -ForegroundColor Yellow }

function Write-Utf8($path, $text) {
  [System.IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding($false)))
}

function Backup($path) {
  $bak = "$path.bak-gw"
  if (-not (Test-Path $bak)) {
    Copy-Item $path $bak -Force
    Ok "backup -> $(Split-Path -Leaf $bak)"
  }
}

function Patch-Url($path, $old, $new) {
  if (-not (Test-Path $path)) { return 0 }
  $text = Get-Content $path -Raw
  if (-not $text.Contains($old)) { return 0 }
  if ($DryRun) {
    Say "   would patch $path"
    return 1
  }
  Backup $path
  Write-Utf8 $path ($text.Replace($old, $new))
  Ok "$path : $old -> $new"
  return 1
}

$u = [Uri]$Upstream
if ($DryRun) { Warn "dry run: nothing will be written" }

if (-not $DryRun) {
  New-Item -ItemType Directory -Force -Path $Dest | Out-Null
  foreach ($f in @("gateway.py", "run.py", "manage.ps1", "config_watch.py")) {
    Copy-Item (Join-Path $Here $f) (Join-Path $Dest $f) -Force
  }
  $cfg = Get-Content (Join-Path $Here "gateway_config.json") -Raw | ConvertFrom-Json
  $cfg.listen_port = $Port
  $cfg.up_scheme = $u.Scheme
  $cfg.up_host = $u.Host
  $cfg.up_port = if ($u.IsDefaultPort) { if ($u.Scheme -eq "https") { 443 } else { 80 } } else { $u.Port }
  Write-Utf8 (Join-Path $Dest "gateway_config.json") ($cfg | ConvertTo-Json -Depth 8)
  Ok "magpie bridge config (port $Port -> $Upstream)"
}

$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
  $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
  if ($py) { $pythonw = Join-Path (Split-Path $py) "pythonw.exe" }
}
if (-not $pythonw -or -not (Test-Path $pythonw)) {
  Warn "pythonw.exe not found; start manually: python `"$Dest\run.py`""
} elseif (-not $DryRun) {
  $startup = [Environment]::GetFolderPath("Startup")
  $vbs = Join-Path $startup "xcapi-gateway-magpie.vbs"
  $line = 'CreateObject("WScript.Shell").Run """' + $pythonw + '"" ""' + (Join-Path $Dest "run.py") + '""", 0, False'
  Set-Content -Path $vbs -Value $line -Encoding ASCII
  Ok "startup -> $vbs"
  $watchVbs = Join-Path $startup "xcapi-config-watch.vbs"
  $watch = Join-Path $Dest "config_watch.py"
  $watchLine = 'CreateObject("WScript.Shell").Run """' + $pythonw + '"" ""' + $watch + '"" --from http://127.0.0.1:3425 --to http://127.0.0.1:' + $Port + ' --log ""' + (Join-Path $Dest "config_watch.log") + '""", 0, False'
  Set-Content -Path $watchVbs -Value $watchLine -Encoding ASCII
  Ok "startup -> $watchVbs"
}

$old = "http://127.0.0.1:3425"
$new = "http://127.0.0.1:$Port"
$targets = @("$env:USERPROFILE\.dsh\settings.yaml", "$env:USERPROFILE\.codex\config.toml")
$targets += @(Get-ChildItem "$env:USERPROFILE\.dsh\profiles\*\cordis.patch.yml" -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
$patched = 0
foreach ($path in $targets) { $patched += (Patch-Url $path $old $new) }

if (-not $DryRun) {
  $alive = $false
  try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 2 -UseBasicParsing
    if ($r.Content -match '"ok"\s*:\s*true') { $alive = $true }
  } catch { $alive = $false }
  if (-not $alive) {
    Start-Process -FilePath $pythonw -ArgumentList "`"$Dest\run.py`"" -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) {
      Start-Sleep -Milliseconds 250
      try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 2 -UseBasicParsing
        if ($r.StatusCode -eq 200 -and $r.Content -match '"ok"\s*:\s*true') { $alive = $true; break }
      } catch { }
    }
  }
  if ($alive) { Ok "magpie bridge up on http://127.0.0.1:$Port" } else { Warn "magpie bridge did not answer /healthz; see $Dest\gateway.log" }
  $watchPath = Join-Path $Dest "config_watch.py"
  $running = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like "*$watchPath*" }
  if (-not $running) {
    Start-Process -FilePath $pythonw -ArgumentList "`"$watchPath`" --from http://127.0.0.1:3425 --to http://127.0.0.1:$Port/v1 --log `"$Dest\config_watch.log`"" -WindowStyle Hidden
    Ok "config watcher started"
  } else { Skip "config watcher already running" }
}
Say "magpie bridge: $patched file(s) patched"
