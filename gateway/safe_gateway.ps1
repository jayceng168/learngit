#Requires -Version 5.1
# Shared wrapper for the cooperative controller. A non-success result is a
# pending/manual operation, never permission to kill a process or copy over it.
function Get-GatewayPython {
  foreach ($name in @('python.exe', 'python')) {
    $command = Get-Command $name -ErrorAction SilentlyContinue
    if ($command -and (Test-Path -LiteralPath $command.Source)) { return $command.Source }
  }
  $pythonw = Get-Command pythonw.exe -ErrorAction SilentlyContinue
  if ($pythonw) {
    $candidate = Join-Path (Split-Path $pythonw.Source) 'python.exe'
    if (Test-Path -LiteralPath $candidate) { return $candidate }
  }
  return $null
}

function Invoke-GatewayLifecycle([string]$Target, [string]$Command, [int]$Timeout = 30) {
  $python = Get-GatewayPython
  if (-not $python) {
    return [pscustomobject]@{ success = $false; status = 'needs-manual'; message = 'python.exe not found' }
  }
  try {
    $controller = Join-Path $PSScriptRoot 'lifecycle.py'
    $raw = & $python $controller $Command --dest $Target --timeout $Timeout
    if (-not $raw) { throw 'controller returned no result' }
    return ($raw | ConvertFrom-Json)
  } catch {
    return [pscustomobject]@{ success = $false; status = 'needs-manual'; message = "lifecycle control failed: $($_.Exception.Message)" }
  }
}

function Show-GatewayLifecycle($Result) {
  Write-Host "$($Result.status): $($Result.message)"
  if (-not $Result.success) { Write-Warning 'Pending/needs-manual. No process was killed; active files must remain intact.' }
}
