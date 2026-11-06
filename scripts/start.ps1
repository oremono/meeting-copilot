# Starts the overlay under the kill-switch supervisor, both under pythonw: no console window,
# so nothing on the taskbar or in the tray. Both still show in Task Manager (pythonw.exe and
# the app's claude.exe workers).
#   Ctrl+Alt+Shift+K  kill the app / start it again with the same flags
#   Ctrl+Alt+Shift+Q  kill the app and stop the supervisor
# Output and errors go to logs\copilot.log and logs\supervisor.log.
# Usage: scripts\start.ps1 [copilot.main flags, e.g. --listen --round coding]

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) { Write-Host "No .venv found; see README setup."; exit 1 }

$running = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -match 'copilot\.supervisor' }
if ($running) {
    Write-Host "Already running (pid $(@($running)[0].ProcessId)). Ctrl+Alt+Shift+K kills / restarts the app."
    exit 0
}

# PowerShell 5.1 joins -ArgumentList with bare spaces, so --mic "Headset (WH-1000XM5)" would arrive
# as two words: quote each argument for the Windows command line (CommandLineToArgvW rules).
$argline = (@("-m", "copilot.supervisor") + $args | ForEach-Object {
    $a = "$_"
    if ($a -eq "" -or $a -match '[\s"]') { '"' + ($a -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"' } else { $a }
}) -join " "
$p = Start-Process $pythonw -ArgumentList $argline -WorkingDirectory $root -PassThru
Write-Host "Started (supervisor pid $($p.Id)). Ctrl+Alt+Shift+K kills / restarts, Ctrl+Alt+Shift+Q stops."
