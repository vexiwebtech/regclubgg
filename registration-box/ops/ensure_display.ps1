# Ensure the headless console renders ClubGG exactly as the bot was calibrated:
#   1) VDD (virtual display) is PRIMARY at 1920x1080
#   2) that display is at 125% DPI  -> ClubGG window = 418x780 (matches the RDP
#      calibration), so every screen's geometry/anchors line up AND capture works.
# Run this at LOGON (so it persists across reboots). Non-elevated is fine.
#   powershell -ExecutionPolicy Bypass -File .\ops\ensure_display.ps1
$ErrorActionPreference = "Continue"
$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

Write-Host "=== Making the VDD the primary display (1920x1080) ==="
& $py (Join-Path $PSScriptRoot "set_vdd_primary.py")
Start-Sleep -Seconds 2
Write-Host "`n=== Setting the VDD display to 125% DPI ==="
& $py (Join-Path $PSScriptRoot "set_vdd_dpi.py")
Write-Host "`nDone. ClubGG should now launch at 418x780 on the capturable VDD."
