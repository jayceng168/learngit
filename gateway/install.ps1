#Requires -Version 5.1
<#
  xcapi-gateway installer
  -----------------------
  Wires OpenAI-compatible clients (DSH / Codex CLI / Magpie) to a local gateway that
  * spoofs the client User-Agent the relay expects,
  * keeps the conversation under the relay's per-request turn cap without losing text,
  * retries transient upstream failures (429/5xx/524/connection reset).

  Usage:
    powershell -ExecutionPolicy Bypass -File install.ps1 -All
    powershell -ExecutionPolicy Bypass -File install.ps1 -Dsh
    powershell -ExecutionPolicy Bypass -File install.ps1 -Codex -SwitchCodex
    powershell -ExecutionPolicy Bypass -File install.ps1 -Magpie
    powershell -ExecutionPolicy Bypass -File install.ps1 -All -DryRun
#>
[CmdletBinding()]
param(
  [switch]$Dsh,
  [switch]$Codex,
  [switch]$Magpie,
  [switch]$All,
  [switch]$SwitchCodex,
  [string]$CodexModel = "gpt-6.1-sol",
  [string]$Upstream = "https://api.xingchiapi.com/v1",
  [int]$Port = 3455,
  [int]$MagpiePort = 0,
  [string]$MagpieUpstream = "",
  [string]$Dest = "$env:LOCALAPPDATA\xcapi-gateway",
  [string]$MagpieDest = "$env:LOCALAPPDATA\xcapi-gateway-magpie",
  [switch]$Restart,
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$Here  = Split-Path -Parent $MyInvocation.MyCommand.Path

function Say($m) { Write-Host $m }
function Step($m) { Write-Host ""; Write-Host "== $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "   [ok]   $m" -ForegroundColor Green }
function Skip($m) { Write-Host "   [skip] $m" -ForegroundColor DarkGray }
function Warn($m) { Write-Host "   [warn] $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "   [fail] $m" -ForegroundColor Red }

. (Join-Path $Here 'client_backup.ps1')

function Write-Utf8($path, $text) {
  [System.IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding($false)))
}

function GatewayUrl { "http://127.0.0.1:$Port/v1" }

# DSH's pi-ai provider defaults to a 300 s stream idle timeout. Long reasoning
# turns can exceed that and fail with "pi-ai stream idle timeout after 300000ms".
# Raise it for every provider whose baseURL points at this gateway.
function Set-StreamIdleTimeout($path, $TargetPort = $Port) {
  if (-not (Test-Path $path)) { return 0 }
  $original = [IO.File]::ReadAllText($path)
  $newline = if ($original.Contains("`r`n")) { "`r`n" } else { "`n" }
  $lines = $original -split "`r?`n"
  $out = New-Object System.Collections.Generic.List[string]
  $changed = 0
  for ($i = 0; $i -lt $lines.Count; $i++) {
    $line = $lines[$i]
    $out.Add($line)
    if ($line -notmatch '^(\s*)baseURL:\s*["'']?http://127\.0\.0\.1:(\d+)/v1["'']?\s*$') { continue }
    if ([int]$Matches[2] -ne $TargetPort) { continue }
    $indent = $Matches[1]
    $found = -1
    for ($j = $i + 1; $j -lt $lines.Count; $j++) {
      $next = $lines[$j]
      if (-not $next.Trim()) { continue }
      $ind = ($next -replace '^(\s*).*$', '$1').Length
      if ($ind -lt $indent.Length) { break }
      if ($ind -eq $indent.Length) {
        if ($next -match '^\s*([A-Za-z0-9_.-]+)\s*:') {
          if ($Matches[1] -eq 'streamIdleTimeoutMs') { $found = $j; break }
          # `models` is a list, not the end of the provider block: keep
          # looking for a streamIdleTimeoutMs declared after it.
          if ($Matches[1] -ne 'models') { break }
        }
      }
    }
    if ($found -ge 0) {
      if ($lines[$found] -notmatch '^\s*streamIdleTimeoutMs\s*:\s*(\d+)\s*$' -or [int]$Matches[1] -lt 1800000) {
        $lines[$found] = "$indent" + "streamIdleTimeoutMs: 1800000"
        $changed++
      }
    } else {
      $out.Add("$indent" + "streamIdleTimeoutMs: 1800000")
      $changed++
    }
  }
  if ($changed -gt 0) {
    if ($DryRun) { Say "   would set streamIdleTimeoutMs: 1800000 in $path" }
    else {
      Save-ClientText $path $original ($out -join $newline)
      Ok "$path : streamIdleTimeoutMs -> 1800000 ($changed)"
    }
  }
  return $changed
}

if (-not ($Dsh -or $Codex -or $Magpie)) { $All = $true }
if ($All) { $Dsh = $true; $Codex = $true; $Magpie = $true }

$u = [Uri]$Upstream
$UpHost = $u.Host
$UpScheme = $u.Scheme
$UpPort = if ($u.IsDefaultPort) { if ($u.Scheme -eq "https") { 443 } else { 80 } } else { $u.Port }

Say "xcapi-gateway installer"
Say "  upstream : ${UpScheme}://${UpHost}:$UpPort"
Say "  gateway  : $(GatewayUrl)"
Say "  dest     : $Dest"
$magpieBridgeDesc = if ($MagpiePort -gt 0) { "127.0.0.1:$MagpiePort" } else { "auto (free loopback port)" }
$magpieUpstreamDesc = if ($MagpieUpstream) { $MagpieUpstream } else { "auto-discover from Magpie" }
Say "  magpie   : $magpieBridgeDesc -> $magpieUpstreamDesc"
if ($DryRun) { Warn "dry run: nothing will be written" }

# ---------------------------------------------------------------- 1. install files
Step "1/6 install gateway files"
if (-not $DryRun) {
  New-Item -ItemType Directory -Force -Path $Dest | Out-Null
  foreach ($f in @("gateway.py", "run.py", "manage.ps1")) {
    Copy-Item (Join-Path $Here $f) (Join-Path $Dest $f) -Force
    Ok "$f"
  }
  $cfgPath = Join-Path $Dest "gateway_config.json"
  if (Test-Path $cfgPath) {
    $cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json
    $cfg.up_scheme = $UpScheme
    $cfg.up_host   = $UpHost
    $cfg.up_port   = $UpPort
    $cfg.listen_port = $Port
    Write-Utf8 $cfgPath ($cfg | ConvertTo-Json -Depth 8)
    Ok "gateway_config.json (updated upstream/port, other settings kept)"
  } else {
    $cfg = Get-Content (Join-Path $Here "gateway_config.json") -Raw | ConvertFrom-Json
    $cfg.up_scheme = $UpScheme
    $cfg.up_host   = $UpHost
    $cfg.up_port   = $UpPort
    $cfg.listen_port = $Port
    Write-Utf8 $cfgPath ($cfg | ConvertTo-Json -Depth 8)
    Ok "gateway_config.json"
  }
} else { Skip "copy gateway.py / run.py / manage.ps1 / gateway_config.json -> $Dest" }

# ---------------------------------------------------------------- 2. autostart
Step "2/6 autostart"
$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
  $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
  if ($py) { $pythonw = Join-Path (Split-Path $py) "pythonw.exe" }
}
if (-not $pythonw -or -not (Test-Path $pythonw)) { Fail "pythonw.exe not found; start manually: python `"$Dest\run.py`"" }
else {
  $startup = [Environment]::GetFolderPath("Startup")
  $vbs = Join-Path $startup "xcapi-gateway.vbs"
  $line = 'CreateObject("WScript.Shell").Run """' + $pythonw + '"" ""' + (Join-Path $Dest "run.py") + '""", 0, False'
  if ($DryRun) { Skip "write $vbs" }
  else {
    Set-Content -Path $vbs -Value $line -Encoding ASCII
    Ok "startup -> $vbs"
    # drop the legacy proxy autostart entry if it exists
    $oldVbs = Join-Path $startup "xcapi-proxy.vbs"
    if (Test-Path $oldVbs) { Remove-Item $oldVbs -Force; Ok "removed legacy startup xcapi-proxy.vbs" }
  }
}

# ---------------------------------------------------------------- 3. DSH
Step "3/6 DSH (cordis.patch.yml)"
if (-not $Dsh) { Skip "not selected" }
else {
  $files = @(Get-ChildItem "$env:USERPROFILE\.dsh\profiles\*\cordis.patch.yml" -ErrorAction SilentlyContinue)
  if (-not $files) { Skip "no cordis.patch.yml found" }
  foreach ($f in $files) {
    $original = [IO.File]::ReadAllText($f.FullName)
    $newline = if ($original.Contains("`r`n")) { "`r`n" } else { "`n" }
    $lines = $original -split "`r?`n"
    $changed = 0
    for ($i = 0; $i -lt $lines.Count; $i++) {
      if ($lines[$i] -match '^(\s*)baseURL:\s*(\S+)\s*$') {
        $indent = $Matches[1]
        $url = $Matches[2]
        try { $h = ([Uri]$url).Host } catch { continue }
        if ($h -eq $UpHost -and $url -ne (GatewayUrl)) {
          $lines[$i] = "$indent" + "baseURL: " + (GatewayUrl)
          $changed++
        }
      }
    }
    if ($changed -eq 0) { Skip "$($f.FullName): baseURL already gateway" }
    elseif ($DryRun) { Say "   would patch $changed baseURL line(s) in $($f.FullName)" }
    else {
      Save-ClientText $f.FullName $original ($lines -join $newline)
      Ok "$($f.FullName): $changed provider(s) -> $(GatewayUrl)"
    }
    Set-StreamIdleTimeout $f.FullName | Out-Null
  }
  Set-StreamIdleTimeout "$env:USERPROFILE\.dsh\settings.yaml" | Out-Null
  Warn "DSH must be restarted (or the profile reloaded) for the new baseURL / stream timeout to take effect."
}

# ---------------------------------------------------------------- 4. Codex CLI
Step "4/6 Codex CLI (~/.codex/config.toml)"
if (-not $Codex) { Skip "not selected" }
else {
  $toml = "$env:USERPROFILE\.codex\config.toml"
  if (-not (Test-Path $toml)) { Skip "config.toml not found" }
  else {
    $text = [IO.File]::ReadAllText($toml)
    $block = @"

[model_providers.xcapi-gateway]
name = "xcapi-gateway"
base_url = "$(GatewayUrl)"
wire_api = "responses"
env_key = "XINGCHIAPI_API_KEY"

"@
    $hasBlock = $text -match '(?m)^\[model_providers\.xcapi-gateway\]'
    if (-not $hasBlock) {
      if ($DryRun) { Say "   would append [model_providers.xcapi-gateway]" }
      else {
        $next = $text.TrimEnd() + "`n" + $block
        Save-ClientText $toml $text $next
        $text = $next
        Ok "added [model_providers.xcapi-gateway]"
      }
    } else { Skip "provider block already present" }

    if ($SwitchCodex) {
      $arr = ($text -split "`r?`n")
      $headEnd = $arr.Count
      for ($i = 0; $i -lt $arr.Count; $i++) { if ($arr[$i] -match '^\s*\[') { $headEnd = $i; break } }
      $done = 0
      for ($i = 0; $i -lt $headEnd; $i++) {
        if ($arr[$i] -match '^\s*model_provider\s*=') { $arr[$i] = 'model_provider = "xcapi-gateway"'; $done++ }
        elseif ($arr[$i] -match '^\s*model\s*=') { $arr[$i] = "model = `"$CodexModel`""; $done++ }
      }
      if ($done -eq 0) { Warn "no top-level model/model_provider line found; set them by hand" }
      elseif ($DryRun) { Say "   would switch model_provider -> xcapi-gateway, model -> $CodexModel" }
      else {
        Save-ClientText $toml $text ($arr -join "`n")
        Ok "model_provider -> xcapi-gateway, model -> $CodexModel"
      }
    } else {
      Skip "kept current model_provider (pass -SwitchCodex to switch)"
    }
  }
}

# ---------------------------------------------------------------- 5. Magpie
Step "5/6 Magpie (~/.cache/magpie/models/*.json)"
if (-not $Magpie) { Skip "not selected" }
else {
  $modelsDir = "$env:USERPROFILE\.cache\magpie\models"
  if (-not (Test-Path $modelsDir)) { Skip "magpie models dir not found" }
  else {
    $old = "${UpScheme}://$UpHost/v1"
    $new = GatewayUrl
    $hits = @(Get-ChildItem $modelsDir -File -Filter "*.json" | Where-Object { [IO.File]::ReadAllText($_.FullName).Contains($old) })
    if (-not $hits) { Skip "no model file references $old" }
    foreach ($f in $hits) {
      if ($DryRun) { Say "   would rewrite base in $($f.Name)" }
      else {
        $t = [IO.File]::ReadAllText($f.FullName)
        Save-ClientText $f.FullName $t ($t.Replace($old, $new))
        Ok "$($f.Name): $old -> $new"
      }
    }
    Warn "magpie may refresh these files from the provider; config_watch.py will repair them automatically."
  }
  $bridge = Join-Path $Here "magpie_bridge.ps1"
  $resolvedMagpiePort = $MagpiePort
  if (Test-Path $bridge) {
    & $bridge -Port $MagpiePort -Upstream $MagpieUpstream -Dest $MagpieDest -MainDest $Dest -DryRun:$DryRun
    $bridgeCfg = Join-Path $MagpieDest "gateway_config.json"
    if (-not $DryRun -and (Test-Path $bridgeCfg)) {
      try { $resolvedMagpiePort = [int]((Get-Content $bridgeCfg -Raw | ConvertFrom-Json).listen_port) } catch { }
    }
  } else {
    Warn "magpie_bridge.ps1 not found; DSH/Codex Magpie providers were not bridged"
  }
  if ($Dsh -and $resolvedMagpiePort -gt 0) {
    Get-ChildItem "$env:USERPROFILE\.dsh\profiles\*\cordis.patch.yml" -ErrorAction SilentlyContinue | ForEach-Object {
      Set-StreamIdleTimeout $_.FullName $resolvedMagpiePort | Out-Null
    }
    Set-StreamIdleTimeout "$env:USERPROFILE\.dsh\settings.yaml" $resolvedMagpiePort | Out-Null
  }
}

# ---------------------------------------------------------------- 6. start + health
Step "6/6 start gateway + health check"
if ($DryRun) { Skip "start" }
else {
  $alive = $false
  try { $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 2 -UseBasicParsing; if ($r.Content -match '"ok"\s*:\s*true') { $alive = $true } } catch { $alive = $false }
  if ($alive -and $Restart) {
    $owners = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($ownerPid in $owners) {
      if ($ownerPid -and $ownerPid -ne 0) {
        try { Stop-Process -Id $ownerPid -Force -ErrorAction Stop; Ok "stopped gateway pid=$ownerPid (restart)" } catch { Warn "could not stop pid=$ownerPid" }
      }
    }
    Start-Sleep -Milliseconds 500
    $alive = $false
  }
  if ($alive) { Ok "already running on port $Port" }
  else {
    # migrate: if an older proxy of ours holds the port, stop it first
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue | ForEach-Object {
      if ($_.CommandLine -and $_.CommandLine -like "*xcapi-ua-proxy*") {
        try { Stop-Process -Id $_.ProcessId -Force; Ok "stopped legacy proxy pid=$($_.ProcessId)" } catch { }
      }
    }
    Start-Sleep -Milliseconds 400
    if (-not $pythonw) { Fail "no pythonw; run: python `"$Dest\run.py`"" }
    else {
      Start-Process -FilePath $pythonw -ArgumentList "`"$Dest\run.py`"" -WindowStyle Hidden
      for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 250
        try { $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -TimeoutSec 2 -UseBasicParsing; if ($r.StatusCode -eq 200 -and $r.Content -match '"ok"\s*:\s*true') { $alive = $true; break } } catch { }
      }
      if ($alive) { Ok "gateway up on http://127.0.0.1:$Port" } else { Fail "gateway did not answer /healthz; see $Dest\gateway.log" }
    }
  }
}

Say ""
Say "done. rollback: powershell -ExecutionPolicy Bypass -File `"$Here\uninstall.ps1`""

