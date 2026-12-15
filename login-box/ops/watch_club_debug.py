"""Read the Windows debug-output channel without attaching to or modifying ClubGG."""
import argparse
import ctypes
from ctypes import wintypes
import json
import re
import time
from pathlib import Path


def extract(message):
    names = re.findall(r"\b(?:P_)?Club_(?:Join(?:_Approve)?_(?:REQ|RES|INFO)|Leave_Club_(?:REQ|RES))\b", message)
    if not names:
        return None
    fields = {}
    for key, value in re.findall(r"\b(err_cd|club_no|is_approve|is_auto_approve)\b[\s\"':=]+(-?\d+|true|false)\b", message, re.I):
        fields[key.lower()] = value.lower()
    return {"messages": sorted(set(names)), "fields": fields, "verified": False}


def watch(pid, seconds, directory):
    directory.mkdir(exist_ok=True)
    state = directory / "state.json"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.CreateFileMappingW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR]
    kernel.CreateFileMappingW.restype = wintypes.HANDLE
    kernel.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    kernel.MapViewOfFile.restype = ctypes.c_void_p
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    handles = []
    view = None
    total = 0
    protocol = 0
    try:
        events = []
        for name in ("DBWIN_BUFFER_READY", "DBWIN_DATA_READY"):
            ctypes.set_last_error(0)
            event = kernel.CreateEventW(None, False, False, name)
            if not event:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(event)
            if ctypes.get_last_error() == 183:
                raise RuntimeError("Another debug-output listener exists; leaving it alone")
            events.append(event)
        ctypes.set_last_error(0)
        mapping = kernel.CreateFileMappingW(wintypes.HANDLE(-1), None, 4, 0, 4096, "DBWIN_BUFFER")
        if not mapping:
            raise ctypes.WinError(ctypes.get_last_error())
        handles.append(mapping)
        if ctypes.get_last_error() == 183:
            raise RuntimeError("Debug-output buffer already owned by another listener")
        view = kernel.MapViewOfFile(mapping, 4, 0, 0, 4096)
        if not view:
            raise ctypes.WinError(ctypes.get_last_error())
        state.write_text(json.dumps({"status":"watching", "pid":pid, "seconds":seconds}))
        (directory / "STOP").unlink(missing_ok=True)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not (directory / "STOP").exists():
            kernel.SetEvent(events[0])
            result = kernel.WaitForSingleObject(events[1], 500)
            if result == 258:
                continue
            if result != 0:
                raise RuntimeError("Debug event wait failed")
            if ctypes.c_uint32.from_address(view).value != pid:
                continue
            total += 1
            message = ctypes.string_at(view+4, 4092).split(b"\0", 1)[0].decode("utf-8", errors="replace")
            record = extract(message)
            if record:
                record.update({"captured_at":time.time(), "pid":pid, "source":"debug_diagnostic", "decoded":False})
                protocol += 1
                with (directory / "messages.jsonl").open("a", encoding="utf-8") as output:
                    output.write(json.dumps(record) + "\n")
        state.write_text(json.dumps({"status":"stopped", "pid":pid, "debug_messages":total, "protocol_messages":protocol}))
    except Exception as exc:
        state.write_text(json.dumps({"status":"error", "error":str(exc)}))
    finally:
        if view:
            kernel.UnmapViewOfFile(view)
        for handle in reversed(handles):
            kernel.CloseHandle(handle)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()
    watch(args.pid, args.seconds, Path(__file__).resolve().parent / "live_debug")
