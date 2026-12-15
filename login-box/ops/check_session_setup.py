import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from session_preflight import check_setup

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Read-only local worker readiness checks')
    parser.add_argument('--allow-non-admin', action='store_true', help='Inspect configuration now; the actual worker must still be elevated')
    args = parser.parse_args()
    report = check_setup(require_admin=not args.allow_non_admin)
    print(json.dumps(report, indent=2))
    sys.exit(0 if report['ready'] else 1)
