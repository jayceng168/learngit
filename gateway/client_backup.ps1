#Requires -Version 5.1
# Shared format with index.js and config_watch.py: first and last SHA256.
function Get-ClientDigest([byte[]]$Bytes) {
  $sha = [Security.Cryptography.SHA256]::Create()
  try { return [BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '').ToLowerInvariant() }
  finally { $sha.Dispose() }
}

function Save-ClientText([string]$Path, [string]$Original, [string]$Text) {
  $utf8 = New-Object Text.UTF8Encoding($false, $true)
  $raw = [IO.File]::ReadAllBytes($Path)
  $decoded = $utf8.GetString($raw)
  $bom = $decoded.StartsWith([string][char]0xfeff, [StringComparison]::Ordinal)
  if ($bom) { $decoded = $decoded.Substring(1) }
  if (-not $decoded.Equals($Original, [StringComparison]::Ordinal)) { throw "Concurrent edit; skipped $Path" }
  if ($bom) { $Text = [string][char]0xfeff + $Text }
  $updated = $utf8.GetBytes($Text)
  $bak = "$Path.bak-gw"
  $record = "$bak.sha256"
  if (-not [IO.File]::Exists($bak)) { [IO.File]::Copy($Path, $bak, $false) }
  $first = Get-ClientDigest ([IO.File]::ReadAllBytes($bak))
  $before = Get-ClientDigest $raw
  $previous = if ([IO.File]::Exists($record)) { [IO.File]::ReadAllText($record).Trim() } else { '' }
  $trusted = $first -eq $before -or $previous -eq "$first $before"
  if ((Get-ClientDigest ([IO.File]::ReadAllBytes($Path))) -ne $before) { throw "Concurrent edit; skipped $Path" }
  if (-not $trusted) {
    [IO.File]::WriteAllText($record, 'modified', [Text.Encoding]::ASCII)
    Write-Warning "User edits or legacy backup; manual rollback required: $bak"
  }
  [IO.File]::WriteAllBytes($Path, $updated)
  if ($trusted) {
    [IO.File]::WriteAllText($record, "$first $(Get-ClientDigest $updated)", [Text.Encoding]::ASCII)
  }
}

function Restore-ClientBackups([string]$UserRoot, [string]$Roaming) {
  # Only the known client files, including profiles and Magpie model entries.
  $targets = @(
    '.dsh\settings.yaml', '.dsh\cordis.patch.yml', '.codex\config.toml',
    '.claude\settings.json', '.gemini\antigravity-cli\settings.json',
    '.antigravity\settings.json', '.config\opencode\opencode.json',
    '.qoder-cn\settings.json', '.workbuddy\models.json',
    '.workbuddy-ai\models.json', '.codebuddy\models.json'
  ) | ForEach-Object { Join-Path $UserRoot $_ }
  if ($Roaming) { $targets += Join-Path $Roaming 'Code\User\settings.json' }
  foreach ($dir in Get-ChildItem -LiteralPath (Join-Path $UserRoot '.dsh\profiles') -Directory -Force -ErrorAction SilentlyContinue) {
    $targets += Join-Path $dir.FullName 'cordis.patch.yml'
  }
  foreach ($file in Get-ChildItem -LiteralPath (Join-Path $UserRoot '.cache\magpie\models') -File -Filter '*.json.bak-gw' -Force -ErrorAction SilentlyContinue) {
    $targets += $file.FullName.Substring(0, $file.FullName.Length - '.bak-gw'.Length)
  }
  $restored = 0
  foreach ($target in $targets) {
    $bak = "$target.bak-gw"
    if (-not [IO.File]::Exists($bak)) { continue }
    try {
      if (-not [IO.File]::Exists($target)) { throw 'target missing' }
      $original = [IO.File]::ReadAllBytes($bak)
      $first = Get-ClientDigest $original
      $current = Get-ClientDigest ([IO.File]::ReadAllBytes($target))
      if ($current -eq $first) { continue }
      if (-not [IO.File]::Exists("$bak.sha256") -or [IO.File]::ReadAllText("$bak.sha256").Trim() -ne "$first $current") {
        throw 'file or backup changed, or no matching record'
      }
      # Recheck while holding the destination exclusively, before truncating.
      $stream = [IO.File]::Open($target, 'Open', 'ReadWrite', 'None')
      try {
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $check = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') } finally { $sha.Dispose() }
        if ($check -ne $current) { throw 'concurrent edit' }
        $stream.Position = 0
        $stream.Write($original, 0, $original.Length)
        $stream.SetLength($original.Length)
      } finally { $stream.Dispose() }
      Write-Host "   [ok]   restored $target"
      $restored++
    } catch { Write-Warning "Skipped $target ($($_.Exception.Message)); review $bak manually" }
  }
  return $restored
}
