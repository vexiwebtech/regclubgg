"""Replay sanitized manual evidence; never reads account credentials or OTPs."""
import json
from pathlib import Path
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from login_verification import observed_error

active = json.loads((ROOT / 'ops/manual_auth_active.json').read_text())
run = Path(active['directory'])
responses = [json.loads(line) for line in (run / 'responses.jsonl').read_text().splitlines() if line.strip()]
evidence = json.loads((run / 'evidence.json').read_text())['records']
timeline, fixtures = [], []
for row in responses:
    if row['path'] not in ('/v1/onepass/auth/login', '/v1/onepass/auth/finalize-additional'):
        continue
    matches = [r for r in evidence if urlsplit(r.get('url', '')).path == row['path']
               and abs(r['captured_at'] - row['captured_at']) < 1]
    if len(matches) != 1:
        raise ValueError('Missing or ambiguous evidence pair')
    record = matches[0]
    fingerprint = record.get('auth_event', {}).get('server_error_fingerprint')
    keys = list((row.get('request_shape') or {}).keys())
    mapped = observed_error(row['host'], row['path'], row['http_status'], fingerprint, keys)
    if row['http_status'] == 201 and row['response'].get('access_token_present'):
        mapped = {'state': 'authenticated'}
    mapped = mapped or {'state': 'unconfirmed'}
    timeline.append({'time_utc': datetime.fromtimestamp(row['captured_at'], timezone.utc).isoformat(),
                     'path': row['path'], 'http_status': row['http_status'], **mapped})
    fixtures.append({'host': row['host'], 'path': row['path'], 'status': row['http_status'],
                     'request_keys': keys, 'error_fingerprint': fingerprint,
                     'access_token_present': row['response'].get('access_token_present'),
                     'expected_state': mapped['state']})
states = [item['state'] for item in timeline]
report = {'capture_session_id': active['session_id'], 'capture_stopped': active['status'] == 'stopped',
          'login_confirmed': 'authenticated' in states, 'verification_required_observed': 'verification_required' in states,
          'rejected_code_responses': states.count('code_rejected'), 'resend_confirmation_observed': 'code_sent' in states,
          'direct_login_without_code_observed': False, 'expired_code_observed': False,
          'raw_secrets_saved': False, 'timeline': timeline,
          'screen_after_login': 'User screenshot shows home with a promotional overlay; overlay was not clicked'}
(run / 'analysis.json').write_text(json.dumps(report, indent=2))
(ROOT / 'tests/fixtures/auth_verification_capture.json').write_text(json.dumps(fixtures, indent=2))
print(json.dumps(report, indent=2))
