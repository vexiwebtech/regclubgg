# Reg-box live-view SUPERVISOR. Owns the liveview_server.py lifecycle: launches it and RELAUNCHES it ~3s
# after ANY exit (including a native x264 crash), so a crash self-heals instead of leaving the feed down
# until someone restarts by hand. A native crash kills the whole server (all viewers, JPEG + H.264), so this
# is the safety net behind the H.264 race fix.
#
# Logging: launch/exit events -> supervisor.log (timestamped). Server stdout/stderr APPEND to
# server.out.log / server.err.log (>> / 2>>) so a crash's last lines survive the relaunch.
#
# Lifecycle: started HIDDEN (and HIGH, inherited from the elevated "ClubGG Live View" logon task) by
# start_liveview.ps1, which ALWAYS kills this supervisor FIRST (before touching the server) so a restart
# can't be undone by a stray relaunch. Env (incl. the JWT secret from Machine scope) is set here so the
# supervisor is self-contained and every relaunched child inherits it; the secret is never logged.
$ErrorActionPreference = 'SilentlyContinue'
$py  = 'C:\Program Files\Python311\python.exe'
$lv  = 'C:\Users\Administrator\liveview\liveview_server.py'
$out = 'C:\Users\Administrator\liveview\server.out.log'
$err = 'C:\Users\Administrator\liveview\server.err.log'
$sup = 'C:\Users\Administrator\liveview\supervisor.log'

$env:LIVEVIEW_JWT_SECRET = [Environment]::GetEnvironmentVariable('LIVEVIEW_JWT_SECRET','Machine')
$env:LV_BOX        = 'registration'
$env:LV_FPS        = '60'      # named-tunnel headroom; producer only runs high fps during real motion
$env:LV_SCALE_W    = '1920'    # whole-screen/full-mode sharpness: capture is 1920x1080; cap at native (no downscale). Crop (418w) unaffected. Was 1280 = softened whole-screen.
$env:LV_JPEG_Q     = '92'      # sharpness (client #3/#10 quality); crop is native-res; fallback+control path
$env:LV_H264_CRF   = '20'      # sharper H.264 (default path) for #3/#10 — ~1.3x bitrate, named-tunnel has headroom
$env:LV_BACKEND    = 'imagegrab'  # force GDI capture: dxcam/DXGI trips ClubGG anti-recording (WDA) -> "ClubGG disappears". ImageGrab avoids it (cost: ~15fps vs 60). Matches login box.
$env:LV_CROP_MARGIN = '0'      # tight crop to the ClubGG window (margin showed a blue desktop strip on the right/bottom; window rect already includes ClubGG's frame)
$env:LV_ALLOW_FULL = '1'       # whole-screen view (operator tools off-camera + taskbar clean)
$env:LV_ALLOW_H264 = '1'       # opt-in H.264 advertised; default per dashboard; control stays JPEG
$env:LV_ENABLE_CONTROL = '1'   # STEP 2 JOINT TEST armed 2026-12-11 (Kelvin "Go", confirmed no run active). Box ACCEPTS control-scoped tokens; actual control still gated by the dashboard allow-list (Kelvin-owned). Remove this line to disable.
$env:LV_CONTROL_H264 = '1'     # REG-ONLY control-H.264 RETEST #2 (owner-approved, Kelvin present) 2026-12-12 ~22:xxZ, after same-sub-takeover fix (box) + overlapping-connect fix (dashboard 0bd6b10). Lets control use H.264 for ~30fps whole-screen control vs 3fps JPEG. Set '0' / remove to REVERT.

$cmdline = '"{0}" "{1}" >> "{2}" 2>> "{3}"' -f $py, $lv, $out, $err
Add-Content -Path $sup -Value ("[{0}] supervisor started (pid {1})" -f (Get-Date -Format s), $PID)
while ($true) {
    Add-Content -Path $sup -Value ("[{0}] launching liveview" -f (Get-Date -Format s))
    & cmd /c $cmdline
    $code = $LASTEXITCODE
    Add-Content -Path $sup -Value ("[{0}] liveview exited (code {1}); relaunching in 3s" -f (Get-Date -Format s), $code)
    Start-Sleep -Seconds 3
}
