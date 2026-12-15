"""Clear local native auto-login state with ClubGG stopped; never read credentials."""
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import winreg

KEY = r'Software\NSUS Limited\ClubGG'
LOGIN_VALUES = ('Password_Auto_h3896198058', 'LoginType_h212683230',
                'UserID_h2934586073', 'recent_user_id_h4016313298')


def reset(archive_root):
    check = subprocess.run(
        ['powershell.exe', '-NoProfile', '-Command',
         "if (Get-Process ClubGG -ErrorAction SilentlyContinue) { exit 1 }"],
        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    if check.returncode:
        return {'success': False, 'error': 'ClubGG is still running; native login state was left untouched'}
    try:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as key:
                for name in LOGIN_VALUES:
                    try:
                        winreg.DeleteValue(key, name)
                    except FileNotFoundError:
                        pass
        except FileNotFoundError:
            pass
        # ClubGG uses Vuplex, independently of the worker's WebView2 profile.
        native_root = (Path(os.environ['USERPROFILE']) / 'AppData/LocalLow/NSUS Limited/ClubGG').resolve()
        profile = (native_root / 'Vuplex.WebView/chromium-cache/Default').resolve()
        destination_root = Path(archive_root).resolve()
        destination = destination_root / datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
        if not profile.is_relative_to(native_root) or not destination.is_relative_to(destination_root):
            raise ValueError('Native profile archive path check failed')
        archived = False
        if profile.exists():
            destination.mkdir(parents=True)
            profile.rename(destination / 'native_browser_profile')
            archived = True
        return {'success': True, 'native_login_cleared': True, 'native_browser_profile_archived': archived}
    except (OSError, ValueError, KeyError):
        return {'success': False, 'error': 'Native login reset did not complete; logged-out status remains unconfirmed'}
