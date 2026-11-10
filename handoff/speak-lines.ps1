# speaks lines aloud through the default output device, with a pause between them,
# so the app's loopback capture hears them (driver mode C in handoff\README.md).
# Usage: handoff\speak-lines.ps1 "line one" "line two" [-PauseSeconds 2] [-Rate 0]
param(
    [Parameter(Mandatory = $true, Position = 0, ValueFromRemainingArguments = $true)]
    [string[]]$Lines,
    [double]$PauseSeconds = 2.0,
    [int]$Rate = 0   # -10 .. 10, SAPI speech rate
)
Add-Type -AssemblyName System.Speech
$speak = New-Object System.Speech.Synthesis.SpeechSynthesizer
$speak.Rate = $Rate
foreach ($line in $Lines) {
    Write-Host "speaking: $line"
    $speak.Speak($line)
    Start-Sleep -Seconds $PauseSeconds
}
