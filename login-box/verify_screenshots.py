"""
Screenshot verification tool — Tests if the bot can find each
required element on the current screen.

Usage:
    1. Open ClubGG to the login screen
    2. Run: python verify_screenshots.py
"""

import os
import sys

try:
    import pyautogui
    from PIL import Image
except ImportError:
    print("Install dependencies: pip install pyautogui Pillow opencv-python")
    sys.exit(1)

SCREENSHOTS_DIR = os.path.join(os.path.dirname(__file__), "screenshots")

REQUIRED = [
    "btn_join.png",
    "btn_next.png",
    "btn_verify.png",
    "btn_skip.png",
    "btn_confirm.png",
    "input_email.png",
    "input_code.png",
    "input_password.png",
    "input_nickname.png",
    "checkbox_terms.png",
]


def main():
    print("=" * 60)
    print("🔍 ClubGG Bot — Screenshot Verification")
    print("=" * 60)
    print("\nChecking which screenshots exist and can be matched on screen...\n")

    for filename in REQUIRED:
        path = os.path.join(SCREENSHOTS_DIR, filename)
        if not os.path.exists(path):
            print(f"  ❌ {filename:25s} FILE MISSING")
            continue

        img = Image.open(path)
        size_str = f"{img.size[0]}x{img.size[1]}"

        try:
            location = pyautogui.locateOnScreen(path, confidence=0.8)
            if location:
                print(f"  ✅ {filename:25s} ({size_str:>9s}) FOUND at ({location.left}, {location.top})")
            else:
                print(f"  ⚠️  {filename:25s} ({size_str:>9s}) Not visible on screen (OK if not on this page)")
        except Exception as e:
            print(f"  ⚠️  {filename:25s} ({size_str:>9s}) Match error: {e}")

    print("\n💡 Elements may not be visible if ClubGG isn't on the right screen.")
    print("   The bot handles this with coordinate fallbacks during registration.")


if __name__ == "__main__":
    main()
