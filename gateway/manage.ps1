#Requires -Version 5.1
<#
  xcapi-gateway control panel
  ---------------------------
    powershell -ExecutionPolicy Bypass -File manage.ps1 status
    powershell -ExecutionPolicy Bypass -File manage.ps1 start|stop|restart
    powershell -ExecutionPolicy Bypass -File manage.ps1 log [-Lines 40]
    powershell -ExecutionPolicy Bypass -File manage.ps1 test
#>
[CmdletBinding()]
param(
  [Parameter(Position = 0)][string]$Action = "status",
  [int]$Lines = 30,
  [string]$Dest = "$env:LOCALAPPDATA\xcapi-gateway"
)

$ErrorActionPreference = "Continue"
. (Join-Path $PSScriptRoot 'safe_gateway.ps1')
$cfgPath = Join-Path $Dest "gateway_config.json"
$port = 3455
try { $port = (Get-Content $cfgPath -Raw | ConvertFrom-Json).listen_port } catch { }

function Get-Gw {
  Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and ($_.CommandLine -like "*$Dest\run.py*" -or $_.CommandLine -like "*$Dest\gateway.py*") }
}

function Test-Health {
  try {
    $r = Invoke-WebRequest -Uri "http://127.0.0.1:$port/healthz" -TimeoutSec 3 -UseBasicParsing
    $h = $r.Content | ConvertFrom-Json
    return ($r.StatusCode -eq 200 -and $h.ok -eq $true -and $h.service -eq 'xcapi-gateway' -and -not $h.draining)
  } catch { return $false }
}

function Get-Pythonw {
  $p = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
  if (-not $p) {
    $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
    if ($py) { $p = Join-Path (Split-Path $py) "pythonw.exe" }
  }
  return $p
}

switch ($Action.ToLower()) {
  "status" {
    $procs = @(Get-Gw)
    Write-Host "port      : $port"
    Write-Host "process   : $(if ($procs) { ($procs | ForEach-Object { $_.ProcessId }) -join ',' } else { 'none' })"
    Write-Host "health    : $(if (Test-Health) { 'ok' } else { 'down' })"
    $life = Invoke-GatewayLifecycle $Dest 'status'
    if ($life.state) { Write-Host "lifecycle : $($life.state.status) $($life.state.detail)" }
    if ($life.health) { Write-Host "code hash : $($life.health.code_sha256)  active=$($life.health.active_requests)  draining=$($life.health.draining)" }
    if ($life.stop_requested) { Write-Host 'stop      : requested (start clears the barrier only after draining completes)' }
    if (Test-Path $cfgPath) {
      $c = Get-Content $cfgPath -Raw | ConvertFrom-Json
      Write-Host "upstream  : $($c.up_scheme)://$($c.up_host):$($c.up_port)"
      Write-Host "mode      : $($c.mode)  unit_limit=$($c.unit_limit)  tail_units=$($c.tail_units)"
      Write-Host "retry     : $($c.retry_attempts)x  backoff $($c.retry_backoff_ms)ms"
    }
  }
  "start" {
    $result = Invoke-GatewayLifecycle $Dest 'start'
    Show-GatewayLifecycle $result
    if (-not $result.success) { exit 2 }
  }
  "stop" {
    $result = Invoke-GatewayLifecycle $Dest 'stop'
    Show-GatewayLifecycle $result
    if (-not $result.success) { exit 2 }
  }
  "restart" {
    $result = Invoke-GatewayLifecycle $Dest 'restart'
    Show-GatewayLifecycle $result
    if (-not $result.success) { exit 2 }
  }
  "log" {
    Get-Content (Join-Path $Dest "gateway.log") -Tail $Lines
  }
  "test" {
    $ok = Test-Health
    Write-Host "healthz : $(if ($ok) { 'ok' } else { 'down' })"
    if (-not $ok) { break }
    $key = $env:XINGCHIAPI_API_KEY
    if (-not $key) {
      $cred = Join-Path $env:USERPROFILE ".dsh\.credentials.yaml"
      if (Test-Path $cred) {
        $m = Select-String -Path $cred -Pattern "XINGCHIAPI_API_KEY\s*[:=]\s*['""]?(sk-[A-Za-z0-9_\-]+)" | Select-Object -First 1
        if ($m) { $key = $m.Matches[0].Groups[1].Value }
      }
    }
    if (-not $key) { Write-Host "no XINGCHIAPI_API_KEY (env or ~/.dsh/.credentials.yaml)"; break }
    $body = '{"model":"gpt-6.1-sol","instructions":"terse","input":[{"type":"message","role":"user","content":[{"type":"input_text","text":"reply with exactly: PONG"}]}],"stream":true,"store":false,"include":["reasoning.encrypted_content"],"prompt_cache_key":"manage-test"}'
    try {
      $r = Invoke-WebRequest -Uri "http://127.0.0.1:$port/v1/responses" -Method POST -Body $body `
        -ContentType "application/json" -Headers @{ Authorization = "Bearer $key" } -TimeoutSec 120 -UseBasicParsing
      $txt = ($r.Content -split "`n" | Where-Object { $_ -match '"text"' } | Select-Object -Last 1)
      Write-Host "upstream: HTTP $($r.StatusCode)  $($txt.Trim())"
    } catch { Write-Host "upstream: $($_.Exception.Message)" }
  }
  default { Write-Host "usage: manage.ps1 status|start|stop|restart|log|test" }
}
