"""Capture minimal verification evidence from configured application hosts."""
import json
import os
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from login_verification import AUTH_HOSTS, auth_event

RESULT_PATH = os.environ.get("MITM_RESULT_PATH") or os.path.join(os.path.dirname(__file__), "mitm_results.json")
ALLOWED_HOSTS = tuple(host.strip().lower() for host in os.getenv("MITM_CAPTURE_HOSTS", "clubgg.com,ggpass.com,signin01.plservice01.com").split(",") if host.strip())
RULES_PATH = os.getenv("MITM_RULES_PATH", "")
SESSION_ID = os.getenv("MITM_SESSION_ID", "")


def running():
    # Credentials stay in the child environment, never the command line or results.
    auth = os.getenv("MITM_UPSTREAM_AUTH")
    if auth:
        from mitmproxy import ctx
        ctx.options.update(upstream_auth=auth)


def apply_rules(parts, status, payload, request_body):
    """Exact endpoint/field rules only; no success inferred from HTTP 200 alone."""
    if not RULES_PATH:
        return None
    try:
        with open(RULES_PATH, encoding="utf-8") as handle:
            rules = json.load(handle)
        request = json.loads(request_body) if request_body else {}
    except (OSError, ValueError, TypeError):
        return None
    for rule in rules if isinstance(rules, list) else []:
        if rule.get("host") != parts.hostname or rule.get("path") != parts.path or not 200 <= status < 300:
            continue
        value = payload
        for key in rule.get("success_path", "").split("."):
            value = value.get(key) if isinstance(value, dict) else None
        expected = rule.get("success_value", True)
        if type(value) is not type(expected) or value != expected:
            continue
        kind = rule.get("kind")
        if kind == "login":
            return {"authenticated": True, "rule_kind": "login"}
        if kind == 'verification' and rule.get('state') in ('verification_required', 'code_sent', 'code_accepted'):
            return {'verification_event': {'state': rule['state']}, 'rule_kind': 'verification'}
        if kind == "join":
            source = request if rule.get("club_source") == "request" else payload
            club = source
            for key in rule.get("club_path", "club_code").split("."):
                club = club.get(key) if isinstance(club, dict) else None
            if isinstance(club, (str, int)) and not isinstance(club, bool):
                return {"joined": True, "club_code": str(club), "rule_kind": "join"}
    return None


SAFE_FIELDS = {"authenticated", "logged_in", "success", "joined", "club_id", "club_code"}


def _append_record(record):
    try:
        with open(RESULT_PATH, encoding="utf-8") as handle:
            previous = json.load(handle)
        records = previous.get("records", []) if isinstance(previous, dict) else previous
        if not isinstance(records, list):
            records = []
    except (OSError, ValueError):
        records = []
    directory = os.path.dirname(os.path.abspath(RESULT_PATH))
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"records": (records + [record])[-200:]}, handle)
        os.replace(temporary, RESULT_PATH)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def response(flow):
    if not flow.response:
        return
    parts = urlsplit(flow.request.pretty_url)
    host = (parts.hostname or "").lower()
    discovery = os.getenv("MITM_DISCOVERY_PATH")
    if discovery:
        metadata = {"time": time.time(), "host": host, "path": parts.path, "status": flow.response.status_code, "type": flow.response.headers.get("content-type", "")}
        try:
            body = json.loads(flow.response.content)
            def keys(value, prefix="", depth=0):
                if depth > 5 or not isinstance(value, dict):
                    return []
                result = []
                for key, nested in list(value.items())[:60]:
                    path = prefix + str(key)
                    result.append(path)
                    result.extend(keys(nested, path + ".", depth + 1))
                return result
            metadata["keys"] = keys(body)[:300]
            if host in ("api.clubgg.com", "api2.clubgg.com") and isinstance(body, dict):
                result = body.get("result")
                if isinstance(result, (int, bool)) or isinstance(result, str) and len(result) <= 40:
                    metadata["result_code"] = result
                try:
                    request = json.loads(getattr(flow.request, "content", b"") or b"{}")
                except (ValueError, TypeError):
                    request = {}
                if isinstance(request, dict):
                    metadata["request_keys"] = sorted(request.keys())[:80]
        except (ValueError, TypeError):
            pass
        with open(discovery, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(metadata) + "\n")
    if not any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_HOSTS):
        return
    # The post-login promotion is a Wix web page embedded in ClubGG. The page
    # load itself is the deterministic "promo is showing" signal; its response
    # is HTML (not JSON), so record it before the JSON parse below would bail.
    if (host == "www.clubgg.com" and flow.request.method == "GET"
            and 200 <= flow.response.status_code < 400
            and not parts.path.startswith(("/_", "/favicon"))):
        _append_record({
            "session_id": SESSION_ID,
            "url": urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", "")),
            "method": flow.request.method,
            "status": flow.response.status_code,
            "payload": {"rule_kind": "promotion", "promotion_shown": True, "page": parts.path},
            "response_keys": [],
            "captured_at": time.time(),
            "request_started_at": getattr(flow.request, "timestamp_start", time.time()),
        })
        return
    try:
        payload = json.loads(flow.response.content)
    except (ValueError, TypeError):
        return
    if not isinstance(payload, dict):
        return
    schema = sorted(str(key) for key in payload)[:100]
    verdict = apply_rules(parts, flow.response.status_code, payload, getattr(flow.request, "content", None))
    try:
        auth_request = json.loads(getattr(flow.request, 'content', b'') or b'{}')
    except (ValueError, TypeError):
        auth_request = {}
    event = auth_event(host, parts.path, flow.response.status_code, payload, auth_request)
    if verdict and verdict.get('rule_kind') == 'verification':
        event = verdict['verification_event']
    if (host in AUTH_HOSTS
            and parts.path in ("/v1/onepass/auth/login", "/v1/onepass/auth/finalize-additional")
            and flow.response.status_code == 201
            and isinstance(payload.get("accessToken"), str)
            and bool(payload["accessToken"].strip())):
        verdict = {"authenticated": True, "rule_kind": "login"}
    payload = verdict or {key: value for key, value in payload.items() if key in SAFE_FIELDS and isinstance(value, (bool, int, str)) and (isinstance(value, bool) or key in {"club_id", "club_code"})}
    record = {
        "session_id": SESSION_ID,
        "url": urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", "")),
        "method": flow.request.method,
        "status": flow.response.status_code,
        "payload": payload,
        "response_keys": schema,
        "captured_at": time.time(),
        "request_started_at": getattr(flow.request, "timestamp_start", time.time()),
    }
    if event:
        record['auth_event'] = event
    _append_record(record)
