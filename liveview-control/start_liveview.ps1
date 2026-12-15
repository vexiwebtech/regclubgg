# Reg-box live-view launcher (durable). Faithful env + whole-screen enabled + secret from Machine scope.
# Registered as a logon scheduled task ("ClubGG Live View") so the watch + whole-screen survive reboots.
$ErrorActionPreference = 'SilentlyContinue'
$py = 'C:\Program Files\Python311\python.exe'
$lv = 'C:\Users\Administrator\liveview\liveview_server.py'
$gd = 'C:\Users\Administrator\liveview\keep_clubgg_parked.py'
$hc = 'C:\Users\Administrator\liveview\hide_worker_console.py'

# single-instance: stop the SUPERVISOR FIRST (so it can't relaunch the server we're about to kill),
# then the server itself. Order matters — kill the watchdog before its ward.
$sv = 'C:\Users\Administrator\liveview\liveview_supervisor.ps1'
Get-CimInstance Win32_Process -Filter "name='powershell.exe'" |
    Where-Object { $_.CommandLine -like '*liveview_supervisor*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Milliseconds 300
Get-CimInstance Win32_Process -Filter "name='python.exe'" |
    Where-Object { $_.CommandLine -like '*liveview_server.py*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Milliseconds 500

# Start the supervisor HIDDEN. It owns the liveview_server.py lifecycle (launch + auto-relaunch ~3s after
# any exit/crash) and sets the env (incl. the JWT secret from Machine scope) itself, so a crash self-heals.
Start-Process -FilePath 'powershell.exe' `
    -ArgumentList '-NonInteractive','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-File',"`"$sv`"" `
    -WindowStyle Hidden

# re-pin guard (keeps ClubGG foreground/pinned so it paints + stays in the crop) — start only if absent
if (-not (Get-CimInstance Win32_Process -Filter "name='python.exe'" | Where-Object { $_.CommandLine -like '*keep_clubgg_parked.py*' })) {
    Start-Process -FilePath $py -ArgumentList "`"$gd`"" `
        -RedirectStandardOutput 'C:\Users\Administrator\liveview\keep_parked.out.log' `
        -RedirectStandardError  'C:\Users\Administrator\liveview\keep_parked.err.log' -WindowStyle Hidden
}

# console hider (keeps the worker console off the taskbar for a durable clean whole-screen view) — start if absent
if (-not (Get-CimInstance Win32_Process -Filter "name='python.exe'" | Where-Object { $_.CommandLine -like '*hide_worker_console.py*' })) {
    Start-Process -FilePath $py -ArgumentList "`"$hc`"" `
        -RedirectStandardOutput 'C:\Users\Administrator\liveview\hide_console.out.log' `
        -RedirectStandardError  'C:\Users\Administrator\liveview\hide_console.err.log' -WindowStyle Hidden
}
