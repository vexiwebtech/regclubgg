"""Read-only milestone monitor. No credentials, UI actions or dashboard writes."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / 'ops/background_monitor'
RUN.mkdir(exist_ok=True)
STOP = RUN / 'STOP'
LOG = ROOT / 'bot.log'
STATE = RUN / 'state.json'
EVENTS = RUN / 'events.jsonl'
position = LOG.stat().st_size if LOG.exists() else 0
state = {'monitor_pid': os.getpid(), 'status': 'watching', 'started_at_utc': datetime.now(timezone.utc).isoformat(),
         'ui_actions_automated': False, 'events_since_start': 0}
signals = (
    ('starting action=login_animator', 'login_started'),
    ('starting action=join_club', 'join_started'),
    ('MITM ready', 'proxy_ready'),
    ('HTTP 407', 'proxy_authentication_rejected'),
    ('Waiting for ClubGG startup', 'waiting_for_signin'),
    ('verification required; keeping ClubGG open', 'verification_required'),
    ('Promotion pop-up dismissed', 'promotion_dismissed'),
    ('Promotion dismissal is not confirmed', 'promotion_unconfirmed'),
    ('Join blocked:', 'join_blocked'),
    ('post_login_ui_unconfirmed', 'ui_unconfirmed'),
    ('Stopped by user', 'worker_interrupted'),
    ('Realtime connected', 'worker_connected'),
)
try:
    while not STOP.exists():
        if LOG.exists():
            if LOG.stat().st_size < position:
                position = 0
            with LOG.open('rb') as source:
                source.seek(position)
                lines = source.readlines()
                position = source.tell()
            for raw in lines:
                line = raw.decode('utf-8', errors='replace')
                kinds = [kind for phrase, kind in signals if phrase in line]
                match = re.search(r'Bot task ([0-9a-f-]{36}): (completed|failed)', line)
                if match:
                    kinds.append('task_' + match[2])
                for kind in kinds:
                    event = {'observed_at_utc': datetime.now(timezone.utc).isoformat(), 'event': kind}
                    if match:
                        event['task_id'] = match[1]
                    with EVENTS.open('a', encoding='utf-8') as output:
                        output.write(json.dumps(event) + '\n')
                    state['last_event'] = event
                    state['events_since_start'] += 1
        state['updated_at_utc'] = datetime.now(timezone.utc).isoformat()
        temporary = STATE.with_suffix('.tmp')
        temporary.write_text(json.dumps(state, indent=2))
        temporary.replace(STATE)
        time.sleep(2)
finally:
    state.update(status='stopped', updated_at_utc=datetime.now(timezone.utc).isoformat())
    STATE.write_text(json.dumps(state, indent=2))
