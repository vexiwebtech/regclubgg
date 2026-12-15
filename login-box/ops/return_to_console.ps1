# Return the bot's desktop session to the physical console after an RDP disconnect.
#
# Why: the bot (pyautogui/SendInput + screen capture) only works while its session
# has a live display. Inside a disconnected/minimized RDP session Windows tears the
# display down: SendInput fails with ERROR_ACCESS_DENIED, the cursor freezes at
# (0,0) and screenshots fail. Moving the session to the console (tscon /dest:console)
# gives it the VM's own always-on display, so runs survive the operator leaving.
#
# Triggered by a SYSTEM scheduled task on TerminalServices-LocalSessionManager
# event 24 (session disconnected). Safe rules:
#   * never touch anything if the console already holds an Active session
#   * prefer the disconnected session that hosts the bot (ClubGG / worker python)
#   * otherwise only act if there is exactly ONE disconnected session for the user
param([int]$DelaySeconds = 5)

$LogDir = Join-Path $PSScriptRoot "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$Log = Join-Path $LogDir "return_to_console.log"
function Write-Log($msg) { "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg" | Out-File -FilePath $Log -Append -Encoding utf8 }

Start-Sleep -Seconds $DelaySeconds

# Parse `query session` (columns: SESSIONNAME USERNAME ID STATE ...)
$sessions = @()
foreach ($line in (query session 2>$null | Select-Object -Skip 1)) {
    $t = ($line -replace '^[> ]', '') -split '\s+' | Where-Object { $_ -ne '' }
    if ($t.Count -lt 3) { continue }
    # Disconnected sessions have no SESSIONNAME column: "<user> <id> Disc"
    if ($t[0] -match '^\d+$') { continue }
    if ($t[1] -match '^\d+$') { $sessions += [pscustomobject]@{ Name = ''; User = $t[0]; Id = [int]$t[1]; State = $t[2] } }
    elseif ($t[2] -match '^\d+$') { $sessions += [pscustomobject]@{ Name = $t[0]; User = $t[1]; Id = [int]$t[2]; State = $t[3] } }
}
# Session 0 ("services") is not a user desktop; a row with no username is an idle
# listener/console, not a user session either.
$sessions = @($sessions | Where-Object { $_.Id -ne 0 -and $_.User -and $_.User -ne 'services' })
Write-Log ("sessions: " + (($sessions | ForEach-Object { "$($_.Name)/$($_.User)/$($_.Id)/$($_.State)" }) -join ' | '))

$consoleActive = $sessions | Where-Object { $_.Name -eq 'console' -and $_.State -eq 'Active' -and $_.User }
if ($consoleActive) { Write-Log "console already active (session $($consoleActive.Id)); nothing to do"; exit 0 }

$disc = @($sessions | Where-Object { $_.State -eq 'Disc' -and $_.User })
if ($disc.Count -eq 0) { Write-Log "no disconnected user session; nothing to do"; exit 0 }

# Which session hosts the bot?
$botSessionIds = @()
foreach ($p in (Get-Process -Name 'ClubGG', 'launcher', 'python', 'powershell' -ErrorAction SilentlyContinue)) {
    try {
        $cmd = (Get-CimInstance Win32_Process -Filter "ProcessId = $($p.Id)").CommandLine
    } catch { $cmd = '' }
    if ($p.ProcessName -eq 'ClubGG' -or $p.ProcessName -eq 'launcher' -or
        ($cmd -and ($cmd -like '*run_registration_worker*' -or $cmd -like '*run_session_worker*' -or $cmd -like '*run_login_worker*' -or $cmd -like '*clubgg_bot*' -or $cmd -like '*watch_worker*'))) {
        $botSessionIds += $p.SessionId
    }
}
$botSessionIds = $botSessionIds | Sort-Object -Unique

$target = $null
$botDisc = @($disc | Where-Object { $botSessionIds -contains $_.Id })
if ($botDisc.Count -ge 1) { $target = $botDisc[0] }
elseif ($disc.Count -eq 1) { $target = $disc[0] }
else {
    # Several disconnected sessions, none running the bot yet: pick the real
    # desktop, i.e. the one with by far the most processes. A stray empty session
    # (a login that landed in a fresh desktop) has only a handful.
    $ranked = $disc | ForEach-Object {
        $sid = $_.Id
        [pscustomobject]@{ S = $_; Procs = @(Get-Process | Where-Object { $_.SessionId -eq $sid }).Count }
    } | Sort-Object Procs -Descending
    Write-Log ("process counts: " + (($ranked | ForEach-Object { "$($_.S.Id)=$($_.Procs)" }) -join ' '))
    if ($ranked.Count -ge 2 -and $ranked[0].Procs -lt ($ranked[1].Procs * 2)) {
        Write-Log "ambiguous: no clear winner by process count; skipping"; exit 0
    }
    $target = $ranked[0].S
}

Write-Log "tscon $($target.Id) /dest:console (user=$($target.User) bot_sessions=$($botSessionIds -join ','))"
& "$env:windir\System32\tscon.exe" $target.Id /dest:console
Write-Log "tscon exit=$LASTEXITCODE"
