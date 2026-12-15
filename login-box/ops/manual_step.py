"""Send one explicit operator action; print only its sanitized result."""
import argparse
import json
from pathlib import Path
import time
import uuid

parser = argparse.ArgumentParser()
parser.add_argument('action', choices=('launch_account', 'observe', 'click', 'type_email', 'type_password', 'stop'))
parser.add_argument('--step')
args = parser.parse_args()
run = Path(__file__).resolve().parent / 'migration/manual_control'
command_path = run / 'command.json'
if command_path.exists():
    raise SystemExit('Another command is pending; no action sent')
command = {'id': uuid.uuid4().hex, 'action': args.action}
if args.action == 'launch_account':
    command['account_id'] = '0969f9ad-a835-46cf-a8f4-6aea5386ce34'
if args.step:
    command['step'] = args.step
temporary = command_path.with_suffix('.tmp')
temporary.write_text(json.dumps(command))
temporary.replace(command_path)
deadline = time.monotonic() + 45
while time.monotonic() < deadline:
    try:
        result = json.loads((run / 'result.json').read_text())
        if result.get('command_id') == command['id']:
            print(json.dumps(result, indent=2))
            break
    except (OSError, ValueError):
        pass
    time.sleep(0.5)
else:
    print(json.dumps({'pending': True, 'command_id': command['id']}))
