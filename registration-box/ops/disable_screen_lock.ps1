# Step 4c: keep the console desktop unlocked and awake. If the screen locks or
# the display sleeps, the input desktop switches away and the bot's SendInput /
# screen capture fail. Run from an elevated PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\ops\disable_screen_lock.ps1
$ErrorActionPreference = "Stop"

# Screensaver / lock for this user
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name ScreenSaveActive -Value "0"
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name ScreenSaverIsSecure -Value "0"
Set-ItemProperty -Path "HKCU:\Control Panel\Desktop" -Name ScreenSaveTimeOut -Value "0"

# Machine inactivity lock policy (0 = never)
New-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System" -Name InactivityTimeoutSecs -Value 0 -PropertyType DWord -Force | Out-Null

# Never turn off the display / sleep / hibernate
powercfg /change monitor-timeout-ac 0
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0

$d = Get-ItemProperty "HKCU:\Control Panel\Desktop"
$p = Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
Write-Host "ScreenSaveActive=$($d.ScreenSaveActive) ScreenSaverIsSecure=$($d.ScreenSaverIsSecure) InactivityTimeoutSecs=$($p.InactivityTimeoutSecs)"
powercfg /query SCHEME_CURRENT SUB_VIDEO VIDEOIDLE | Select-String "Current AC"
Write-Host "Done: screensaver/lock disabled, display/sleep timeouts set to never."
