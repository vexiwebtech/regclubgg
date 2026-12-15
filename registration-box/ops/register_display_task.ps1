# Register a logon scheduled task that runs ops\ensure_display.ps1 (VDD primary +
# 125% DPI) a few seconds after the console logs in, so the capturable display
# config is restored automatically on every boot. Run from an ELEVATED PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\ops\register_display_task.ps1
$ErrorActionPreference = "Stop"
$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$script = Join-Path $root "ops\ensure_display.ps1"
if (-not (Test-Path $script)) { throw "missing $script" }

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""
# small delay so the display stack + VDD monitor are fully up at logon
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$trigger.Delay = "PT20S"
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 3)

Register-ScheduledTask -TaskName "ClubGG Display Setup" -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Get-ScheduledTask -TaskName "ClubGG Display Setup" | Select-Object TaskName, State | Format-Table -AutoSize
Write-Host "Registered 'ClubGG Display Setup' (AtLogOn +20s) -> $script"
