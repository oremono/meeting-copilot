# sends a global key combo that RegisterHotKey (and the app's dispatch) sees app-wide.
# Usage: handoff\send-combo.ps1 "ctrl+alt+x"     (modifiers: ctrl alt shift; key: a-z 0-9 or names below)
param([Parameter(Mandatory = $true)][string]$Combo)
Add-Type -AssemblyName System.Windows.Forms
$names = @{ "up" = "{UP}"; "down" = "{DOWN}"; "left" = "{LEFT}"; "right" = "{RIGHT}";
            "pgup" = "{PGUP}"; "pgdn" = "{PGDN}"; "space" = " "; "enter" = "{ENTER}" }
$shell = New-Object -ComObject WScript.Shell
$mods = ""
$key = ""
foreach ($part in ($Combo -split '\+')) {
    switch ($part.Trim().ToLower()) {
        "ctrl"  { $mods += "^" }
        "alt"   { $mods += "%" }
        "shift" { $mods += "+" }
        default {
            $k = $_.ToLower()
            $key = if ($names.ContainsKey($k)) { $names[$k] } elseif ($k.Length -eq 1) { $k } else { throw "unknown key: $k" }
        }
    }
}
$shell.SendKeys("$mods($key)")
Start-Sleep -Milliseconds 300
