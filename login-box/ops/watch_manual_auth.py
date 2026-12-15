"""User operates ClubGG; monitor only configures/captures its HTTP proxy traffic."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
import clubgg_bot as bot
from mitm_system_proxy import recover_stale_proxy

run = ROOT / 'ops' / ('manual_auth_' + datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S'))
run.mkdir()
active = ROOT / 'ops/manual_auth_active.json'
state = {'status': 'starting', 'directory': str(run), 'started_at': time.time(),
         'ui_actions_automated': False, 'raw_flows_saved': False}


def save():
    temp = active.with_suffix('.tmp')
    temp.write_text(json.dumps(state, indent=2))
    temp.replace(active)
    (run / 'state.json').write_text(json.dumps(state, indent=2))


save()
try:
    if not bot.is_windows_admin():
        raise RuntimeError('Administrator required')
    subprocess.run(['powershell.exe', '-NoProfile', '-Command',
        "Disable-ScheduledTask -TaskName 'ClubGG-session-Worker' | Out-Null"],
        creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, check=True)
    recover_stale_proxy()
    account = bot.fetch_animator('0969f9ad-a835-46cf-a8f4-6aea5386ce34')
    proxy = bot.get_proxy_server(account or {})
    if not proxy:
        raise RuntimeError('Selected dashboard proxy unavailable')
    bot.begin_verification_session()
    bot.MITM_RESULT_PATH = str(run / 'evidence.json')
    os.environ['MITM_DIAGNOSTIC_PATH'] = str(run / 'responses.jsonl')
    result = bot.start_mitm_forwarder(proxy, addon_path=str(ROOT / 'ops/manual_auth_addon.py'),
                                     result_path=bot.MITM_RESULT_PATH)
    if not result.get('success'):
        raise RuntimeError('MITM startup or selected proxy check failed')
    state.update(status='recording', session_id=bot._native_session_id,
                 port=result['listen_port'], capture_pid=bot._mitm_process.pid)
    save()
    deadline = time.monotonic() + 7200
    while time.monotonic() < deadline and not (run / 'STOP').exists():
        if bot._mitm_process.poll() is not None:
            raise RuntimeError('MITM process exited')
        time.sleep(1)
    state['status'] = 'stopped'
except Exception as exc:
    state.update(status='error', error_type=type(exc).__name__)
finally:
    bot.stop_mitm_forwarder()
    state.update(proxy_restored=True, ended_at=time.time())
    save()
