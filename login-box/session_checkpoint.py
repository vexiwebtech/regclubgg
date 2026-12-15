"""Non-secret ownership checkpoint for the exact authenticated Windows process."""
import ctypes
from ctypes import wintypes
import json
import os
import tempfile


def process_birth(pid):
    if not pid or os.name != 'nt':
        return None
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


def save(path, data):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump(data, output)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_matching(path, animator_id, proxy_key, pid):
    try:
        with open(path, encoding='utf-8') as source:
            data = json.load(source)
        birth = process_birth(pid)
        if (not birth or data.get('process_birth') != birth or data.get('pid') != pid
                or data.get('animator_id') != animator_id or data.get('proxy_key') != proxy_key
                or not data.get('session_id') or not isinstance(data.get('started_at'), (int, float))):
            return None
        return data
    except (OSError, ValueError, TypeError, AttributeError):
        return None
