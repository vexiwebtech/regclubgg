"""Console hider (durable clean taskbar). Keeps the registration worker's console window hidden so it
never shows a taskbar button in the whole-screen view. The worker's mitmdump/powershell subprocesses SHARE
that one console, so hiding it covers them too. INPUT-ONLY safe: only ShowWindow(SW_HIDE) on console windows
owned by python/mitmdump, on the PRIMARY display (left < 1920) — never touches DISPLAY1 or a manual cmd/pwsh.
Hiding a console does NOT stop its process. Runs alongside the live-view server (started by start_liveview.ps1).
"""
import ctypes, os, time
from ctypes import wintypes
u = ctypes.windll.user32; k = ctypes.windll.kernel32
try: ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception: pass
SW_HIDE = 0
TARGET = {"python.exe", "py.exe", "pythonw.exe", "mitmdump.exe"}

def pname(h):
    try:
        pid = wintypes.DWORD(); u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        ph = k.OpenProcess(0x1000, False, pid.value)
        if not ph: return ""
        buf = ctypes.create_unicode_buffer(1024); sz = wintypes.DWORD(1024); nm = ""
        if k.QueryFullProcessImageNameW(ph, 0, buf, ctypes.byref(sz)): nm = os.path.basename(buf.value).lower()
        k.CloseHandle(ph); return nm
    except Exception:
        return ""

@ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
def _cb(h, l):
    try:
        if not u.IsWindowVisible(h): return True
        cls = ctypes.create_unicode_buffer(64); u.GetClassNameW(h, cls, 64)
        if cls.value != "ConsoleWindowClass": return True
        if pname(h) not in TARGET: return True
        r = wintypes.RECT(); u.GetWindowRect(h, ctypes.byref(r))
        if r.left < 1920:            # primary display (minimized windows sit at -32000, also < 1920)
            u.ShowWindow(h, SW_HIDE)
    except Exception:
        pass
    return True

print("[hide_worker_console] started", flush=True)
while True:
    try: u.EnumWindows(_cb, 0)
    except Exception: pass
    time.sleep(3.0)
