# ClubGG registration-worker monitor.
# - Keeps the worker alive (restarts it if the process is gone).
# - Surfaces NEW registration outcomes from bot.log (success / taken / needs_attention /
#   errors / logout) since the last check, tracked by a persistent seen-set so nothing is
#   double-reported and log truncation (worker restart) is survived.
# Output is a concise report the monitoring session relays to the user.
param([switch]$BaselineOnly)
$ErrorActionPreference = 'SilentlyContinue'
$proj   = "C:\Users\Administrator\Downloads\clubgg-bot-cdp\clubgg-bot-cdp"
$botlog = Join-Path $proj "bot.log"
$state  = Join-Path $proj "ops\logs"
if (-not (Test-Path $state)) { New-Item -ItemType Directory $state | Out-Null }
$seenFile = Join-Path $state "monitor_seen.txt"
$outlog   = Join-Path $state "worker_stdout.log"
$errlog   = Join-Path $state "worker_stderr.log"

# 1) Worker alive? (the real entrypoint is run_registration_worker.py)
$worker = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
          Where-Object { $_.CommandLine -like '*run_registration_worker*' }
$restarted = $false
$wpid = $null
if (-not $worker) {
    Set-Location $proj
    $env:MITM_CATALOG_FILE = ""
    $p = Start-Process -FilePath "$proj\.venv\Scripts\python.exe" `
         -ArgumentList "registration_flow\run_registration_worker.py" `
         -RedirectStandardOutput $outlog -RedirectStandardError $errlog `
         -PassThru -WindowStyle Hidden
    $restarted = $true
    Start-Sleep 3
    $wpid = $p.Id
} else { $wpid = $worker.ProcessId }

# 2) Session sanity: the worker needs Administrator Active on the console for clicks.
$q = qwinsta 2>$null
$adminConsole = [bool]($q | Select-String 'console\s+Administrator\s+\d+\s+Active')

# 3) New outcomes from bot.log, deduped by a persistent seen-set.
$seen = @{}
if (Test-Path $seenFile) { Get-Content $seenFile | ForEach-Object { if ($_) { $seen[$_] = $true } } }
$pattern = '\[REG\] .*: registered|\[REG\] .*not registered|verdict=taken|NICKNAME_ALREADY_EXISTS|needs_attention|nickname_unconfirmed|PRE-FLIGHT FAILED|\[ERROR\]|login_status -> logged_out|registration marked REGISTERED|registered_country='
# Benign, self-healing transients (websocket keepalive drop + auto-reconnect, one-off API
# read timeouts). These recover within seconds and never affect registrations, so they are
# NOT reported as events -- only genuine errors are.
$benign = 'keepalive ping failed|Realtime disconnected|Read timed out|ConnectionClosedError|TimeoutError|while closing connection|websockets'
$lines = @()
if (Test-Path $botlog) {
    $lines = Get-Content $botlog | Select-String $pattern | Where-Object { $_.Line -notmatch $benign } | ForEach-Object { $_.Line.Trim() }
}
$new = @()
foreach ($l in $lines) { if (-not $seen.ContainsKey($l)) { $new += $l; $seen[$l] = $true } }
$seen.Keys | Set-Content $seenFile

if ($BaselineOnly) {
    Write-Output "BASELINE set: $($seen.Count) existing outcome line(s) marked as already-seen."
    return
}

# 4) Report
Write-Output "=== ClubGG monitor $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ==="
Write-Output "worker_alive=$([bool]$worker) pid=$wpid restarted=$restarted admin_on_console=$adminConsole new_events=$($new.Count)"
if ($new.Count -gt 0) {
    Write-Output "--- NEW EVENTS ---"
    $new | ForEach-Object { Write-Output $_ }
}
