param(
    [ValidateSet("session", "registration")]
    [string]$Worker = "session",

    [string]$TaskName = ""
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if ([string]::IsNullOrWhiteSpace($TaskName)) {
    $TaskName = "ClubGG-$Worker-Worker"
}

switch ($Worker) {
    "session" {
        $cmd = Join-Path $repoRoot "ops\start_session_worker_forever.cmd"
    }
    "registration" {
        $cmd = Join-Path $repoRoot "ops\start_registration_worker_forever.cmd"
    }
}

if (-not (Test-Path $cmd)) {
    throw "Worker launcher not found at $cmd"
}

$action = New-ScheduledTaskAction -Execute $cmd -WorkingDirectory $repoRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -ExecutionTimeLimit 0 -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings

Register-ScheduledTask -TaskName $TaskName -InputObject $task -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName' for $Worker worker at user logon."
