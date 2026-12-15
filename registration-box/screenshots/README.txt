# ClubGG Registration Bot — Screenshots Guide
#
# Place your ClubGG UI screenshots here.
# The bot uses these images to find and click buttons via pyautogui.
#
# ═══════════════════════════════════════════════════════════
# REQUIRED SCREENSHOTS (take from your VPS at 1920x1080):
# ═══════════════════════════════════════════════════════════
#
# btn_join.png         → The "Join" / "Sign Up" button on the ClubGG login screen
# btn_next.png         → The "Next" button (used multiple times during registration)
# btn_verify.png       → The "Verify" button on the code entry screen
# btn_skip.png         → The "Skip" button on the survey screen
# btn_confirm.png      → The "Confirm" button at the final step
# input_email.png      → The email input field (empty state)
# input_code.png       → The first digit box of the verification code entry
# input_password.png   → The password field (empty state)
# input_nickname.png   → The nickname/display name field (empty state)
# checkbox_terms.png   → The terms & conditions checkbox (unchecked state)
#
# ═══════════════════════════════════════════════════════════
# HOW TO CAPTURE:
# ═══════════════════════════════════════════════════════════
#
# 1. Open ClubGG on the VPS (same resolution the bot will use)
# 2. Use Windows Snipping Tool (Win+Shift+S) to capture each element
# 3. Crop tightly around the button/field — no extra whitespace
# 4. Save as PNG in this folder
# 5. Test with: python -c "import pyautogui; print(pyautogui.locateOnScreen('screenshots/btn_join.png', confidence=0.8))"
#
# TIP: If confidence matching fails, try lowering confidence to 0.7 or retaking at exact screen DPI

#
# PROFILE SETUP FALLBACK SCREENSHOTS:
#
# The CDP worker first tries DOM selectors for avatar/flag. If ClubGG does not
# expose stable labels/attributes, PyAutoGUI fallback needs these screenshots:
#
# Opener screenshots in this folder:
# profile_avatar.png                 - Avatar/profile control that opens avatar picker
# profile_flag.png                   - Flag/country control that opens flag picker
# profile_country.png                - Alternate flag/country opener name
# btn_profile_avatar.png             - Alternate avatar opener name
# btn_profile_flag.png               - Alternate flag opener name
#
# Optional picker confirm screenshots in this folder:
# btn_profile_avatar_confirm.png
# btn_profile_flag_confirm.png
# btn_done.png
#
# Target screenshots in subfolders:
# avatars/<preferred_avatar_key>.png - Exact avatar tile/button in picker
# flags/<preferred_flag_code>.png    - Exact flag/country tile/button in picker
#
# Filenames are normalized to lowercase. Dashboard "US" maps to flags/us.png.
