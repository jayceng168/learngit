#Requires -Version 5.1
# Isolated test of the actual backup/restore helpers, not the system uninstaller.
$ErrorActionPreference = 'Stop'
$source = if ($env:XCAPI_TEST_GATEWAY) { $env:XCAPI_TEST_GATEWAY } else { Join-Path $PSScriptRoot '..\gateway' }
$source = (Resolve-Path -LiteralPath $source).Path
. (Join-Path $source 'client_backup.ps1')
$base = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$name = 'xcapi-restore-' + [guid]::NewGuid().ToString('N')
$root = Join-Path $base $name
$roaming = Join-Path $root 'roaming'
$utf8 = New-Object Text.UTF8Encoding($false)
function Put([string]$file, [string]$value) {
  [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($file)) | Out-Null
  [IO.File]::WriteAllText($file, $value, $utf8)
}
function Check([bool]$condition, [string]$message) { if (-not $condition) { throw $message } }
function Same([string]$file, [string]$value) {
  Check ($utf8.GetString([IO.File]::ReadAllBytes($file)) -ceq $value) "Unexpected bytes in $file"
}
$targets = @(
  '.dsh\settings.yaml', '.dsh\cordis.patch.yml', '.dsh\profiles\web\cordis.patch.yml',
  '.codex\config.toml', '.claude\settings.json', '.gemini\antigravity-cli\settings.json',
  '.antigravity\settings.json', '.config\opencode\opencode.json', 'roaming\Code\User\settings.json',
  '.qoder-cn\settings.json', '.workbuddy\models.json', '.workbuddy-ai\models.json',
  '.codebuddy\models.json', '.cache\magpie\models\sample.json'
) | ForEach-Object { Join-Path $root $_ }
$initial = "# $([char]0x4e2d)`r`n  baseURL: http://localhost:3201/v1`r`n"
$bom = [string][char]0xfeff
$next = $initial.Replace('localhost:3201', '127.0.0.1:3202')
try {
  foreach ($file in $targets) {
    Put $file ($bom + $initial)
    Save-ClientText $file $initial $next
    Save-ClientText $file $next ($next + '# added')
    Same "$file.bak-gw" ($bom + $initial)
  }
  # Chain PowerShell -> JS -> Python on the same client. No real home or network.
  $js = @'
const {pathToFileURL} = require('node:url');
const {resolve} = require('node:path');
import(pathToFileURL(resolve(process.argv[1], '../index.js'))).then(g => {
  if (g.raiseStreamTimeoutIn(process.argv[2], 3202) !== 1) process.exitCode = 1
})
'@
  & node -e $js $source $targets[2]
  Check ($LASTEXITCODE -eq 0) 'JS repair failed'
  $py = @'
import sys
sys.path.insert(0, sys.argv[1])
import config_watch as watch
assert watch.repair(sys.argv[2], [('http://127.0.0.1:3202', 'http://127.0.0.1:3203')]) == 1
'@
  & python -B -c $py $source $targets[2]
  Check ($LASTEXITCODE -eq 0) 'Python repair failed'
  Check ((Restore-ClientBackups $root $roaming) -eq $targets.Count) 'Client coverage or receipt mismatch'
  foreach ($file in $targets) { Same $file ($bom + $initial) }
  Check ((Restore-ClientBackups $root $roaming) -eq 0) 'Restoration must be idempotent'

  $edited, $legacy, $tampered, $repaired, $missing = $targets[0..4]
  Save-ClientText $edited $initial $next
  Put $edited 'user change'
  Put $legacy 'legacy changed config'
  Put "$legacy.bak-gw.sha256" ''
  Save-ClientText $tampered $initial $next
  Put "$tampered.bak-gw" 'unverified backup'
  Save-ClientText $repaired $initial $next
  $receiptBeforeDrift = [IO.File]::ReadAllText("$repaired.bak-gw.sha256")
  Put $repaired ($next + '# user')
  $pyDrift = @'
import sys
sys.path.insert(0, sys.argv[1])
import config_watch as watch
conflicts = []
assert watch.repair(sys.argv[2], [('http://127.0.0.1:3202', 'http://127.0.0.1:3203')], conflicts=conflicts) == 0
assert len(conflicts) == 1 and conflicts[0]['reason'] == 'ownership-mismatch', conflicts
'@
  & python -B -c $pyDrift $source $repaired
  Check ($LASTEXITCODE -eq 0) 'Python did not preserve an externally edited client'
  Same "$repaired.bak-gw.sha256" $receiptBeforeDrift
  $deleted = Join-Path $root '.cache\magpie\models\deleted.json'
  Put "$deleted.bak-gw" 'do not resurrect'
  $unknown = Join-Path $root '.dsh\unrelated.txt'
  Put $unknown 'other'
  Save-ClientText $unknown 'other' 'keep'
  $without = Join-Path $root '.dsh\profiles\legacy\cordis.patch.yml'
  Put $without 'no receipt'
  Put "$without.bak-gw" 'legacy'
  Check ((Restore-ClientBackups $root $roaming) -eq 0) 'Unsafe restore'
  Same $edited 'user change'
  Same $legacy 'legacy changed config'
  Same $tampered ($bom + $next)
  Same $repaired ($next + '# user')
  Same $unknown 'keep'
  Same $without 'no receipt'
  Check (-not [IO.File]::Exists($deleted)) 'Deleted file was resurrected'
  Write-Host 'PASS: 14 client paths, cross-writer receipts, byte restore, drift and legacy protection'
} finally {
  $resolved = (Resolve-Path -LiteralPath $root).Path
  if ($resolved -eq (Join-Path $base $name) -and $name -match '^xcapi-restore-[a-f0-9]{32}$') {
    Remove-Item -LiteralPath $resolved -Recurse -Force
  }
}
