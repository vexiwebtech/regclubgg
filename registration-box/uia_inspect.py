r"""
UI Automation inspector for ClubGG.

Launches ClubGG (or attaches to a running instance with --attach), then walks the
Windows UI Automation tree and reports every control -- especially actionable
ones (Edit, Button, ComboBox, CheckBox, Hyperlink) and any control exposing an
Invoke/Value/Toggle/ExpandCollapse/SelectionItem pattern.

Purpose: determine whether ClubGG's CEF/Vuplex UI exposes real accessible
controls we can drive directly, or whether the web content is only rendered
pixels (Vuplex 3D WebView texture) with no accessible tree.

Run from an ELEVATED terminal (same elevation as ClubGG), e.g.:
    .\.venv\Scripts\python.exe .\uia_inspect.py            # launch + inspect
    .\.venv\Scripts\python.exe .\uia_inspect.py --attach   # inspect running ClubGG
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import clubgg_bot as bot  # noqa: E402
import uiautomation as auto  # noqa: E402

ACTIONABLE_TYPES = {
    "EditControl", "ButtonControl", "ComboBoxControl", "CheckBoxControl",
    "ListItemControl", "HyperlinkControl", "MenuItemControl", "RadioButtonControl",
}


def clubgg_pids():
    pids = set()
    try:
        for p in bot.relevant_clubgg_processes():
            name = str(p.get("Name") or "").lower()
            pid = p.get("ProcessId")
            if pid and name in ("clubgg.exe", "launcher.exe"):
                pids.add(int(pid))
    except Exception:
        pass
    return pids


def find_clubgg_window(timeout=45):
    start = time.time()
    while time.time() - start < timeout:
        pids = clubgg_pids()
        root = auto.GetRootControl()
        for w in root.GetChildren():
            try:
                name = (w.Name or "")
                cls = (w.ClassName or "")
                if "visual studio code" in name.lower() or "powershell" in name.lower():
                    continue
                if w.ProcessId in pids or cls.lower().startswith("unitywndclass") or name.strip().lower() == "clubgg":
                    return w
            except Exception:
                continue
        time.sleep(1)
    return None


def pattern_list(ctrl):
    pats = []
    for label, getter in (
        ("Invoke", "GetInvokePattern"),
        ("Value", "GetValuePattern"),
        ("Toggle", "GetTogglePattern"),
        ("ExpandCollapse", "GetExpandCollapsePattern"),
        ("SelectionItem", "GetSelectionItemPattern"),
        ("Text", "GetTextPattern"),
    ):
        try:
            if getattr(ctrl, getter)():
                pats.append(label)
        except Exception:
            pass
    return pats


def value_of(ctrl):
    try:
        vp = ctrl.GetValuePattern()
        if vp:
            return (vp.Value or "")[:60]
    except Exception:
        pass
    return ""


def walk(ctrl, depth, counts, actionable, max_depth):
    if depth > max_depth:
        return
    try:
        ctype = ctrl.ControlTypeName
    except Exception:
        return
    counts[ctype] = counts.get(ctype, 0) + 1
    name = (ctrl.Name or "").strip().replace("\n", " ")[:60]
    pats = pattern_list(ctrl)
    val = value_of(ctrl)
    line = "  " * depth + f"{ctype} name={name!r}"
    if val:
        line += f" value={val!r}"
    if pats:
        line += f" [{','.join(pats)}]"
    print(line)
    if ctype in ACTIONABLE_TYPES or {"Invoke", "Value", "Toggle", "ExpandCollapse", "SelectionItem"} & set(pats):
        actionable.append((ctype, name, val, pats))
    try:
        children = ctrl.GetChildren()
    except Exception:
        children = []
    for child in children:
        walk(child, depth + 1, counts, actionable, max_depth)


def main():
    bot.enable_windows_dpi_awareness()
    if "--attach" not in sys.argv:
        print("[UIA] launching ClubGG (no proxy)...")
        bot.kill_clubgg()
        bot.launch_clubgg_with_cdp(None)
        print("[UIA] waiting 28s for ClubGG to reach a screen...")
        time.sleep(28)

    win = find_clubgg_window()
    if not win:
        print("[UIA] ClubGG window NOT found via UI Automation.")
        return
    print(f"[UIA] window found: Name={win.Name!r} Class={win.ClassName!r} "
          f"Rect={win.BoundingRectangle}")
    print("[UIA] ---- control tree ----")
    counts, actionable = {}, []
    walk(win, 0, counts, actionable, max_depth=40)
    print("\n[UIA] ---- control type counts ----")
    for ctype, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"   {ctype}: {n}")
    print(f"\n[UIA] ---- actionable controls ({len(actionable)}) ----")
    for ctype, name, val, pats in actionable:
        print(f"   {ctype} name={name!r} value={val!r} [{','.join(pats)}]")
    print("\n[UIA] VERDICT:",
          "CEF exposes accessible controls -> UIA is viable"
          if any(c[0] in ("EditControl", "ButtonControl", "ComboBoxControl") for c in actionable)
          else "no web controls exposed -> Vuplex renders CEF as pixels; UIA not viable for the web UI")


if __name__ == "__main__":
    main()
