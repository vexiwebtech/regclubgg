# Step 4b: register a SYSTEM scheduled task that runs ops\return_to_console.ps1
# whenever a Remote Desktop session is disconnected (TerminalServices event 24),
# so the bot's desktop is handed to the always-on console and runs survive the
# operator leaving. Run from an elevated PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\ops\install_return_to_console_task.ps1
$ErrorActionPreference = "Stop"
$Script = Join-Path $PSScriptRoot "return_to_console.ps1"
if (-not (Test-Path $Script)) { throw "missing $Script" }

$class = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
$trigger = New-CimInstance -CimClass $class -ClientOnly
$trigger.Enabled = $true
$trigger.Subscription = '<QueryList><Query Id="0" Path="Microsoft-Windows-TerminalServices-LocalSessionManager/Operational"><Select Path="Microsoft-Windows-TerminalServices-LocalSessionManager/Operational">*[System[(EventID=24)]]</Select></Query></QueryList>'

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`""
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)

Register-ScheduledTask -TaskName "ClubGG Return To Console" -Trigger $trigger -Action $action -Principal $principal -Settings $settings -Force | Out-Null
Get-ScheduledTask -TaskName "ClubGG Return To Console" | Select-Object TaskName, State | Format-Table -AutoSize
Write-Host "Registered: 'ClubGG Return To Console' (SYSTEM, on RDP disconnect event 24) -> $Script"
