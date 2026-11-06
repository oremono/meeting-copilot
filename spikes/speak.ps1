# Speaks text through the default output device with Windows SAPI, so loopback
# capture and speech-to-text can be tested without a real call.
# Usage: powershell -File spikes\speak.ps1 "first sentence" "second sentence" ...
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Lines)
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.Rate = 0
foreach ($line in $Lines) {
    if ($line -match '^pause:(\d+)$') { Start-Sleep -Milliseconds ([int]$Matches[1]); continue }
    $s.Speak($line)
}
