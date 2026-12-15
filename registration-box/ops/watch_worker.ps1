param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("registration", "session")]
    [string]$WorkerType,

    [int]$RestartDelaySeconds = 5
)

$ErrorActionPreference = "Stop"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if ($WorkerType -eq "registration") {
    $WorkerScript = Join-Path $RepoRoot "registration_flow\run_registration_worker.py"
} else {
    $WorkerScript = Join-Path $RepoRoot "session_flow\run_session_worker.py"
}

if (-not (Test-Path $Python)) {
    throw "Python venv not found: $Python"
}
if (-not (Test-Path $WorkerScript)) {
    throw "Worker script not found: $WorkerScript"
}

Set-Location $RepoRoot

while ($true) {
    $started = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Write-Host "[$started] Starting ClubGG $WorkerType worker..."

    & $Python $WorkerScript
    $exitCode = $LASTEXITCODE

    $stopped = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Write-Host "[$stopped] ClubGG $WorkerType worker exited with code $exitCode. Restarting in $RestartDelaySeconds seconds..."
    Start-Sleep -Seconds $RestartDelaySeconds
}
