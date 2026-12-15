"""Phase 2.6 — Live View (+ dormant Control) server. Conforms to docs/live-view-contract.md
(herologic-dashboard). One per box (registration | login).

Capture: DXGI (dxcam) with PIL ImageGrab fallback -> JPEG -> WebSocket.
Auth:    HS256 JWT ("ticket"), 300s, iss=herologic-dashboard aud=hl-live, claim box must
         match THIS box. Secret from env LIVEVIEW_JWT_SECRET (never logged). Token via the
         Sec-WebSocket-Protocol subprotocol "hl-live.jwt.<token>" (server echoes "hl-live.v1"),
         or ?token= fallback. Reject: 4401 bad/expired, 4403 wrong box.
Frames:  binary = JPEG; text = {"type":"hello",...} once; {"type":"blank"} on capture blank.
Bind:    127.0.0.1 only (cloudflared is the sole public path).
Control: input-injection built but DORMANT (needs LV_ENABLE_CONTROL=1 + a control-scoped token);
         off by default and out of Step-1 scope.

Env: LV_BOX(registration|login) LV_PORT(8765) LV_FPS(10) LV_SCALE_W(1280) LV_JPEG_Q(60)
     LIVEVIEW_JWT_SECRET  LV_ENABLE_CONTROL(0)
Deps: py -m pip install --user websockets pyjwt dxcam pillow numpy
"""
import asyncio, io, os, json, time, concurrent.futures
from urllib.parse import urlparse, parse_qs
from PIL import Image
import jwt  # PyJWT
from websockets.asyncio.server import serve

BOX     = os.getenv("LV_BOX", "registration")
HOST    = "127.0.0.1"
PORT    = int(os.getenv("LV_PORT", "8765"))
FPS     = int(os.getenv("LV_FPS", "10"))
SCALE_W = int(os.getenv("LV_SCALE_W", "1280"))
JPEG_Q  = int(os.getenv("LV_JPEG_Q", "60"))
# H.264 quality (lower CRF = higher quality / more bitrate). Client asked for sharper graphics (#3/#10);
# H.264 is the default path so this is the biggest visible lever. 23=encoder default, 20=sharper (poker
# text/cards/chips legibility) at ~1.3x bitrate — fine over the named tunnel + temporal compression on
# the mostly-static ClubGG view. Env-configurable so it can be tuned without a code change.
H264_CRF = int(os.getenv("LV_H264_CRF", "23"))
SECRET  = os.getenv("LIVEVIEW_JWT_SECRET", "")
ENABLE_CONTROL = os.getenv("LV_ENABLE_CONTROL", "0") == "1"
CROP = os.getenv("LV_CROP", "1") != "0"   # crop to the ClubGG window when it's cleanly up (focused view)
# When ClubGG isn't up yet (not launched / off the captured area), stream the FULL desktop instead of
# a "waiting" placeholder, so the operator can watch ClubGG launch and appear. Safe because the box keeps
# every other window minimized (clean wallpaper). An "occluded" ClubGG (a window ON TOP of it) is still
# hidden for privacy (could be the console/editor). Set LV_SHOW_DESKTOP=0 to restore the old placeholder.
SHOW_DESKTOP = os.getenv("LV_SHOW_DESKTOP", "1") != "0"
# Whole-screen ("full") view mode. OFF by default: the box must never stream the full desktop until the
# operator's tools (VS Code/consoles) live on a separate, non-streamed display. Flip to 1 only after that.
ALLOW_FULL = os.getenv("LV_ALLOW_FULL", "0") == "1"
# H.264 (opt-in, VIEW-ONLY) video path. OFF by default. Additive: JPEG stays the default for every connection
# and the ONLY path for CONTROL connections (H.264/decoder buffering adds latency that hurts click accuracy),
# so the take-control feature is literally a different code path and is never touched by this.
try:
    from h264_encoder import H264Encoder
    _H264_OK = True
except Exception as _h264_e:
    _H264_OK = False
    print(f"[h264] encoder import failed ({_h264_e}); H.264 path disabled", flush=True)
ALLOW_H264 = (os.getenv("LV_ALLOW_H264", "0") == "1") and _H264_OK
BLANK_MEAN = 6  # region mean brightness below this => blank (WDA hide / capture failed)
CROP_MARGIN = int(os.getenv("LV_CROP_MARGIN", "10"))  # px of margin around the ClubGG window in the crop so its border/frame is visible (client feedback)
# Whole-screen JPEG send-rate cap. A 1920x1080 JPEG is ~168KB; at full fps that's ~2.5MB/s, which overflows
# the tunnel on the CONTROL path (control is JPEG-forced, so H.264's tiny deltas can't help it). Cap the
# full-JPEG MOTION rate so control-in-whole-screen stays under tunnel throughput. Crop JPEG + H.264 untouched.
FULL_JPEG_FPS = float(os.getenv("LV_FULL_JPEG_FPS", "3"))
FULL_JPEG_PERIOD = (1.0 / FULL_JPEG_FPS) if FULL_JPEG_FPS > 0 else 0.0
# Allow H.264 on the CONTROL path (normally JPEG-forced for low latency). H.264 (decoded via WebCodecs on the
# dashboard, NOT MSE) is ~16x lighter than full-screen JPEG, so it's the only way to get 30fps whole-screen
# control through the tunnel without dropping quality. Clicks are ABSOLUTE coords so video latency can't move
# a click — it only delays what you SEE. Default OFF until the dashboard decodes the control stream via
# WebCodecs; flip LV_CONTROL_H264=1 on both ends together. JPEG stays the automatic fallback.
CONTROL_H264 = os.getenv("LV_CONTROL_H264", "0") == "1"
PRODUCER_FPS_LOG = os.getenv("LV_PRODUCER_FPS_LOG", "0") == "1"   # periodic [producer-fps] diagnostic, off by default
# Live Control (Step 2): control is offered ONLY when ClubGG is "settled" at its pinned window
# (PINNED_RECT, see the Step-2 constraints) and stable for CONTROL_SETTLE_FRAMES frames. The box
# reports control_ready; the dashboard keeps "Take Control" disabled until control_ready=true, so a
# human can't take over during the big/unsettled startup screen (which would break the bot).
PINNED_RECT = (0, 0, 418, 780)
PINNED_TOL = 3
CONTROL_SETTLE_FRAMES = 5

# ---- ClubGG window finder (lightweight reimpl of clubgg_bot.get_clubgg_region; no bot import) ----
import ctypes
from ctypes import wintypes
# DPI awareness MUST be set before any GetWindowRect/WindowFromPoint. At >100% scaling a
# non-DPI-aware process gets SCALED window coords (e.g. ClubGG 334x624) while the capture
# backend (dxcam framebuffer / PIL ImageGrab) returns PHYSICAL pixels (418x780) — so the crop
# would miss ~20% of the window. PER_MONITOR_DPI_AWARE(2) makes the rect physical too.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try: ctypes.windll.user32.SetProcessDPIAware()
    except Exception: pass
_user32 = ctypes.windll.user32
_k32 = ctypes.windll.kernel32
_BLOCKED = ("powershell", "pwsh", "cmd", "windowsterminal", "conhost", "code", "cursor", "python")
def _proc_name(hwnd):
    try:
        pid = wintypes.DWORD(); _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        h = _k32.OpenProcess(0x1000 | 0x0400, False, pid.value)
        if not h: return ""
        try:
            buf = ctypes.create_unicode_buffer(1024); sz = wintypes.DWORD(len(buf))
            if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                return os.path.basename(buf.value).lower()
        finally:
            _k32.CloseHandle(h)
    except Exception:
        pass
    return ""
def _pid_of(hwnd):
    pid = wintypes.DWORD(); _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)); return pid.value

# ClubGG renders its ggpass/registration screens through its OWN msedgewebview2.exe child
# process, whose windows carry a DIFFERENT pid than the top-level "ClubGG" window. A naive gate
# (point.pid must == ClubGG window pid) treats ClubGG's own embedded browser as a foreign window
# covering the screen and blanks a perfectly visible page ("Screen hidden" false positive, and —
# when it flips in and out — flicker). So a sample point counts as ClubGG if it is the ClubGG
# window's own pid, OR a child window of the ClubGG top-level window (WebView2 render HWNDs), OR
# ClubGG's embedded browser process (msedgewebview2.exe) inside ClubGG's own rect. Snapshot-free
# and fully exception-guarded so a gate error can never kill the capture producer.
_GA_ROOT = 2
try:
    _user32.GetAncestor.restype = wintypes.HWND
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
except Exception:
    pass
def _pt_belongs_to_clubgg(x, y, clubgg_hwnd, clubgg_pid):
    try:
        hw = _user32.WindowFromPoint(_POINT(int(x), int(y)))
        if not hw:
            return False
        if _pid_of(hw) == clubgg_pid:
            return True
        if _user32.GetAncestor(hw, _GA_ROOT) == clubgg_hwnd:
            return True
        if _proc_name(hw) == "msedgewebview2.exe":
            return True
    except Exception:
        pass
    return False

_EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
def find_clubgg():
    """-> {'hwnd','pid','rect':(l,t,w,h)} for the ClubGG app window, else None."""
    found = []
    def _cb(hwnd, lparam):
        try:
            if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd): return True
            n = _user32.GetWindowTextLengthW(hwnd)
            if n == 0: return True
            buf = ctypes.create_unicode_buffer(n + 1); _user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value.strip().lower() != "clubgg": return True
            r = wintypes.RECT()
            if not _user32.GetWindowRect(hwnd, ctypes.byref(r)): return True
            w, h = r.right - r.left, r.bottom - r.top
            if w <= 300 or h <= 400: return True
            if any(b in _proc_name(hwnd) for b in _BLOCKED): return True
            found.append({"hwnd": hwnd, "pid": _pid_of(hwnd), "rect": (r.left, r.top, w, h)})
        except Exception:
            pass
        return True
    try:
        _user32.EnumWindows(_EnumProc(_cb), 0)
    except Exception:
        return None
    return max(found, key=lambda d: d["rect"][2] * d["rect"][3]) if found else None

# --- Step-2 re-pin guard -------------------------------------------------------------------------
# Full-desktop control (Step 2) lets the operator reach the whole desktop, so they could drag or resize the
# ClubGG window -- which breaks the bot's click coords (calibrated to PINNED_RECT 418x780 @ (0,0)). This snaps
# it straight back. SWP_NOACTIVATE | SWP_NOZORDER = reposition+resize WITHOUT stealing foreground or raising
# the window, so it never races the bot for focus. It runs ONLY while a controller holds control
# (CONTROL_HOLDER set, which requires LV_ENABLE_CONTROL=1) -> completely inert until control is armed.
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
try:
    _user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, wintypes.UINT]
    _user32.SetWindowPos.restype = wintypes.BOOL
except Exception:
    pass
_last_repin_log = 0.0
def _repin_clubgg(hwnd):
    """Restore the ClubGG window to PINNED_RECT (no activate, no z-change). Logs at most ~1/sec."""
    global _last_repin_log
    try:
        pl, pt, pw, ph = PINNED_RECT
        _user32.SetWindowPos(hwnd, 0, pl, pt, pw, ph, _SWP_NOZORDER | _SWP_NOACTIVATE)
        now = time.time()
        if now - _last_repin_log > 1.0:
            print(f"[repin] ClubGG off pin -> restored to {PINNED_RECT}", flush=True)
            _last_repin_log = now
    except Exception as e:
        print("[repin] err:", e, flush=True)

class _POINT(ctypes.Structure): _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
def _pid_at(x, y):
    try:
        hw = _user32.WindowFromPoint(_POINT(int(x), int(y)))
        return _pid_of(hw) if hw else 0
    except Exception:
        return 0
def unoccluded(info, grid=5, inset=6):
    """True only if a GRID of sample points across the ClubGG rect all belong to ClubGG's
    process (nothing — console, editor, dialog, toast/tooltip — is on top of it). A dense grid
    (default 5x5=25 points) so a small window lying between points can't slip through, unlike a
    centre+4-corners probe. Privacy gate for the crop. WindowFromPoint is cheap; this only runs
    while a viewer is connected."""
    try:
        l, t, w, h = info["rect"]; pid = info["pid"]; hwnd = info["hwnd"]
        span = max(grid - 1, 1)
        xs = [l + inset + int((w - 2 * inset) * i / span) for i in range(grid)]
        ys = [t + inset + int((h - 2 * inset) * j / span) for j in range(grid)]
        for x in xs:
            for y in ys:
                if not _pt_belongs_to_clubgg(x, y, hwnd, pid):
                    return False
        return True
    except Exception:
        return False
def _frame_origin():
    # Both backends capture the PRIMARY display only (dxcam primary output; ImageGrab all_screens=False), whose
    # top-left maps to captured-frame (0,0). ClubGG is pinned at (0,0) within the primary, so screen coords ==
    # captured-frame coords.
    return 0, 0


def _encode_jpeg(arr):
    """Encode a numpy RGB frame to JPEG bytes. Used by the pump for the (capped, rare) JPEG full-screen path so
    the heavy 1920x1080 encode doesn't run in the 30fps producer loop."""
    b = io.BytesIO(); Image.fromarray(arr).save(b, format="JPEG", quality=JPEG_Q); return b.getvalue()

BACKEND = None
# LV_BACKEND=imagegrab FORCES the GDI/ImageGrab path and skips dxcam. Needed because dxcam's DXGI
# Desktop-Duplication capture TRIGGERS ClubGG's anti-recording: ClubGG sets WDA_EXCLUDEFROMCAPTURE on
# its own window for ~55s after a viewer connects, so capture sees THROUGH it to the desktop ("ClubGG
# disappeared"). ImageGrab (GDI BitBlt) does NOT trip that protection (confirmed A/B on the login box),
# at the cost of fps (~15 vs dxcam ~43). Not a bypass — GDI still honors WDA; we just don't use the
# capture path ClubGG defends against. Default stays dxcam (with ImageGrab as the import fallback).
_force_backend = os.getenv("LV_BACKEND", "").strip().lower()
if _force_backend == "imagegrab":
    from PIL import ImageGrab; BACKEND = "imagegrab"
else:
    try:
        import dxcam; BACKEND = "dxcam"
    except Exception:
        from PIL import ImageGrab; BACKEND = "imagegrab"

latest = {"jpeg": None, "ts": 0.0, "w": SCALE_W, "h": int(SCALE_W * 9 / 16), "blank": False, "btype": "blank",
          "control_ready": False,
          # whole-screen ("full") view frame — populated only when LV_ALLOW_FULL and a viewer is in full mode
          "jpeg_full": None, "ts_full": 0.0, "w_full": SCALE_W, "h_full": int(SCALE_W * 9 / 16), "blank_full": False,
          # raw RGB arrays for the H.264 path (populated only when an H.264 viewer is connected); the per-connection
          # H.264 pump encodes these. NOT set when no H.264 viewer, so the JPEG path pays nothing.
          "rgb": None, "rgb_ts": 0.0, "rgb_full": None, "rgb_full_ts": 0.0}
CLIENTS = 0
WANT_FULL = 0   # number of connected viewers currently in full mode (gates the producer's full-frame encode)
WANT_H264 = 0   # number of connected H.264 viewers (gates storing raw RGB frames for the encoders)
# x264-exhaustion backoff: avcodec_open2 can start failing after many encoder opens (PyAV/libx264 not
# releasing promptly). When it fails we DISABLE H.264 process-wide for a cooldown and serve JPEG, so the
# dashboard stops re-asking H.264 on reconnect -> no fail/close/reconnect/re-ask loop (that loop is what
# turns a transient blip into "stuck loading" and ACCELERATES the exhaustion). Each failure re-arms the
# cooldown; once failures stop (e.g. a server restart clears x264) H.264 re-enables automatically.
H264_COOLDOWN_SECS = float(os.getenv("LV_H264_COOLDOWN", "600"))
_H264_COOLDOWN_UNTIL = 0.0
def _h264_ok():
    return ALLOW_H264 and time.time() >= _H264_COOLDOWN_UNTIL
def _h264_trip(reason):
    global _H264_COOLDOWN_UNTIL
    _H264_COOLDOWN_UNTIL = time.time() + H264_COOLDOWN_SECS
    print(f"[h264] DISABLED {int(H264_COOLDOWN_SECS)}s ({reason}) -> JPEG; hello/set_codec stop offering H.264 (breaks reconnect loop)", flush=True)
# One-controller handoff (Step 2): a control-scoped connection IS the controller (per the dashboard's
# connection-based model: Take Control = reconnect with a control ticket, Release = reconnect as view).
# Only ONE control connection is granted at a time; a second is denied. While a controller holds, the
# box writes a control-lock FILE that the bot reads and PAUSES on, so the human and the bot never fight.
CONTROL_HOLDER = None
CONTROL_HOLDER_SUB = None
CONTROL_LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "control_active.json")
CONTROL_LOCK_TTL = 10.0   # bot treats the lock as released if it hasn't been refreshed within this many s
                          # (so a crashed/hung controller can't pause the bot forever)

def _write_control_lock(claims):
    try:
        with open(CONTROL_LOCK_PATH, "w") as f:
            json.dump({"active": True, "box": BOX, "sub": claims.get("sub"),
                       "animator_id": claims.get("animator_id"), "since": time.time(),
                       "expires": time.time() + CONTROL_LOCK_TTL}, f)
    except Exception as e:
        print("[control] lock write err:", e, flush=True)

def _refresh_control_lock():
    try:
        with open(CONTROL_LOCK_PATH, "r") as f:
            d = json.load(f)
        d["expires"] = time.time() + CONTROL_LOCK_TTL
        with open(CONTROL_LOCK_PATH, "w") as f:
            json.dump(d, f)
    except Exception:
        pass

def _clear_control_lock():
    try:
        if os.path.exists(CONTROL_LOCK_PATH):
            os.remove(CONTROL_LOCK_PATH)
    except Exception:
        pass

# --- Step-2 operator-pause / manual-priority (auto_control.json) ----------------------------------
# Decouples the bot's auto-play from the control HOLD (the old control_active.json pause). The bot now
# pauses ONLY when the operator presses Stop Auto, and YIELDS ~1.5s after any manual input (manual-priority,
# client-agreed). The BOX owns this file + the 15-min safety auto-clear; the bot just reads auto_paused +
# last_manual_input_ts. Writes are atomic (tmp + os.replace) so the bot never reads a half-written file.
AUTO_CONTROL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_control.json")
AUTO_CLEAR_SECONDS = 900.0    # Stop Auto auto-clears after this long with no operator connected (anti-strand safety)
_auto_state = {"auto_paused": False, "paused_since": None, "last_manual_input_ts": 0.0,
               "holder_last_seen": 0.0, "box": BOX, "holder_sub": None}
_last_manual_write = 0.0
_auto_last_write_mtime = 0.0   # mtime right after OUR last write, to detect external (box-side) edits

def _write_auto_control():
    global _auto_last_write_mtime
    try:
        tmp = AUTO_CONTROL_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_auto_state, f)
        os.replace(tmp, AUTO_CONTROL_PATH)   # atomic swap
        try: _auto_last_write_mtime = os.path.getmtime(AUTO_CONTROL_PATH)
        except Exception: pass
    except Exception as e:
        print("[auto] write err:", e, flush=True)

def _auto_external_reload():
    """Adopt a box-side manual edit of auto_control.json (e.g. clearing a stuck operator-pause) WITHOUT a
    live-view restart: if the file changed on disk since OUR last write (and no controller is actively
    rewriting it every 2s), pull the new values into memory so hello/status + the bot see the change."""
    global _auto_last_write_mtime
    try:
        m = os.path.getmtime(AUTO_CONTROL_PATH)
    except Exception:
        return
    if abs(m - _auto_last_write_mtime) < 1e-6:
        return   # unchanged since we wrote it -> nothing external happened
    try:
        with open(AUTO_CONTROL_PATH, "r") as f:
            d = json.load(f)
    except Exception:
        return
    changed = False
    for k in ("auto_paused", "paused_since", "last_manual_input_ts", "holder_last_seen", "holder_sub"):
        if k in d and _auto_state.get(k) != d[k]:
            _auto_state[k] = d[k]; changed = True
    _auto_last_write_mtime = m
    if changed:
        print(f"[auto] external edit adopted -> auto_paused={_auto_state['auto_paused']}", flush=True)

def _load_auto_control():
    """Reload a persisted pause at startup so Stop stays sticky across live-view restarts; apply the 15-min
    safety on load. Does NOT create the file when absent (it appears on the first control event)."""
    try:
        with open(AUTO_CONTROL_PATH, "r") as f:
            d = json.load(f)
    except Exception:
        return
    try:
        if d.get("auto_paused") and (time.time() - float(d.get("holder_last_seen", 0) or 0) > AUTO_CLEAR_SECONDS):
            d["auto_paused"] = False; d["paused_since"] = None   # stale pause past the safety window
        for k in list(_auto_state.keys()):
            if k in d: _auto_state[k] = d[k]
        _auto_state["box"] = BOX
        _write_auto_control()
        print(f"[auto] loaded persisted state auto_paused={_auto_state['auto_paused']}", flush=True)
    except Exception as e:
        print("[auto] load err:", e, flush=True)

def _set_auto_paused(paused, sub=None):
    _auto_state["auto_paused"] = bool(paused)
    _auto_state["paused_since"] = time.time() if paused else None
    if sub is not None:
        _auto_state["holder_sub"] = sub
    _write_auto_control()
    print(f"[auto] {'PAUSED' if paused else 'RESUMED'} by sub={sub}", flush=True)

def _stamp_manual_input():
    """Mark operator activity on every injected input; throttle disk writes to ~4/s."""
    global _last_manual_write
    _auto_state["last_manual_input_ts"] = time.time()
    now = time.time()
    if now - _last_manual_write >= 0.25:
        _last_manual_write = now
        _write_auto_control()

def _refresh_holder_seen(sub=None):
    _auto_state["holder_last_seen"] = time.time()
    if sub is not None:
        _auto_state["holder_sub"] = sub
    _write_auto_control()

def _auto_clear_check():
    """15-min safety: clear a sticky pause if no operator has been seen for AUTO_CLEAR_SECONDS."""
    if _auto_state["auto_paused"] and (time.time() - (_auto_state["holder_last_seen"] or 0) > AUTO_CLEAR_SECONDS):
        _set_auto_paused(False)
        print("[auto] 15-min safety auto-clear (no operator) -> resumed", flush=True)

async def producer():
    global CLIENTS
    if BACKEND == "dxcam":
        cam = dxcam.create(output_color="RGB")
        # NON-blocking single-shot grab. cam.grab() returns the current frame, or None if the desktop is
        # UNCHANGED since the last grab (static screen). video_mode's get_latest_frame() instead BLOCKS
        # until the next DXGI frame, which never comes on a motionless screen (e.g. the idle desktop) ->
        # latest['ts'] froze -> pump only sent the 3.5s keepalive -> the viewer's ~2s stall timer dropped
        # the socket -> reconnect flicker. With a non-blocking grab we re-emit the last good frame (below)
        # so the producer keeps ticking at FPS and the viewer always has fresh frames.
        _dx = cam.grab
        def grab():
            f = _dx()
            return Image.fromarray(f) if f is not None else None
    else:
        # PRIMARY display only (all_screens=False). ClubGG runs on the primary and is pinned at (0,0) / launches
        # inside the primary on both boxes, so primary-only always captures it; the 2nd (operator-tools) display
        # at x>0 is intentionally NEVER captured (whole-screen security). Primary-only is ALSO the fast path
        # (~30fps vs ~22fps for a whole-desktop grab+crop). (The whole-desktop grab tried 2026-12-12 was
        # unnecessary — the "early screens hidden" symptom was the H.264 odd-size bug + tunnel, not capture area.)
        grab = lambda: ImageGrab.grab(all_screens=False)
    print(f"[producer] backend={BACKEND} box={BOX} fps={FPS}", flush=True)
    import numpy as np
    period = 1.0 / FPS
    last_img = None
    settled = 0
    last_find = 0.0          # fps opt: cache the ClubGG window-find (it's pinned/stable) instead of
    find_cache = None        # re-enumerating every frame; re-find ~3x/sec. Biggest per-frame CPU saver.
    last_emit = 0.0
    FLOOR_FPS = float(os.getenv("LV_FLOOR_FPS", "15"))   # min send rate on a STATIC screen (re-sends the last
    FLOOR_PERIOD = 1.0 / FLOOR_FPS if FLOOR_FPS > 0 else 1e9  # frame, no re-encode) so the fps readout stays healthy
    while True:
        t0 = time.time()
        if PRODUCER_FPS_LOG:
            if "_PF_T" not in globals(): globals()["_PF_T"] = t0; globals()["_PF_N"] = 0
            globals()["_PF_N"] += 1
            if t0 - globals()["_PF_T"] >= 3.0:
                print(f"[producer-fps] {globals()['_PF_N']/(t0-globals()['_PF_T']):.1f} full={WANT_FULL} h264={WANT_H264} clients={CLIENTS}", flush=True)
                globals()["_PF_N"] = 0; globals()["_PF_T"] = t0
        if CLIENTS <= 0:                      # lazy: no capture work when nobody is watching
            await asyncio.sleep(0.3); continue
        # Non-blocking grab off the event loop. Returns None when the screen is UNCHANGED since the last grab
        # (static desktop/page). On a STATIC screen we SKIP the frame entirely (no re-encode, no ts bump): the
        # viewer stays fed by pump()'s 3.5s keepalive, which re-sends the last frame. Skipping is what lets FPS
        # run high during real motion WITHOUT burning CPU or flooding bandwidth with identical frames on a
        # still table — and new content (ClubGG launching, a window covering it, an animation) always arrives
        # as a fresh grab, so transitions are never missed.
        try: img = await asyncio.get_running_loop().run_in_executor(None, grab)
        except Exception as e: print("[producer] grab err:", e, flush=True); img = None
        if img is None:
            # Static screen (dxcam: no change). Re-emit the LAST frame at a FLOOR rate (throttled re-encode)
            # so the crop AND the whole-screen frame stay fresh for whatever mode each viewer is in, the view
            # stays live, and the fps readout stays healthy between table actions — without flooding at full
            # FPS. Real motion (a changed grab returns a frame) takes the full-rate path below.
            now = time.time()
            if last_img is None or now - last_emit < FLOOR_PERIOD:
                await asyncio.sleep(max(0.0, period - (time.time() - t0))); continue
            img = last_img
        else:
            last_img = img
        last_emit = time.time()   # committed to emitting this frame (new grab or floor re-emit)
        if img.mode != "RGB": img = img.convert("RGB")   # dxcam already RGB -> skip redundant copy
        # Whole-screen ("full") view = the entire primary (poker) display (the grab is already primary-only, so
        # the 2nd operator-tools display is never included). Encoded from the PRE-CROP frame (independent of the
        # ClubGG crop/occlusion). Lazy + gated: only when LV_ALLOW_FULL and a viewer is in full mode.
        if ALLOW_FULL and WANT_FULL > 0:
            fimg = img
            if SCALE_W and fimg.width > SCALE_W:
                fimg = fimg.resize((SCALE_W, int(fimg.height * SCALE_W / fimg.width)))
            farr = np.asarray(fimg)
            # SAMPLED mean (every 8th px) — a full 1920x1080 .mean() upcasts 6.2M uint8 to float64 (~20-30ms),
            # which alone halved the producer loop to ~16fps when a full viewer was connected. Sampling is ~60x
            # cheaper and just as good for blank/WDA detection. (The crop path already samples.)
            fblank = bool(farr[::8, ::8].mean() < BLANK_MEAN)
            # Store the RAW full frame only. The expensive 1920x1080 JPEG encode is NOT done here — at the
            # producer's ~30fps it would halve the loop rate (whole-screen dropped to ~14fps). H.264 full viewers
            # encode from rgb_full; the rare JPEG full viewer (control fallback, capped at FULL_JPEG_FPS) encodes
            # in the pump on send (3fps, cheap). This is what lets whole-screen reach ~30fps.
            latest["rgb_full"] = farr; latest["rgb_full_ts"] = time.time()
            latest.update(ts_full=time.time(), w_full=fimg.width, h_full=fimg.height, blank_full=fblank)
        blank_reason = None
        if CROP:
            nowf = time.time()
            if find_cache is None or (nowf - last_find) >= 0.33:   # re-find ~3x/sec; ClubGG is pinned so the rect is stable between
                info = find_clubgg()
                unocc = unoccluded(info) if info else False
                find_cache = (info, unocc); last_find = nowf
            else:
                info, unocc = find_cache
            # control_ready (Step 2 gate): ClubGG present, unobstructed, and settled at the pinned window
            # (PINNED_RECT) stable for CONTROL_SETTLE_FRAMES. The dashboard enables "Take Control" only then.
            if info and unocc:
                l0, t0, w0, h0 = info["rect"]
                pinned = (abs(l0 - PINNED_RECT[0]) <= PINNED_TOL and abs(t0 - PINNED_RECT[1]) <= PINNED_TOL
                          and abs(w0 - PINNED_RECT[2]) <= PINNED_TOL and abs(h0 - PINNED_RECT[3]) <= PINNED_TOL)
            else:
                pinned = False
            settled = settled + 1 if pinned else 0
            latest["control_ready"] = settled >= CONTROL_SETTLE_FRAMES
            # Step-2 re-pin guard: while a controller holds control, full-desktop input could drag/resize
            # ClubGG -> snap it back to PINNED_RECT so the bot's click coords stay valid. Checked on geometry
            # alone (independent of occlusion: a window on top doesn't move ClubGG). Inert unless control held.
            if CONTROL_HOLDER is not None and info:
                rl, rt, rw, rh = info["rect"]
                if not (abs(rl - PINNED_RECT[0]) <= PINNED_TOL and abs(rt - PINNED_RECT[1]) <= PINNED_TOL
                        and abs(rw - PINNED_RECT[2]) <= PINNED_TOL and abs(rh - PINNED_RECT[3]) <= PINNED_TOL):
                    _repin_clubgg(info["hwnd"])
            if not info:
                blank_reason = "no_window"
            elif not unocc:
                blank_reason = "occluded"        # something is on top of the ClubGG rect -> never show it
            else:
                ox, oy = _frame_origin(); l, t, w, h = info["rect"]
                # Expand by CROP_MARGIN so the ClubGG window border/frame stays visible (client wanted the border seen).
                fx, fy = max(0, l - ox - CROP_MARGIN), max(0, t - oy - CROP_MARGIN)
                fx2, fy2 = min(img.width, l - ox + w + CROP_MARGIN), min(img.height, t - oy + h + CROP_MARGIN)
                if fx2 - fx < 50 or fy2 - fy < 50:
                    blank_reason = "offscreen"
                else:
                    img = img.crop((fx, fy, fx2, fy2))
        # When ClubGG isn't up (not launched / off the captured area), show the FIXED ClubGG window REGION
        # of the desktop (PINNED_RECT = the same 418x780 the live crop uses) instead of the whole desktop —
        # so the idle view is the SAME small size as the ClubGG view (not a big wide desktop), and you still
        # see ClubGG appear in that region when it launches. NOT for "occluded" (a window on top of ClubGG
        # may be the console/editor -> stay hidden for privacy). The box keeps other windows minimized.
        if blank_reason and SHOW_DESKTOP and blank_reason in ("no_window", "offscreen"):
            ox, oy = _frame_origin(); pl, pt, pw, ph = PINNED_RECT
            fx, fy = max(0, pl - ox), max(0, pt - oy)
            fx2, fy2 = min(img.width, pl - ox + pw), min(img.height, pt - oy + ph)
            if fx2 - fx >= 50 and fy2 - fy >= 50:
                img = img.crop((fx, fy, fx2, fy2))   # idle view = the 418x780 ClubGG region, matches the live crop
            if latest.get("desktop_reason") != blank_reason:
                print(f"[desktop] {blank_reason} -> streaming ClubGG-region crop ({pw}x{ph})", flush=True)
                latest["desktop_reason"] = blank_reason
            blank_reason = None
        else:
            latest["desktop_reason"] = None
        if blank_reason:
            # "blank" = ClubGG present but something is on top of it -> viewer shows "screen hidden"
            # (privacy). With LV_SHOW_DESKTOP=0, "idle" (no window) shows "waiting for a registration".
            btype = "idle" if blank_reason == "no_window" else "blank"
            if latest.get("blank") is not True or latest.get("btype") != btype:
                print(f"[blank] {blank_reason} -> {btype}", flush=True)
            latest.update(ts=time.time(), blank=True, btype=btype)
            await asyncio.sleep(max(0.0, period - (time.time() - t0))); continue
        if SCALE_W and img.width > SCALE_W:
            img = img.resize((SCALE_W, int(img.height * SCALE_W / img.width)))
        arr = np.asarray(img)
        blank = bool(arr[::4, ::4].mean() < BLANK_MEAN)    # sampled mean (16x fewer px) — WDA_EXCLUDEFROMCAPTURE blanks the region
        if WANT_H264 > 0:
            latest["rgb"] = arr; latest["rgb_ts"] = time.time()   # raw for the H.264 crop encoders
        buf = io.BytesIO(); img.save(buf, format="JPEG", quality=JPEG_Q)
        latest.update(jpeg=buf.getvalue(), ts=time.time(), w=img.width, h=img.height, blank=blank, btype="blank")
        await asyncio.sleep(max(0.0, period - (time.time() - t0)))

def _extract_token(ws):
    # subprotocol ONLY: "hl-live.v1, hl-live.jwt.<token>". No ?token= fallback — the viewer never
    # uses it, and a query-string token can leak into proxy/tunnel access logs.
    raw = ws.request.headers.get("Sec-WebSocket-Protocol", "")
    for part in [p.strip() for p in raw.split(",")]:
        if part.startswith("hl-live.jwt."):
            return part[len("hl-live.jwt."):]
    return ""

def verify(token):
    """-> (claims, None) ok | (None, 4401) bad/expired | (None, 4403) wrong box"""
    if not SECRET or not token:
        return None, 4401
    try:
        claims = jwt.decode(token, SECRET, algorithms=["HS256"], audience="hl-live",
                            issuer="herologic-dashboard",
                            options={"require": ["exp", "iat", "sub", "animator_id", "box"]})
    except jwt.ExpiredSignatureError:
        return None, 4401
    except Exception:
        return None, 4401
    if claims.get("box") != BOX:
        return None, 4403
    return claims, None

async def handler(ws):
    global CLIENTS, CONTROL_HOLDER, CONTROL_HOLDER_SUB, WANT_FULL, WANT_H264
    claims, code = verify(_extract_token(ws))
    if code:
        try: await ws.close(code=code, reason="unauthorized" if code == 4401 else "wrong box")
        except Exception: pass
        print(f"[auth] reject {code}", flush=True); return
    is_ctrl = ENABLE_CONTROL and claims.get("scope") == "control"
    mode = {"v": "clubgg"}   # per-connection view mode (clubgg|full); mutated by set_mode in drain()
    codec = {"v": "jpeg"}    # per-connection wire codec (jpeg|h264); h264 only for VIEW conns when LV_ALLOW_H264
    holds_control = False
    if is_ctrl:
        if CONTROL_HOLDER is not None and CONTROL_HOLDER_SUB == claims.get("sub"):
            # SAME-SUB TAKEOVER: the same operator (dashboard user id) is re-taking control — a reconnect, a
            # refresh, or a new tab. The existing holder is almost always a dead/orphan socket that never
            # released (e.g. an overlapping connect left it open), which otherwise wedges control with
            # "DENIED held by <same sub>" forever. Close the old holder (4409) + release the lock, then grant
            # the new one below. The viewer never auto-retakes after 4409, so two tabs won't ping-pong.
            print(f"[control] same-sub takeover: closing stale holder sub={CONTROL_HOLDER_SUB}", flush=True)
            _old = CONTROL_HOLDER
            CONTROL_HOLDER = None; CONTROL_HOLDER_SUB = None
            try: await _old.close(code=4409, reason="control taken over (same user)")
            except Exception: pass
        elif CONTROL_HOLDER is not None:
            # A DIFFERENT user holds control: deny (one controller at a time; never two driving ClubGG).
            try: await ws.send(json.dumps({"type": "control_denied", "holder": CONTROL_HOLDER_SUB}))
            except Exception: pass
            print(f"[control] DENIED (held by {CONTROL_HOLDER_SUB}) sub={claims.get('sub')}", flush=True)
            try: await ws.close(code=4409, reason="control already held")
            except Exception: pass
            return
        CONTROL_HOLDER = ws; CONTROL_HOLDER_SUB = claims.get("sub"); holds_control = True
        _write_control_lock(claims)   # one-controller lock + audit (bot pause is now driven by auto_control, not this)
        _refresh_holder_seen(claims.get("sub"))   # start the operator-seen clock (feeds the 15-min pause safety)
        print(f"[control] GRANTED sub={claims.get('sub')} animator={claims.get('animator_id')}", flush=True)
    CLIENTS += 1
    print(f"[{time.strftime('%H:%M:%S')}] [client+] sub={claims.get('sub')} animator={claims.get('animator_id')} ctrl={is_ctrl} hold={holds_control} n={CLIENTS}", flush=True)
    try:
        # per-connection H.264 encoder state. Initialized BEFORE the hello send so the finally block can never
        # hit an unbound name if that send fails (client vanished in the auth->hello window).
        h264_enc = None; h264_cfg_sent = False; h264_emode = None; h264_last_rgb = 0.0
        # Dedicated SINGLE-THREAD executor for this connection's encoder. encode() and close() both run on it,
        # so they are serialized on one thread and can NEVER touch the native x264 CodecContext concurrently
        # (a concurrent encode+close is a use-after-free -> 0xc0000005 native crash that kills the whole server).
        h264_exec = None
        await ws.send(json.dumps({"type": "hello", "box": BOX, "w": latest["w"], "h": latest["h"], "fps": FPS,
                                  "control_enabled": ENABLE_CONTROL,
                                  "control_ready": bool(latest.get("control_ready")),
                                  "control_active": holds_control,
                                  "auto_paused": bool(_auto_state["auto_paused"]),
                                  "full_available": ALLOW_FULL,
                                  "h264_available": _h264_ok()}))
        last_ts = 0.0; last_blank = None; last_send = 0.0; last_cr = None; last_lock = 0.0; last_ap = None; last_full_send = 0.0
        async def pump():
            nonlocal last_ts, last_blank, last_send, last_cr, last_lock, last_ap, last_full_send, h264_enc, h264_cfg_sent, h264_emode, h264_last_rgb, h264_exec
            while True:
                now = time.time()
                # Keep the bot-pause lock fresh while this controller holds, so it never expires mid-session.
                if holds_control and now - last_lock > 2.0:
                    _refresh_control_lock(); _refresh_holder_seen(claims.get("sub")); last_lock = now
                # Push a control_ready / auto_paused change immediately so the dashboard can enable/disable
                # "Take Control" in step with ClubGG settling (startup gate) and show the right Stop/Resume state.
                # Full/desktop mode: control_ready is forced TRUE — the operator NEEDS to cover ClubGG (open
                # menus/folders/apps), so gating input on ClubGG being pinned+uncovered would lock them out of
                # exactly what desktop mode is for. "Only ClubGG" mode still uses the pinned+uncovered gate.
                cr = (True if mode["v"] == "full" else bool(latest.get("control_ready"))); ap = bool(_auto_state["auto_paused"])
                if cr != last_cr or ap != last_ap:
                    await ws.send(json.dumps({"type": "status", "control_ready": cr, "auto_paused": ap}))
                    last_cr = cr; last_ap = ap
                # send on new frame, OR re-send the current frame/blank every ~3.5s as a keepalive so
                # the viewer's 10s stall timer never trips — even when ClubGG's screen is static and
                # dxcam produces no new frame (otherwise a still page = dead air = drop/reconnect flicker).
                if codec["v"] == "h264":
                    # VIEW-ONLY H.264: encode this connection's current-mode raw frame -> [1B flag 1=key/0=delta][Annex-B AU].
                    # h264_config (with the real SPS-derived codec string) is sent BEFORE the first binary of each size.
                    _cur = mode["v"]
                    _raw = latest["rgb_full"] if _cur == "full" else latest["rgb"]
                    _raw_ts = latest["rgb_full_ts"] if _cur == "full" else latest["rgb_ts"]
                    if _raw is not None:
                        _h, _w = int(_raw.shape[0]), int(_raw.shape[1])
                        if h264_exec is None:
                            h264_exec = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                        # Compare against the ROUNDED-to-even size the encoder actually uses (H264Encoder rounds
                        # width/height down to even). Comparing against raw _w/_h would mismatch on every odd-sized
                        # frame (e.g. the 545x1007 banner -> enc 544) and rebuild a new x264 context + resend
                        # h264_config every frame = CPU spike, stutter, churn.
                        if h264_enc is None or h264_emode != _cur or h264_enc.width != (_w & ~1) or h264_enc.height != (_h & ~1):
                            if h264_enc is not None:
                                # close the OLD encoder ON the same single thread (serialized after any in-flight encode)
                                _old = h264_enc
                                try: await asyncio.get_running_loop().run_in_executor(h264_exec, _old.close)
                                except Exception: pass
                            try:
                                h264_enc = H264Encoder(_w, _h, fps=FPS, crf=H264_CRF); h264_emode = _cur
                                h264_cfg_sent = False; h264_last_rgb = 0.0
                            except Exception as _ee:
                                # x264 avcodec_open2 can fail (resource exhaustion / libx264 limit). DON'T crash the
                                # handler (that would close 1000 -> viewer reconnects -> re-asks h264 -> loop). Fall
                                # back to JPEG for THIS connection so it keeps streaming.
                                print(f"[h264] encoder open FAILED ({type(_ee).__name__}: {_ee}); connection falls back to JPEG", flush=True)
                                _h264_trip("avcodec_open2")
                                h264_enc = None; codec["v"] = "jpeg"
                                globals()["WANT_H264"] = max(0, globals().get("WANT_H264", 0) - 1)
                                await asyncio.sleep(1.0 / (FPS * 2)); continue
                        if _raw_ts != h264_last_rgb or now - last_send > 3.5:
                            try:
                                _aus = await asyncio.get_running_loop().run_in_executor(h264_exec, h264_enc.encode, _raw)
                            except Exception as _ee:
                                # H.264 encode failed. avcodec_open2 fires on the FIRST encode and can fail under x264
                                # resource exhaustion. Two cases:
                                print(f"[h264] encode FAILED ({type(_ee).__name__}: {_ee})", flush=True)
                                _h264_trip("encode")
                                try: h264_enc.close()
                                except Exception: pass
                                h264_enc = None
                                globals()["WANT_H264"] = max(0, globals().get("WANT_H264", 0) - 1)
                                if h264_cfg_sent:
                                    # h264_config was ALREADY sent -> sending JPEG bytes now would hit the viewer's
                                    # decoder-error path and PERMANENTLY disable H.264 for the tab. Close clean instead;
                                    # the viewer reconnects and re-asks H.264 (one reconnect, not a permanent downgrade).
                                    print("[h264] post-config encode fail -> close 1000 h264_encode_error", flush=True)
                                    try: await ws.close(code=1000, reason="h264_encode_error")
                                    except Exception: pass
                                    return
                                # pre-config (the avcodec_open2 exhaustion case): no config sent -> safe to stream JPEG.
                                codec["v"] = "jpeg"
                                print("[h264] pre-config open failure -> connection falls back to JPEG (no h264_config sent)", flush=True)
                                await asyncio.sleep(1.0 / (FPS * 2)); continue
                            if _aus:
                                if not h264_cfg_sent:
                                    await ws.send(json.dumps({"type": "h264_config",
                                                              "width": h264_enc.width, "height": h264_enc.height,
                                                              "codec": h264_enc.codec_string}))
                                    h264_cfg_sent = True
                                for _data, _is_key in _aus:
                                    await ws.send(bytes([1 if _is_key else 0]) + _data)
                                last_send = now
                            h264_last_rgb = _raw_ts
                elif mode["v"] == "full":
                    # Cap the whole-screen JPEG MOTION rate (FULL_JPEG_PERIOD) so the heavy ~168KB frames don't
                    # overflow the tunnel on the control (JPEG-forced) path; the 3.5s keepalive still fires.
                    _full_motion = (latest["ts_full"] != last_ts) and (now - last_full_send >= FULL_JPEG_PERIOD)
                    if _full_motion or now - last_send > 3.5:
                        _rf = latest.get("rgb_full")
                        if _rf is not None and not latest["blank_full"]:
                            _jb = await asyncio.get_running_loop().run_in_executor(None, _encode_jpeg, _rf)
                            await ws.send(_jb); last_blank = False; last_send = now; last_full_send = now
                        elif _rf is not None:
                            await ws.send(json.dumps({"type": "blank"})); last_blank = True; last_send = now
                        last_ts = latest["ts_full"]
                elif latest["ts"] != last_ts or now - last_send > 3.5:
                    if latest["blank"]:
                        await ws.send(json.dumps({"type": latest.get("btype", "blank")})); last_blank = True; last_send = now
                    elif latest["jpeg"]:
                        await ws.send(latest["jpeg"]); last_blank = False; last_send = now
                    last_ts = latest["ts"]
                await asyncio.sleep(1.0 / (FPS * 2))   # poll at ~2x frame rate so send_time doesn't stack onto a fixed sleep and cap fps; producer ts-change + 3.5s keepalive gate actual sends (no dup/flood)
        async def drain():
            global WANT_FULL, WANT_H264
            # set_mode (view OR control scope) switches this connection clubgg<->full (full ignored unless
            # LV_ALLOW_FULL). Otherwise only the control holder's input is injected (chrome actions never synthesized).
            async for msg in ws:
                if not isinstance(msg, str):
                    continue
                try: ev = json.loads(msg)
                except Exception: continue
                if ev.get("t") == "set_mode":
                    newmode = "full" if (ev.get("mode") == "full" and ALLOW_FULL) else "clubgg"
                    if newmode != mode["v"]:
                        if newmode == "full": WANT_FULL += 1
                        elif mode["v"] == "full": WANT_FULL -= 1
                        mode["v"] = newmode
                    continue
                if ev.get("t") == "set_codec":
                    # H.264 opt-in. Control connections are JPEG-forced UNLESS LV_CONTROL_H264=1 (then control may
                    # use H.264 too — for 30fps whole-screen control; dashboard must decode it via WebCodecs).
                    _codec_allowed = (not is_ctrl) or CONTROL_H264
                    want = "h264" if (ev.get("codec") == "h264" and _h264_ok() and _codec_allowed) else "jpeg"
                    if want != codec["v"]:
                        if want == "h264": WANT_H264 += 1
                        elif codec["v"] == "h264": WANT_H264 -= 1
                        codec["v"] = want
                    continue
                if ev.get("t") == "viewer":   # dashboard telemetry: log each viewer's bundle/watchdog + reconnect-loop diag
                    print(f"[{time.strftime('%H:%M:%S')}] [viewer] sub={claims.get('sub')} build={ev.get('build')} watchdog_ms={ev.get('watchdog_ms')} "
                          f"last_close={ev.get('last_close')} no_frame_runs={ev.get('no_frame_runs')} mount={ev.get('mount')}", flush=True)
                    continue
                if ev.get("t") == "auto":   # Stop/Resume Auto -> operator-triggered bot pause (control holder only)
                    if holds_control:
                        _set_auto_paused(ev.get("mode") == "stop", sub=claims.get("sub"))
                    continue
                if holds_control:
                    try: inject(ev)
                    except Exception: pass
        await asyncio.gather(pump(), drain())
    except Exception as _he:
        # DIAGNOSTIC (reconnect-loop hunt): a normal client disconnect raises ConnectionClosed* here and is
        # expected; ANYTHING ELSE is a pump/drain crash that silently closes the socket 1000 and reconnects.
        _hn = type(_he).__name__
        if "ConnectionClosed" not in _hn:
            import traceback as _tb
            print(f"[handler] UNEXPECTED pump/drain crash: {_hn}: {_he}\n{_tb.format_exc()}", flush=True)
        else:
            print(f"[handler] conn closed ({_hn})", flush=True)
    finally:
        if CONTROL_HOLDER is ws:
            CONTROL_HOLDER = None; CONTROL_HOLDER_SUB = None; _clear_control_lock()
            print("[control] released (holder disconnected)", flush=True)
        if mode["v"] == "full":
            WANT_FULL -= 1
        if codec["v"] == "h264":
            WANT_H264 -= 1
        # Shut the encoder down WITHOUT racing a possibly-still-running encode. If pump() was cancelled
        # mid run_in_executor, that encode is still on the single worker thread; queue close() behind it and
        # let shutdown(wait=True) block until BOTH finish, so close never overlaps encode on the x264 context.
        if h264_exec is not None:
            if h264_enc is not None:
                try: h264_exec.submit(h264_enc.close)
                except Exception: pass
            # Wait for the queued encode+close to drain on a helper thread, NOT on the loop thread —
            # a bare shutdown(wait=True) here would block the whole event loop (and every other viewer)
            # for the duration of the in-flight encode + flush.
            try: await asyncio.get_running_loop().run_in_executor(None, lambda: h264_exec.shutdown(wait=True))
            except Exception: pass
        elif h264_enc is not None:
            try: h264_enc.close()
            except Exception: pass
        CLIENTS -= 1
        print(f"[{time.strftime('%H:%M:%S')}] [client-] n={CLIENTS}", flush=True)

# --- control input injection (ACTIVE only when LV_ENABLE_CONTROL=1 AND a control-scoped token) ------
# Coordinates arrive NORMALIZED [0,1] relative to the ClubGG frame and are mapped 1:1 onto the LIVE
# ClubGG window rect (read fresh per event via find_clubgg), so browser display scaling never shifts a
# click. Input is OS-level (SendInput) so CEF/WebView2 receives it, exactly like the bot's own clicks;
# it requires ClubGG unobstructed + foreground, which a control session guarantees (bot paused, re-pin
# guard, cropped view). No window-chrome actions (resize/move/min/max/close) are EVER synthesized.
# Message schema (viewer -> server, JSON text frames):
#   {"t":"move","x":0.50,"y":0.30}
#   {"t":"click"|"down"|"up","x":..,"y":..,"button":"left"|"right"}
#   {"t":"scroll","x":..,"y":..,"dy":-3}        # dy in wheel notches (+ up / - down)
#   {"t":"text","text":"abc"}                   # unicode characters
#   {"t":"key","key":"enter"|"backspace"|"tab"|"escape"|"delete"|"left"|"up"|"right"|"down"|"home"|"end"|"space"}
_PUL = ctypes.POINTER(ctypes.c_ulong)
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", _PUL)]
class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", _PUL)]
class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]
class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]
_INPUT_MOUSE, _INPUT_KBD = 0, 1
_ME_LDOWN, _ME_LUP = 0x0002, 0x0004
_ME_RDOWN, _ME_RUP = 0x0008, 0x0010
_ME_WHEEL = 0x0800
_KE_KEYUP, _KE_UNICODE = 0x0002, 0x0004
_KE_SCANCODE, _KE_EXTENDED = 0x0008, 0x0001
_VK = {"enter": 0x0D, "return": 0x0D, "backspace": 0x08, "tab": 0x09, "escape": 0x1B, "esc": 0x1B,
       "delete": 0x2E, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "home": 0x24, "end": 0x23,
       "space": 0x20}
# #5 fix (2026-12-13): ClubGG's Unity-native fields (e.g. Search Club -> Club ID / Referrer ID numeric
# keypad) IGNORE synthetic virtual-key / KEYEVENTF_UNICODE events; they only accept HARDWARE SCANCODES via
# SendInput (a REAL keyboard works for the same reason). Proven in clubgg_bot.py:type_clubgg_digits_scancode
# ("Unity ignores pyautogui's synthetic virtual-key events, so digits must be sent as hardware SCANCODES").
# So the control keyboard sends scancodes (char -> VK via VkKeyScanW, VK -> scancode via MapVirtualKeyW),
# which lands on BOTH Unity fields AND CEF/web fields. Set LV_KBD_SCANCODE=0 to revert to the old unicode path.
KBD_SCANCODE = os.getenv("LV_KBD_SCANCODE", "1") == "1"
_MapVirtualKeyW = _user32.MapVirtualKeyW; _MapVirtualKeyW.restype = ctypes.c_uint
_VkKeyScanW = _user32.VkKeyScanW; _VkKeyScanW.restype = ctypes.c_short
_SHIFT_SCAN, _CTRL_SCAN, _ALT_SCAN = 0x2A, 0x1D, 0x38
# special key -> (Set-1 make scancode, is_extended)
_KEY_SCAN = {"enter": (0x1C, False), "return": (0x1C, False), "backspace": (0x0E, False),
             "tab": (0x0F, False), "escape": (0x01, False), "esc": (0x01, False), "space": (0x39, False),
             "delete": (0x53, True), "left": (0x4B, True), "up": (0x48, True), "right": (0x4D, True),
             "down": (0x50, True), "home": (0x47, True), "end": (0x4F, True)}

def _send_input(*items):
    n = len(items)
    arr = (_INPUT * n)(*items)
    _user32.SendInput(n, arr, ctypes.sizeof(_INPUT))

def _mouse(flags, data=0):
    return _INPUT(type=_INPUT_MOUSE, u=_INPUTUNION(mi=_MOUSEINPUT(0, 0, data, flags, 0, None)))

def _key_unicode(ch, up=False):
    return _INPUT(type=_INPUT_KBD,
                  u=_INPUTUNION(ki=_KEYBDINPUT(0, ord(ch), _KE_UNICODE | (_KE_KEYUP if up else 0), 0, None)))

def _key_vk(vk, up=False):
    return _INPUT(type=_INPUT_KBD, u=_INPUTUNION(ki=_KEYBDINPUT(vk, 0, (_KE_KEYUP if up else 0), 0, None)))

def _key_scan(scan, up=False, extended=False):
    flags = _KE_SCANCODE | (_KE_KEYUP if up else 0) | (_KE_EXTENDED if extended else 0)
    return _INPUT(type=_INPUT_KBD, u=_INPUTUNION(ki=_KEYBDINPUT(0, scan & 0xFF, flags, 0, None)))

def _type_char_scancode(ch):
    # Char -> VK + shift-state (current layout) -> hardware scancode, sent as a real keypress so Unity
    # fields accept it. Falls back to KEYEVENTF_UNICODE for chars the layout can't map (still fine on web fields).
    try:
        res = int(_VkKeyScanW(ord(ch)))
    except Exception:
        res = -1
    if res == -1:
        _send_input(_key_unicode(ch)); _send_input(_key_unicode(ch, up=True)); return
    vk = res & 0xFF
    shift = (res >> 8) & 0xFF
    scan = int(_MapVirtualKeyW(vk, 0)) & 0xFF   # MAPVK_VK_TO_VSC
    if scan == 0:
        _send_input(_key_unicode(ch)); _send_input(_key_unicode(ch, up=True)); return
    mods = []
    if shift & 2: mods.append(_CTRL_SCAN)
    if shift & 4: mods.append(_ALT_SCAN)
    if shift & 1: mods.append(_SHIFT_SCAN)
    for m in mods: _send_input(_key_scan(m))
    _send_input(_key_scan(scan)); _send_input(_key_scan(scan, up=True))
    for m in reversed(mods): _send_input(_key_scan(m, up=True))

def inject(ev):
    if not ENABLE_CONTROL:
        return
    _stamp_manual_input()   # operator activity -> the bot yields ~1.5s (manual-priority, client-agreed)
    try:
        t_ = ev.get("t")
        if t_ in ("move", "click", "down", "up", "scroll"):
            nx = max(0.0, min(1.0, float(ev.get("x", 0)))); ny = max(0.0, min(1.0, float(ev.get("y", 0))))
            # Coordinate space (Step-2 full-desktop control). "clubgg" (default / back-compat): normalized to the
            # live ClubGG window rect. "desktop": normalized to the captured PRIMARY display (origin from
            # _frame_origin, size = SM_CXSCREEN/CYSCREEN) -> lets the operator reach folders / wallpaper / other
            # apps. The re-pin guard keeps ClubGG itself fixed even while desktop control is active.
            if ev.get("space") == "desktop":
                ox, oy = _frame_origin()
                sw = _user32.GetSystemMetrics(0) or 1920; sh = _user32.GetSystemMetrics(1) or 1080  # SM_CXSCREEN/CYSCREEN (primary)
                sx, sy = int(ox + nx * sw), int(oy + ny * sh)
            else:
                info = find_clubgg()
                if not info:
                    return
                l, t, w, h = info["rect"]
                sx, sy = int(l + nx * w), int(t + ny * h)  # 1:1 map into the live ClubGG rect
            _user32.SetCursorPos(sx, sy)  # move pointer to the mapped screen position
            right = ev.get("button") == "right"
            if t_ == "click":
                _send_input(_mouse(_ME_RDOWN if right else _ME_LDOWN))
                _send_input(_mouse(_ME_RUP if right else _ME_LUP))
            elif t_ == "down":
                _send_input(_mouse(_ME_RDOWN if right else _ME_LDOWN))
            elif t_ == "up":
                _send_input(_mouse(_ME_RUP if right else _ME_LUP))
            elif t_ == "scroll":
                _send_input(_mouse(_ME_WHEEL, data=int(ev.get("dy", 0)) * 120))
        elif t_ == "text":
            for ch in str(ev.get("text", "")):
                # Scancode ONLY digits (Unity numeric fields need them; verified live on login). Letters/
                # symbols stay unicode: CEF/web fields (email/password/nickname) already accept unicode, and
                # letter-scancode is unverified + risks a web-field regression on the registration box.
                if KBD_SCANCODE and ch in "0123456789":
                    _type_char_scancode(ch)
                else:
                    _send_input(_key_unicode(ch)); _send_input(_key_unicode(ch, up=True))
        elif t_ == "key":
            k = str(ev.get("key", "")).lower()
            sc = _KEY_SCAN.get(k) if KBD_SCANCODE else None
            if sc:
                _send_input(_key_scan(sc[0], extended=sc[1])); _send_input(_key_scan(sc[0], up=True, extended=sc[1]))
            else:
                vk = _VK.get(k)
                if vk:
                    _send_input(_key_vk(vk)); _send_input(_key_vk(vk, up=True))
    except Exception as e:
        print("[control] inject err:", e, flush=True)

async def _auto_watchdog():
    """Every 5s: adopt any box-side edit of auto_control.json, then run the 15-min pause safety."""
    while True:
        await asyncio.sleep(5)
        try: _auto_external_reload()
        except Exception: pass
        try: _auto_clear_check()
        except Exception: pass

async def main():
    # Windows defaults the system timer to ~15.6ms, which rounds up every asyncio.sleep and caps any
    # sleep-paced loop (producer + pump) to ~20fps regardless of FPS. Request 1ms resolution so the
    # frame pacing is accurate and high FPS is actually reachable.
    try: ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception as e: print("[timer] timeBeginPeriod failed:", e, flush=True)
    if not SECRET:
        print("[FATAL] LIVEVIEW_JWT_SECRET not set — refusing to start.", flush=True); return
    _load_auto_control()   # sticky Stop across live-view restarts + apply the 15-min safety on load
    asyncio.create_task(producer())
    asyncio.create_task(_auto_watchdog())
    async with serve(handler, HOST, PORT, subprotocols=["hl-live.v1"], max_size=2**24, ping_interval=20):
        print(f"[liveview] ws://{HOST}:{PORT} box={BOX} backend={BACKEND} control={'ON' if ENABLE_CONTROL else 'off'} "
              f"secret={'set' if SECRET else 'MISSING'}", flush=True)
        await asyncio.Future()

if __name__ == "__main__":
    asyncio.run(main())
