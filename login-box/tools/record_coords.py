"""
Guided coordinate recorder for ClubGG.

Walks through a flow step by step. Clicks inside ClubGG are NOT saved on their
own: the recorder only remembers your most recent click. When the click for
the current step is the right one, press F2 to save it. Extra clicks before
that (captcha, pressing Next twice, ...) are simply forgotten.

Each saved step stores screen, window-client and ratio coordinates plus a
screenshot with the click marked, so every coordinate can be checked later.

Usage (run as admin in the desktop session where ClubGG is visible):
    python tools\\record_coords.py          (menu: pick a flow, repeat)
    python tools\\record_coords.py login
    python tools\\record_coords.py register
    python tools\\record_coords.py club
    python tools\\record_coords.py keypad

Keys while recording:
    F2     save your last ClubGG click as the current step
    Enter  same as F2, but only while this recorder window is in front
    F8     skip the current step (screen didn't show it)
    F9     undo the last saved step
    F10    save your last ClubGG click as an extra, unplanned step
    F12    finish this flow and go back to the menu
           (or Esc / q typed in this recorder window)

Output: coord_capture/<flow>_<timestamp>/coords.json plus one PNG per step.
"""

import ctypes
import ctypes.wintypes as wt
import json
import msvcrt
import os
import sys
import time
from datetime import datetime

from PIL import ImageDraw, ImageGrab

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_ROOT = os.path.join(SCRIPT_DIR, "coord_capture")

FLOWS = {
    "register": [
        ("join_button", "'Join' / 'Sign Up' button on the start screen"),
        ("email_field", "Email input field"),
        ("email_next", "'Next' after entering the email"),
        ("code_first_box", "FIRST verification-code box"),
        ("verify_button", "'Verify' button (F8 if it auto-advanced)"),
        ("use_password_button", "'Use password' button"),
        ("password_field", "Password field"),
        ("confirm_password_field", "Confirm-password field"),
        ("password_next", "'Next' after the passwords"),
        ("nickname_field", "Nickname field"),
        ("nickname_next", "'Next' after the nickname"),
        ("survey_skip", "'Skip' on the survey"),
        ("terms_checkbox", "Terms checkbox"),
        ("final_confirm", "Final 'Confirm' button"),
        ("dont_show_again", "'Don't show this again' (F8 if absent)"),
        ("me_button", "'Me' tab (bottom bar)"),
        ("profile_header", "Profile avatar / header at the top"),
    ],
    "login": [
        ("signin_button", "'Sign In' button on the start screen"),
        ("login_email_field", "Login email field"),
        ("login_email_next", "'Next' after the email"),
        ("login_password_field", "Login password field"),
        ("login_password_next", "'Next' / 'Sign In' after the password"),
        ("dont_ask_again_checkbox", "'Don't ask again on this device' checkbox (F8 if no verification screen)"),
        ("login_code_first_box", "FIRST login verification-code box (F8 if none)"),
        ("login_verify_button", "'Verify' button on the login code screen (F8 if none)"),
    ],
    "club": [
        ("search_club_field", "'Search Club' field on the home screen"),
        ("club_id_field", "Club ID entry field"),
        ("club_id_confirm", "Confirm button after typing the Club ID"),
        ("ref_id_field", "Referrer ID field (F8 if absent)"),
        ("ref_id_confirm", "Confirm button after typing the Ref ID (F8 if absent)"),
        ("search_button", "'Search' button"),
        ("join_club_button", "'Join' button on the club result"),
        ("join_final_confirm", "Final 'Confirm' after Join"),
        ("enter_club_button", "'Enter' club button (F8 if not shown)"),
    ],
    "keypad": [(f"key_{d}", f"On-screen keypad digit {d}") for d in "1234567890"],
}

VK_LBUTTON, VK_RETURN = 0x01, 0x0D
VK_F2, VK_F8, VK_F9, VK_F10, VK_F12 = 0x71, 0x77, 0x78, 0x79, 0x7B

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    user32.SetProcessDPIAware()


def disable_console_quick_edit():
    # Clicking a console with QuickEdit on starts a text selection, which
    # freezes this script's output (and the whole loop) until Esc is pressed.
    ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
    handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
    mode = wt.DWORD()
    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        kernel32.SetConsoleMode(handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS)


def key_down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def wait_release(vk):
    while key_down(vk):
        time.sleep(0.01)


def find_clubgg_window():
    hwnd = user32.FindWindowW("UnityWndClass", "ClubGG") or user32.FindWindowW(None, "ClubGG")
    if hwnd:
        return hwnd
    found = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(h, _):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(h, buf, 256)
        if "ClubGG" in buf.value and "Recorder" not in buf.value and user32.IsWindowVisible(h):
            found.append(h)
            return False
        return True

    user32.EnumWindows(EnumProc(cb), 0)
    return found[0] if found else None


def client_rect(hwnd):
    rect = wt.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rect))
    origin = wt.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(origin))
    return origin.x, origin.y, rect.right - rect.left, rect.bottom - rect.top


def bring_to_front(hwnd):
    SW_RESTORE = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.3)
    return user32.GetForegroundWindow() == hwnd


def recorder_in_front():
    return user32.GetForegroundWindow() == kernel32.GetConsoleWindow()


def cursor_pos():
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def capture_marked(left, top, width, height, cx, cy):
    img = ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True)
    draw = ImageDraw.Draw(img)
    r = 14
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(255, 0, 0), width=3)
    draw.line((cx - r - 6, cy, cx + r + 6, cy), fill=(255, 0, 0), width=2)
    draw.line((cx, cy - r - 6, cx, cy + r + 6), fill=(255, 0, 0), width=2)
    return img


def choose_flow():
    # Drop Enter presses typed into this window while recording.
    while msvcrt.kbhit():
        msvcrt.getwch()
    names = list(FLOWS)
    print("\nWhich flow do you want to record?")
    for i, name in enumerate(names, 1):
        print(f"  {i}. {name} ({len(FLOWS[name])} steps)")
    print("  q. quit")
    while True:
        choice = input("> ").strip().lower()
        if choice in ("q", "quit", "exit"):
            return None
        if choice in names:
            return choice
        if choice.isdigit() and 1 <= int(choice) <= len(names):
            return names[int(choice) - 1]
        print("Type a number from the list, or q.")


def main():
    disable_console_quick_edit()
    if len(sys.argv) > 1:
        flow = sys.argv[1].lower()
        if flow not in FLOWS:
            print(f"Usage: python tools\\record_coords.py [{'|'.join(FLOWS)}]")
            sys.exit(1)
        record_flow(flow)
        return
    while True:
        flow = choose_flow()
        if not flow:
            break
        record_flow(flow)


def record_flow(flow):
    out_dir = os.path.join(OUTPUT_ROOT, f"{flow}_{datetime.now():%Y%m%d_%H%M%S}")
    os.makedirs(out_dir, exist_ok=True)
    out_json = os.path.join(out_dir, "coords.json")

    steps = list(FLOWS[flow])
    recorded = []
    index = 0
    extra_count = 0
    last_click = None  # most recent ClubGG click, waiting to be saved with F2

    def save_json():
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump({"flow": flow, "recorded_at": datetime.now().isoformat(), "steps": recorded}, f, indent=2)

    def prompt():
        if index < len(steps):
            print(f"\n>>> STEP {index + 1}/{len(steps)}: click {steps[index][1]}")
            print("    then press F2 to save it")
        else:
            print("\nAll planned steps done. F10 saves a click as an extra step, F12 finishes.")

    def save_click(name, label):
        png = f"{len(recorded) + 1:02d}_{name}.png"
        try:
            last_click["image"].save(os.path.join(out_dir, png))
        except Exception as e:
            png = None
            print(f"    (screenshot failed: {e})")
        c = last_click
        recorded.append({
            "step": name,
            "label": label,
            "screen_x": c["x"],
            "screen_y": c["y"],
            "client_x": c["cx"],
            "client_y": c["cy"],
            "x_ratio": round(c["cx"] / c["w"], 4),
            "y_ratio": round(c["cy"] / c["h"], 4),
            "client_width": c["w"],
            "client_height": c["h"],
            "screenshot": png,
            "time": c["time"],
        })
        save_json()
        print(f"    SAVED {name}: ({c['cx']}, {c['cy']}) in a {c['w']}x{c['h']} window")

    print(f"Recording flow '{flow}' -> {out_dir}")
    print("Click in ClubGG, then F2 to save | F8 skip | F9 undo | F10 save as extra")
    print("To finish this flow: F12, or Esc / q typed in this window")
    hwnd = find_clubgg_window()
    if not hwnd:
        print("WARNING: ClubGG window not found yet - open it before clicking.")
    else:
        bring_to_front(hwnd)
    wait_release(VK_RETURN)  # the Enter that picked the flow from the menu
    prompt()

    while True:
        if key_down(VK_F12):
            wait_release(VK_F12)
            break

        # Typing into this window while recording: Esc / q finishes the flow,
        # anything else gets a reminder instead of being silently ignored.
        if msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()  # second half of an F-key / arrow press; hotkeys are handled above
            elif ch in ("\x1b", "q", "Q"):
                break
            elif ch not in ("\r", "\n"):
                print(f"    (recording '{flow}' - press Esc or q here, or F12, to finish it and pick another flow)")

        confirm = key_down(VK_F2) or (key_down(VK_RETURN) and recorder_in_front())
        if confirm:
            wait_release(VK_F2)
            wait_release(VK_RETURN)
            if index >= len(steps):
                print("    all steps are done - use F10 to save an extra step, or F12 to finish")
            elif not last_click:
                print("    nothing to save yet - click the item in ClubGG first")
            else:
                save_click(*steps[index])
                index += 1
                last_click = None
                prompt()

        if key_down(VK_F10):
            wait_release(VK_F10)
            if not last_click:
                print("    nothing to save yet - click the item in ClubGG first")
            else:
                extra_count += 1
                save_click(f"extra_{extra_count}", "Extra step (describe the action)")
                last_click = None
                prompt()

        if key_down(VK_F8):
            wait_release(VK_F8)
            if index < len(steps):
                recorded.append({"step": steps[index][0], "label": steps[index][1], "skipped": True})
                print(f"    skipped {steps[index][0]}")
                index += 1
                last_click = None
                save_json()
            prompt()

        if key_down(VK_F9):
            wait_release(VK_F9)
            if recorded:
                last = recorded.pop()
                if not last["step"].startswith("extra_"):
                    index = max(0, index - 1)
                print(f"    undid {last['step']}")
                save_json()
            prompt()

        if key_down(VK_LBUTTON):
            x, y = cursor_pos()
            hwnd = find_clubgg_window()
            if hwnd:
                left, top, width, height = client_rect(hwnd)
                cx, cy = x - left, y - top
                if 0 <= cx < width and 0 <= cy < height:
                    try:
                        image = capture_marked(left, top, width, height, cx, cy)
                    except Exception:
                        image = None
                    last_click = {
                        "x": x, "y": y, "cx": cx, "cy": cy, "w": width, "h": height,
                        "image": image, "time": datetime.now().isoformat(timespec="seconds"),
                    }
                    target = steps[index][0] if index < len(steps) else "an extra step (F10)"
                    print(f"    clicked ({cx}, {cy}) - F2 saves it as {target}")
            wait_release(VK_LBUTTON)
        time.sleep(0.01)

    save_json()
    print(f"\nSaved {len(recorded)} step(s) to {out_json}")


if __name__ == "__main__":
    main()
