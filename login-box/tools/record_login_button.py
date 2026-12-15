"""Record one login button: hover and press F2; Escape cancels."""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
from pathlib import Path
import shutil
import time

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--step', choices=('signin_button', 'login_email_next', 'login_password_next',
                                      'dont_ask_again_checkbox', 'login_verify_button', 'login_code_first_box',
                                      'login_resend_code', 'promo_dismiss', 'promo_dont_show_today', 'promo_confirm'),
                    default='signin_button')
args = parser.parse_args()
labels = {'signin_button': 'Sign In', 'login_email_next': 'Next after email',
          'login_password_next': 'Next after password',
          'dont_ask_again_checkbox': "Don't ask again on this device checkbox",
          'login_verify_button': 'Verify', 'login_code_first_box': 'first verification code box',
          'login_resend_code': 'Resend code',
          'promo_dismiss': 'blank dimmed area ABOVE the promotion (dismiss)',
          'promo_dont_show_today': "Don't show today checkbox",
          'promo_confirm': 'Confirm button on promotion carousel page 2 (not a promotion link)'}
label = labels[args.step]
user32 = ctypes.windll.user32
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except OSError:
    user32.SetProcessDPIAware()

print(f'Hover the ClubGG {label} button and press F2. Escape cancels.', flush=True)
deadline = time.monotonic() + 240
while time.monotonic() < deadline:
    if user32.GetAsyncKeyState(0x1B) & 0x8000:
        print('Recording cancelled; coordinates unchanged.', flush=True)
        break
    hwnd = user32.FindWindowW('UnityWndClass', 'ClubGG') or user32.FindWindowW(None, 'ClubGG')
    if hwnd and user32.GetForegroundWindow() == hwnd and user32.GetAsyncKeyState(0x71) & 0x8000:
        point, origin, rect = wt.POINT(), wt.POINT(), wt.RECT()
        user32.GetCursorPos(ctypes.byref(point))
        user32.ClientToScreen(hwnd, ctypes.byref(origin))
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        x, y = point.x - origin.x, point.y - origin.y
        if not (0 <= x < rect.right and 0 <= y < rect.bottom):
            print(f'Pointer outside ClubGG; hover {label} and press F2 again.', flush=True)
            time.sleep(0.5)
            continue
        path = ROOT / 'coordinates.json'
        config = json.loads(path.read_text(encoding='utf-8-sig'))
        backup = ROOT / f'ops/migration/coordinates_before_{args.step}_recapture.json'
        if not backup.exists():
            shutil.copy2(path, backup)
        window = config['window']
        saved = {'x': round(x * window['client_width'] / rect.right),
                 'y': round(y * window['client_height'] / rect.bottom),
                 'label': f'{label} button recaptured on migrated server'}
        config.setdefault('login', {})[args.step] = saved
        temporary = path.with_suffix('.recording.tmp')
        temporary.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
        temporary.replace(path)
        result = {'saved': True, 'step': args.step, 'point': saved,
                  'observed_client_size': [rect.right, rect.bottom]}
        name = 'signin' if args.step == 'signin_button' else args.step
        (ROOT / f'ops/migration/{name}_recapture_result.json').write_text(json.dumps(result, indent=2))
        print(json.dumps(result), flush=True)
        break
    time.sleep(0.02)
else:
    print('Recording timed out; coordinates unchanged.', flush=True)
