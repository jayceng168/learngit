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
    return ($r.StatusCode -eq 200 -and $r.Content -match '"ok"\s*:\s*true')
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
    if (Test-Path $cfgPath) {
      $c = Get-Content $cfgPath -Raw | ConvertFrom-Json
      Write-Host "upstream  : $($c.up_scheme)://$($c.up_host):$($c.up_port)"
      Write-Host "mode      : $($c.mode)  unit_limit=$($c.unit_limit)  tail_units=$($c.tail_units)"
      Write-Host "retry     : $($c.retry_attempts)x  backoff $($c.retry_backoff_ms)ms"
    }
  }
  "start" {
    if (Test-Health) { Write-Host "already running"; break }
    $pw = Get-Pythonw
    if (-not $pw) { Write-Host "pythonw.exe not found"; break }
    Start-Process -FilePath $pw -ArgumentList "`"$Dest\run.py`"" -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 250; if (Test-Health) { break } }
    Write-Host $(if (Test-Health) { "started" } else { "failed; see $Dest\gateway.log" })
  }
  "stop" {
    $n = 0
    Get-Gw | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force; $n++ } catch { } }
    Write-Host "stopped $n process(es)"
  }
  "restart" {
    $n = 0
    Get-Gw | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force; $n++ } catch { } }
    Start-Sleep -Milliseconds 500
    $pw = Get-Pythonw
    if (-not $pw) { Write-Host "pythonw.exe not found"; break }
    Start-Process -FilePath $pw -ArgumentList "`"$Dest\run.py`"" -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 250; if (Test-Health) { break } }
    Write-Host $(if (Test-Health) { "restarted ($n stopped)" } else { "failed; see $Dest\gateway.log" })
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

