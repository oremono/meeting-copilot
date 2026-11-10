# moves the cursor and left-clicks once (e.g. the cards window's close button).
# Usage: handoff\click.ps1 -X 1230 -Y 410
param([Parameter(Mandatory = $true)][int]$X, [Parameter(Mandatory = $true)][int]$Y)
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Cursor]::Position = New-Object System.Drawing.Point($X, $Y)
Start-Sleep -Milliseconds 200
Add-Type -Namespace Win32 -Name Mouse -MemberDefinition '[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern void mouse_event(int f, int dx, int dy, int d, System.IntPtr e);'
[Win32.Mouse]::mouse_event(0x02, 0, 0, 0, [System.IntPtr]::Zero)  # left down
Start-Sleep -Milliseconds 80
[Win32.Mouse]::mouse_event(0x04, 0, 0, 0, [System.IntPtr]::Zero)  # left up
