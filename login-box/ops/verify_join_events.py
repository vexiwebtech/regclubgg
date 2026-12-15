"""Evaluate decoded event files offline. Does not create or decode events."""
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from join_verification import verify_events

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("events", type=Path)
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--club", required=True)
    parser.add_argument("--club-no")
    parser.add_argument("--success-codes", default="[]", help="JSON list; only use validated protocol success codes")
    args = parser.parse_args()
    session = json.loads(args.session.read_text())
    codes = json.loads(args.success_codes)
    if not isinstance(codes, list):
        parser.error("success-codes must be a JSON list")
    result = verify_events(args.events, args.club, session["session_id"], session["started_at"], codes, args.club_no)
    print(json.dumps(result, indent=2))
