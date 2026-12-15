# Install the IddCx Virtual Display Driver (VDD 25.7.23, signed by SignPath) so
# ClubGG's Unity screens render to a capturable virtual display even unattended
# (headless/console/minimized-RDP). Run from an ELEVATED PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\ops\install_virtual_display.ps1
$ErrorActionPreference = "Stop"
$stage  = "C:\VirtualDisplayDriver"
$devcon = "C:\Users\Administrator\Downloads\clubgg-bot-cdp\_vdd\extracted\Dependencies\devcon.exe"
$src    = "C:\Users\Administrator\Downloads\clubgg-bot-cdp\_vdd\extracted\SignedDrivers\x86\VDD"

if (-not (Test-Path "$stage\MttVDD.inf")) {
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    Copy-Item "$src\*" $stage -Force
}
if (-not (Test-Path $devcon)) { throw "devcon.exe not found at $devcon" }

Write-Host "=== Staging driver into the driver store (pnputil /add-driver) ==="
pnputil /add-driver "$stage\MttVDD.inf"

Write-Host "`n=== Creating the virtual display device (devcon install Root\MttVDD) ==="
& $devcon install "$stage\MttVDD.inf" "Root\MttVDD"

Start-Sleep -Seconds 5
Write-Host "`n=== Display devices now ==="
Get-PnpDevice -Class Display | Select-Object Status, FriendlyName | Format-Table -AutoSize
Write-Host "`n=== Video controllers ==="
Get-CimInstance Win32_VideoController | Select-Object Name, VideoModeDescription | Format-Table -AutoSize
Write-Host "`nIf you see a new 'Virtual Display' / 'MttVDD' adapter above, it worked."
Write-Host "To REMOVE later: devcon remove Root\MttVDD   (then pnputil /delete-driver MttVDD.inf /uninstall)"
