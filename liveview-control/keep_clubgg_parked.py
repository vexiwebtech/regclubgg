"""Live-Control re-pin guard (Phase 2.6 Step 2, constraint #2).
Keeps the ClubGG window parked at the pinned rect (0,0,418x780), restored (not minimized),
and in the foreground so its CEF surface keeps painting during a control session — standing in
for what the bot normally does while a registration runs. INPUT-ONLY safe: it never moves the
cursor, clicks, or resizes ClubGG (move-to-(0,0) only, no SWP size change); it only acts when
ClubGG has drifted (minimized / off (0,0) / lost foreground), so a stable session is a no-op.
Run hidden alongside the liveview server. Does NOT touch any other window.
"""
import ctypes, time, os, json
from ctypes import wintypes

u = ctypes.windll.user32
k = ctypes.windll.kernel32
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try: u.SetProcessDPIAware()
    except Exception: pass

TOL = 3
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SW_RESTORE = 9

# While a human operator holds control, DON'T force ClubGG foreground or un-minimize it — otherwise the
# guard fights the operator when they navigate the desktop (open File Manager etc.) in whole-screen control.
# The liveview server writes control_active.json while a controller holds (10s TTL, refreshed every 2s).
CONTROL_LOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "control_active.json")
def control_held():
    try:
        with open(CONTROL_LOCK) as f:
            d = json.load(f)
        return bool(d.get("active")) and time.time() < float(d.get("expires", 0))
    except Exception:
        return False

def find_clubgg():
    found = []
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        h = int(h)
        cbuf = ctypes.create_unicode_buffer(300); u.GetClassNameW(h, cbuf, 300)
        tbuf = ctypes.create_unicode_buffer(400); u.GetWindowTextW(h, tbuf, 400)
        if cbuf.value == "UnityWndClass" and tbuf.value.strip().lower() == "clubgg":
            found.append(h)
        return True
    u.EnumWindows(cb, 0)
    return found[0] if found else None

def foreground(hwnd):
    fg = int(u.GetForegroundWindow() or 0)
    cur = k.GetCurrentThreadId()
    fg_tid = u.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt = u.GetWindowThreadProcessId(hwnd, None)
    af = at = False
    try:
        if fg_tid and fg_tid != cur: af = bool(u.AttachThreadInput(cur, fg_tid, True))
        if tgt and tgt != cur: at = bool(u.AttachThreadInput(cur, tgt, True))
        u.BringWindowToTop(hwnd); u.SetForegroundWindow(hwnd); u.SetActiveWindow(hwnd)
    finally:
        if af: u.AttachThreadInput(cur, fg_tid, False)
        if at: u.AttachThreadInput(cur, tgt, False)

print("[keep_clubgg_parked] started", flush=True)
while True:
    try:
        h = find_clubgg()
        if h:
            held = control_held()   # an operator is actively driving -> don't fight them for the foreground
            if u.IsIconic(h) and not held:
                u.ShowWindow(h, SW_RESTORE); time.sleep(0.3)
            r = wintypes.RECT(); u.GetWindowRect(h, ctypes.byref(r))
            if abs(r.left) > TOL or abs(r.top) > TOL:
                # geometry pin only (move to 0,0), NO resize, NO activate -> safe even during control
                u.SetWindowPos(h, 0, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
            if not held and int(u.GetForegroundWindow() or 0) != h:
                foreground(h)   # only force ClubGG foreground when NO operator is controlling
    except Exception:
        pass
    time.sleep(2.0)
