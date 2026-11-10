# dumps the title and text of top-level windows via UI Automation, so the executing
# agent can read the overlay (which screen capture cannot see, by design).
# Usage: handoff\window-text.ps1 [-Filter "cards"]
param([string]$Filter = "")
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::RootElement
$cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Window)
foreach ($win in $root.FindAll([System.Windows.Automation.TreeScope]::Children, $cond)) {
    $name = $win.Current.Name
    if ($Filter -and $name -notmatch $Filter) { continue }
    $text = ""
    $textCond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Text)
    foreach ($t in $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $textCond)) {
        if ($t.Current.Name) { $text += $t.Current.Name + " | " }
    }
    Write-Host "WINDOW: $name"
    Write-Host "  $text"
}
