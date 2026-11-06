# Moves a Deepgram API key from the clipboard into .env without ever printing it.
# Usage: copy the key on the Deepgram console, then run this script.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root ".env"

$key = $null
for ($i = 0; $i -lt 5 -and -not $key; $i++) {
    try { $key = (Get-Clipboard -Raw) } catch { Start-Sleep -Milliseconds 300 }
}
if (-not $key) { Write-Host "Clipboard is empty or locked. Copy the key and run this again."; exit 1 }
$key = $key.Trim()
if ($key -notmatch '^[A-Za-z0-9_\-]{32,64}$') {
    Write-Host "Clipboard doesn't look like a Deepgram key (expected 32-64 letters/digits). Nothing written."
    exit 1
}

$lines = @()
if (Test-Path $envFile) { $lines = @(Get-Content $envFile | Where-Object { $_ -notmatch '^\s*DEEPGRAM_API_KEY\s*=' }) }
$lines += "DEEPGRAM_API_KEY=$key"
[System.IO.File]::WriteAllLines($envFile, $lines)   # UTF-8 without BOM, so python-dotenv reads it cleanly

Set-Clipboard -Value " "
Write-Host "Saved DEEPGRAM_API_KEY to .env ($($key.Length) chars). Clipboard cleared."
