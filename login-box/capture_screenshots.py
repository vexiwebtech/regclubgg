"""
Screenshot capture helper — Run this on the VPS to interactively capture
all required screenshots for the ClubGG bot.

Usage:
    python capture_screenshots.py

It will guide you through capturing each required UI element.
"""

import os
import sys
import time

try:
    import pyautogui
    from PIL import Image
except ImportError:
    print("Install dependencies first: pip install pyautogui Pillow")
    sys.exit(1)

SCREENSHOTS_DIR = os.path.join(os.path.dirname(__file__), "screenshots")
os.makedirs(SCREENSHOTS_DIR, exist_ok=True)

REQUIRED = [
    ("btn_join.png", "The 'Join' or 'Sign Up' button on the ClubGG login screen"),
    ("btn_next.png", "The 'Next' button (red/pink, used on multiple screens)"),
    ("btn_verify.png", "The 'Verify' button on the code verification screen"),
    ("btn_skip.png", "The 'Skip' button on the survey ('How did you hear about us?')"),
    ("btn_confirm.png", "The 'Confirm' button at the final registration step"),
    ("input_email.png", "The email input field (empty state, on GGPass screen)"),
    ("input_code.png", "The first code digit box on the verification screen"),
    ("input_password.png", "The password field (empty state)"),
    ("input_nickname.png", "The nickname/display name field (empty state)"),
    ("checkbox_terms.png", "The terms & conditions checkbox (unchecked)"),
]


def capture_region(filename, description):
    path = os.path.join(SCREENSHOTS_DIR, filename)
    if os.path.exists(path):
        resp = input(f"  '{filename}' already exists. Overwrite? (y/N): ").strip().lower()
        if resp != "y":
            print(f"  Skipped.\n")
            return

    print(f"\n  📸 Capture: {description}")
    print(f"     File: screenshots/{filename}")
    print(f"     → Position your mouse at the TOP-LEFT corner of the element, then press Enter")
    input("     Press Enter when ready...")

    print("     → Now move your mouse to the BOTTOM-RIGHT corner of the element")
    input("     Press Enter when ready...")

    # Take full screenshot then ask for manual coordinates
    print("     Taking full screenshot for reference...")
    full = pyautogui.screenshot()
    full_path = os.path.join(SCREENSHOTS_DIR, "_full_screen.png")
    full.save(full_path)

    print(f"\n     Full screenshot saved to: {full_path}")
    print(f"     Open it in Paint/image editor, find the pixel coordinates of the element.")
    print(f"     Enter coordinates as: x1,y1,x2,y2 (e.g. 200,750,340,800)")

    coords = input("     Coordinates: ").strip()
    try:
        x1, y1, x2, y2 = [int(c.strip()) for c in coords.split(",")]
        region = full.crop((x1, y1, x2, y2))
        region.save(path)
        print(f"  ✅ Saved: {path} ({x2-x1}x{y2-y1} px)\n")
    except Exception as e:
        print(f"  ❌ Error: {e}. Try again.\n")


def main():
    print("=" * 60)
    print("📸 ClubGG Bot — Screenshot Capture Tool")
    print("=" * 60)
    print(f"\nThis tool helps you capture the {len(REQUIRED)} required screenshots.")
    print("Make sure ClubGG is open and visible on screen.\n")

    existing = [f for f, _ in REQUIRED if os.path.exists(os.path.join(SCREENSHOTS_DIR, f))]
    missing = [f for f, _ in REQUIRED if not os.path.exists(os.path.join(SCREENSHOTS_DIR, f))]

    print(f"  ✅ Already captured: {len(existing)}")
    print(f"  ❌ Missing: {len(missing)}")
    if existing:
        for f in existing:
            print(f"     ✓ {f}")
    if missing:
        for f in missing:
            print(f"     ✗ {f}")

    print()
    resp = input("Start capturing? (Y/n): ").strip().lower()
    if resp == "n":
        return

    for filename, description in REQUIRED:
        capture_region(filename, description)

    # Final check
    print("\n" + "=" * 60)
    print("📋 Final Check")
    print("=" * 60)
    all_ok = True
    for filename, desc in REQUIRED:
        path = os.path.join(SCREENSHOTS_DIR, filename)
        exists = os.path.exists(path)
        if exists:
            img = Image.open(path)
            print(f"  ✅ {filename:25s} {img.size[0]}x{img.size[1]} px")
        else:
            print(f"  ❌ {filename:25s} MISSING")
            all_ok = False

    if all_ok:
        print("\n🎉 All screenshots ready! You can now run: python clubgg_bot.py")
    else:
        print("\n⚠️  Some screenshots are missing. Run this tool again to capture them.")


if __name__ == "__main__":
    main()
