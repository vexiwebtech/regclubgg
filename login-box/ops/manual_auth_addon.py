"""Continuous sanitized response capture; no UI automation and no raw flows."""
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from auth_capture import safe_response, shape
from login_verification import AUTH_HOSTS
from registration_flow import mitm_result_addon as evidence

running = evidence.running


def response(flow):
    evidence.response(flow)
    parts = urlsplit(flow.request.pretty_url)
    if parts.hostname not in AUTH_HOSTS or not parts.path.startswith('/v1/onepass/'):
        return
    try:
        body = json.loads(flow.response.content)
    except (TypeError, ValueError):
        body = None
    try:
        request = json.loads(flow.request.content or b'{}')
    except (TypeError, ValueError):
        request = None
    record = {'captured_at': time.time(), 'session_id': evidence.SESSION_ID,
              'host': parts.hostname, 'path': parts.path, 'method': flow.request.method,
              'http_status': flow.response.status_code, 'request_shape': shape(request),
              'response': safe_response(body)}
    path = os.environ['MITM_DIAGNOSTIC_PATH']
    with open(path, 'a', encoding='utf-8') as handle:
        handle.write(json.dumps(record) + '\n')
