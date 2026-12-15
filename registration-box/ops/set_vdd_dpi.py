"""Set the VDD (primary) display's per-monitor DPI scaling to ~125% WITHOUT a logoff,
via the undocumented DisplayConfigSetDeviceInfo DPI-scale API. Returns 0 on success."""
import ctypes
from ctypes import wintypes

u = ctypes.windll.user32

# QueryDisplayConfig to get the primary target's adapterId+id
QDC_ONLY_ACTIVE_PATHS = 0x2

class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

class DISPLAYCONFIG_PATH_SOURCE_INFO(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", wintypes.DWORD), ("modeInfoIdx", wintypes.DWORD),
                ("statusFlags", wintypes.DWORD)]

class DISPLAYCONFIG_PATH_TARGET_INFO(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", wintypes.DWORD), ("modeInfoIdx", wintypes.DWORD),
                ("outputTechnology", wintypes.DWORD), ("rotation", wintypes.DWORD),
                ("scaling", wintypes.DWORD), ("refreshRate_num", wintypes.DWORD),
                ("refreshRate_den", wintypes.DWORD), ("scanLineOrdering", wintypes.DWORD),
                ("targetAvailable", wintypes.BOOL), ("statusFlags", wintypes.DWORD)]

class DISPLAYCONFIG_PATH_INFO(ctypes.Structure):
    _fields_ = [("sourceInfo", DISPLAYCONFIG_PATH_SOURCE_INFO),
                ("targetInfo", DISPLAYCONFIG_PATH_TARGET_INFO), ("flags", wintypes.DWORD)]

class DISPLAYCONFIG_MODE_INFO(ctypes.Structure):
    _fields_ = [("infoType", wintypes.DWORD), ("id", wintypes.DWORD),
                ("adapterId", LUID), ("data", ctypes.c_byte * 64)]

GetDisplayConfigBufferSizes = u.GetDisplayConfigBufferSizes
QueryDisplayConfig = u.QueryDisplayConfig
DisplayConfigGetDeviceInfo = u.DisplayConfigGetDeviceInfo
DisplayConfigSetDeviceInfo = u.DisplayConfigSetDeviceInfo

DISPLAYCONFIG_DEVICE_INFO_GET_DPI = -3  # (0xFFFFFFFD) undocumented
DISPLAYCONFIG_DEVICE_INFO_SET_DPI = -4  # (0xFFFFFFFC) undocumented

class DISPLAYCONFIG_DEVICE_INFO_HEADER(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("size", wintypes.DWORD),
                ("adapterId", LUID), ("id", wintypes.DWORD)]

class DISPLAYCONFIG_SOURCE_DPI_SCALE_GET(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
                ("minScaleRel", ctypes.c_int), ("curScaleRel", ctypes.c_int),
                ("maxScaleRel", ctypes.c_int)]

class DISPLAYCONFIG_SOURCE_DPI_SCALE_SET(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER), ("scaleRel", ctypes.c_int)]

# DPI percentages Windows steps through
DPI_VALS = [100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500]

num_paths = wintypes.UINT(); num_modes = wintypes.UINT()
GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(num_paths), ctypes.byref(num_modes))
paths = (DISPLAYCONFIG_PATH_INFO * num_paths.value)()
modes = (DISPLAYCONFIG_MODE_INFO * num_modes.value)()
QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(num_paths), paths,
                   ctypes.byref(num_modes), modes, None)

# primary = the source at position (0,0). We set DPI on each active source; the VDD is primary.
for p in paths[:num_paths.value]:
    src_adapter = p.sourceInfo.adapterId
    src_id = p.sourceInfo.id
    get = DISPLAYCONFIG_SOURCE_DPI_SCALE_GET()
    get.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_DPI
    get.header.size = ctypes.sizeof(get)
    get.header.adapterId = src_adapter
    get.header.id = src_id
    if DisplayConfigGetDeviceInfo(ctypes.byref(get)) != 0:
        continue
    # current percent index = 100%-relative; curScaleRel is offset from 100% (recommended may differ)
    cur_idx = -get.minScaleRel  # index of current 100%? Actually curScaleRel is offset of CURRENT from recommended
    # We want 125%. Target relative = (index of 125% in the allowed range).
    # minScaleRel..maxScaleRel are offsets from the CURRENT scale. recommended(100%) is at curScaleRel below current.
    # Simpler: want to move to 125%. steps from current = (125 index - current index).
    # current absolute percent:
    cur_abs_idx = -get.minScaleRel  # min corresponds to 100% (index 0) -> current index = -minScaleRel
    try:
        cur_pct = DPI_VALS[cur_abs_idx]
    except Exception:
        cur_pct = 100
    target_idx = DPI_VALS.index(125)
    rel = target_idx - cur_abs_idx
    print(f"source id={src_id} cur={cur_pct}% (min={get.minScaleRel} cur={get.curScaleRel} max={get.maxScaleRel}) -> set rel={rel} (125%)")
    st = DISPLAYCONFIG_SOURCE_DPI_SCALE_SET()
    st.header.type = DISPLAYCONFIG_DEVICE_INFO_SET_DPI
    st.header.size = ctypes.sizeof(st)
    st.header.adapterId = src_adapter
    st.header.id = src_id
    st.scaleRel = rel
    r = DisplayConfigSetDeviceInfo(ctypes.byref(st))
    print(f"  SetDPI -> {r} (0=success)")
