"""Make the Virtual Display Driver (VDD) monitor the PRIMARY display at 1920x1080 on
the console, parking the Basic adapter to the right. Run at logon so ClubGG renders on
the capturable GPU-backed VDD when unattended. ctypes only (no deps)."""
import ctypes
from ctypes import wintypes

user32 = ctypes.windll.user32


class DISPLAY_DEVICE(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32),
                ("DeviceString", wintypes.WCHAR * 128), ("StateFlags", wintypes.DWORD),
                ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]


class DEVMODE(ctypes.Structure):
    _fields_ = [("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD),
                ("dmDriverVersion", wintypes.WORD), ("dmSize", wintypes.WORD),
                ("dmDriverExtra", wintypes.WORD), ("dmFields", wintypes.DWORD),
                ("dmPositionX", ctypes.c_long), ("dmPositionY", ctypes.c_long),
                ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
                ("dmColor", wintypes.SHORT), ("dmDuplex", wintypes.SHORT),
                ("dmYResolution", wintypes.SHORT), ("dmTTOption", wintypes.SHORT),
                ("dmCollate", wintypes.SHORT), ("dmFormName", wintypes.WCHAR * 32),
                ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
                ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD),
                ("dmDisplayFlags", wintypes.DWORD), ("dmDisplayFrequency", wintypes.DWORD),
                ("dmICMMethod", wintypes.DWORD), ("dmICMIntent", wintypes.DWORD),
                ("dmMediaType", wintypes.DWORD), ("dmDitherType", wintypes.DWORD),
                ("dmReserved1", wintypes.DWORD), ("dmReserved2", wintypes.DWORD),
                ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD)]


ENUM_CURRENT_SETTINGS = -1
DM_POSITION, DM_PELSWIDTH, DM_PELSHEIGHT = 0x20, 0x80000, 0x100000
CDS_SET_PRIMARY, CDS_UPDATEREGISTRY, CDS_NORESET = 0x10, 0x1, 0x10000000


def main():
    devs = []
    i = 0
    while True:
        dd = DISPLAY_DEVICE(); dd.cb = ctypes.sizeof(DISPLAY_DEVICE)
        if not user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
            break
        if dd.StateFlags & 0x1:  # attached to desktop
            devs.append((dd.DeviceName, dd.DeviceString))
        i += 1
    print("attached:", devs)
    vdd = next((d for d in devs if "virtual" in d[1].lower()), None)
    other = next((d for d in devs if d is not vdd), None)
    if not vdd:
        print("NO VDD attached (console only? reconnect-free run needed); nothing to do")
        return 2

    def set_mode(name, w, h, x, y, primary, change_res=True):
        # change_res=False: only reposition, keep the adapter's current mode. The
        # Basic/secondary adapter on some VMs rejects a forced resolution (e.g.
        # 1280x1024 -> DISP_CHANGE_BADMODE), which aborts the whole transaction and
        # the VDD never becomes primary. Repositioning without a mode change is safe
        # on every VM.
        dm = DEVMODE(); dm.dmSize = ctypes.sizeof(DEVMODE)
        user32.EnumDisplaySettingsW(name, ENUM_CURRENT_SETTINGS, ctypes.byref(dm))
        dm.dmPositionX, dm.dmPositionY = x, y
        dm.dmFields = DM_POSITION
        if change_res:
            dm.dmPelsWidth, dm.dmPelsHeight = w, h
            dm.dmFields |= DM_PELSWIDTH | DM_PELSHEIGHT
        flags = CDS_UPDATEREGISTRY | CDS_NORESET | (CDS_SET_PRIMARY if primary else 0)
        r = user32.ChangeDisplaySettingsExW(name, ctypes.byref(dm), None, flags, None)
        res = f"{w}x{h}" if change_res else "keep-res"
        print(f"  set {name} {res} @({x},{y}) primary={primary} -> {r}")

    set_mode(vdd[0], 1920, 1080, 0, 0, True)
    if other:
        set_mode(other[0], 0, 0, 1920, 0, False, change_res=False)
    r = user32.ChangeDisplaySettingsExW(None, None, None, 0, None)
    print("apply ->", r, "(0=success)")
    print("primary now:", user32.GetSystemMetrics(0), "x", user32.GetSystemMetrics(1))
    return 0 if r == 0 else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
