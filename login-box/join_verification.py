"""Conservative verifier for already-decoded ClubGG messages.

This module does NOT decode native wire traffic. Adapters must supply a session,
request correlation and verified decoder provenance; names or screenshots alone
are never membership evidence.
"""
import json
import math
import time
from pathlib import Path


class JoinVerifier:
    def __init__(self, club_code, session_id, started_at, success_codes=(), club_no=None):
        self.club_code = str(club_code)
        self.club_no = str(club_no) if club_no is not None else None
        self.session_id = session_id
        self.started_at = started_at
        self.success_codes = tuple(success_codes)
        self.requests = set()
        self.status = "unconfirmed"
        self.reason = "No correlated decoded server response"
        self.evidence = []
        self.last_time = started_at

    def feed(self, event):
        if not isinstance(event, dict) or event.get("source") != "native_decoder" or event.get("decoded") is not True or event.get("checksum_valid") is not True or event.get("build_validated") is not True:
            return
        if not self.session_id or event.get("session_id") != self.session_id:
            return
        stamp = event.get("captured_at")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp < self.started_at or stamp > time.time() + 5:
            return
        if stamp < self.last_time:
            return
        name = str(event.get("message", "")).removeprefix("P_")
        fields = event.get("fields")
        if not isinstance(fields, dict):
            return
        request = event.get("request_id")
        if not isinstance(request, (str, int)) or isinstance(request, bool):
            request = None
        if name == "Club_Join_REQ" and event.get("direction") == "client":
            # The adapter must map the public club code from a search response;
            # club_no is an internal identifier and is not assumed equal to it.
            if str(event.get("club_code", "")) == self.club_code and fields.get("club_no") is not None and request is not None:
                number = str(fields["club_no"])
                if self.club_no is not None and number != self.club_no:
                    return
                self.club_no = number
                self.requests.add(str(request))
            return
        if event.get("direction") != "server":
            return
        matching_club = self.club_no is not None and str(fields.get("club_no", "")) == self.club_no
        correlated = request is not None and str(request) in self.requests
        status = None
        reason = None
        if name == "Club_Join_RES" and correlated:
            code = fields.get("err_cd")
            if not self.success_codes or code is None:
                return
            accepted = any(type(code) is type(expected) and code == expected for expected in self.success_codes)
            if accepted and fields.get("is_auto_approve") is True:
                status, reason = "confirmed", "Server accepted the correlated join with automatic approval"
            else:
                status = "pending" if accepted else "rejected"
                reason = "Request accepted; approval pending" if accepted else "Server rejected join request"
            # This is the actual checksum-validated RES for the mapped request,
            # not a setting read from search metadata or a protocol definition.
        elif name == "Club_Join_Approve_INFO" and matching_club:
            approved = fields.get("is_approve")
            if type(approved) is not bool:
                return
            status = "confirmed" if approved else "rejected"
            reason = "Server approved membership" if approved else "Server denied membership"
        elif name == "Club_Join_INFO" and matching_club:
            status, reason = "confirmed", "Server emitted matching join notification"
        elif name == "Club_Leave_Club_RES" and matching_club:
            code = fields.get("err_cd")
            if any(type(code) is type(expected) and code == expected for expected in self.success_codes):
                status, reason = "unconfirmed", "Membership ended after the join"
        if status is not None:
            self.status, self.reason, self.last_time = status, reason, stamp
            self.evidence.append({"message":name, "captured_at":stamp, "status":status})
            self.evidence = self.evidence[-20:]

    def result(self):
        return {"success": self.status == "confirmed", "verified": self.status == "confirmed",
                "verification_status":self.status, "reason":self.reason,
                "club_code":self.club_code, "evidence":list(self.evidence)}


def read_events(path, max_bytes=2_000_000):
    """Bounded JSONL reader; an incomplete final write is ignored until next poll."""
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size-max_bytes))
            if size > max_bytes:
                handle.readline()
            data = handle.read(max_bytes)
    except OSError:
        return []
    events = []
    for line in data.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def verify_events(path, club_code, session_id, started_at, success_codes=(), club_no=None):
    verifier = JoinVerifier(club_code, session_id, started_at, success_codes, club_no)
    events = read_events(path)
    def timestamp(event):
        value = event.get("captured_at")
        return value if type(value) in (int, float) and math.isfinite(value) else -1
    for event in sorted(events, key=timestamp):
        verifier.feed(event)
    return verifier.result()
