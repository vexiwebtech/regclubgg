"""Temporarily route WinINet clients through the local MITM listener."""
import ctypes
import re
import socket
import winreg

KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
_snapshot = None
_owned = None


def _notify():
    library = ctypes.windll.Wininet
    library.InternetSetOptionW(None, 39, None, 0)
    library.InternetSetOptionW(None, 37, None, 0)


def enable(host, port):
    global _snapshot, _owned
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("System MITM proxy must listen on loopback")
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        if _snapshot is None:
            _snapshot = {}
            for name in ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL"):
                try:
                    _snapshot[name] = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    _snapshot[name] = None
        _owned = f"http={host}:{port};https={host}:{port}"
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, _owned)
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, "<local>")
        try:
            winreg.DeleteValue(key, "AutoConfigURL")
        except FileNotFoundError:
            pass
    _notify()


def recover_stale_proxy():
    """Disable only the bot's exact loopback setting when no listener exists."""
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        try:
            enabled = winreg.QueryValueEx(key, 'ProxyEnable')[0]
            server = winreg.QueryValueEx(key, 'ProxyServer')[0]
        except FileNotFoundError:
            return False
        match = re.fullmatch(r'http=(127\.0\.0\.1|localhost):(\d+);https=\1:\2', server)
        if not enabled or not match:
            return False
        try:
            with socket.create_connection((match[1], int(match[2])), timeout=1):
                return False
        except OSError:
            pass
        # Recheck ownership before changing a setting another app may update.
        if winreg.QueryValueEx(key, 'ProxyServer')[0] != server:
            return False
        winreg.SetValueEx(key, 'ProxyEnable', 0, winreg.REG_DWORD, 0)
    _notify()
    return True


def restore():
    global _snapshot, _owned
    if _snapshot is None:
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        try:
            still_owned = winreg.QueryValueEx(key, "ProxyServer")[0] == _owned
        except FileNotFoundError:
            still_owned = False
        if still_owned:
            for name, original in _snapshot.items():
                if original is None:
                    try:
                        winreg.DeleteValue(key, name)
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(key, name, 0, original[1], original[0])
    _snapshot = None
    _owned = None
    _notify()
