param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("registration", "session")]
    [string]$WorkerType,

    [string]$TaskName
)

$ErrorActionPreference = "Stop"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")

if (-not $TaskName) {
    $TaskName = "ClubGG $WorkerType Worker"
}

if ($WorkerType -eq "registration") {
    $Launcher = Join-Path $RepoRoot "ops\start_registration_worker_forever.cmd"
} else {
    $Launcher = Join-Path $RepoRoot "ops\start_session_worker_forever.cmd"
}

if (-not (Test-Path $Launcher)) {
    throw "Launcher not found: $Launcher"
}

$Action = New-ScheduledTaskAction -Execute $Launcher -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Days 30) `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

$Task = New-ScheduledTask -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings
Register-ScheduledTask -TaskName $TaskName -InputObject $Task -Force | Out-Null

Write-Host "Registered scheduled task: $TaskName"
Write-Host "Worker type: $WorkerType"
Write-Host "Launcher: $Launcher"
