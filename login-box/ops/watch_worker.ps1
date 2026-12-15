param(
    [Parameter(Mandatory = $true)]
    [string]$WorkerScript,

    [int]$RestartDelaySeconds = 5
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$python = Join-Path $repoRoot ".venv\Scripts\python.exe"
$worker = Join-Path $repoRoot $WorkerScript

if (-not (Test-Path $python)) {
    throw "Python venv not found at $python"
}

if (-not (Test-Path $worker)) {
    throw "Worker script not found at $worker"
}

Set-Location $repoRoot

while ($true) {
    Write-Host "Starting worker: $WorkerScript"
    & $python $worker
    $exitCode = $LASTEXITCODE
    Write-Host "Worker exited with code $exitCode. Restarting in $RestartDelaySeconds second(s)..."
    Start-Sleep -Seconds $RestartDelaySeconds
}
