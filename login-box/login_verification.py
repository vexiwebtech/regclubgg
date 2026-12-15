"""Sanitized GGPass verification events. HTTP errors alone never imply a challenge."""
import hashlib
import re
from urllib.parse import urlsplit

AUTH_HOSTS = {'signin.ggpass.com', 'signin01.plservice01.com'}
# Validated against the user-operated 2026-10-27 capture. These are hashes of
# server error identifiers, never hashes of submitted OTPs or credentials.
EMAIL_CODE_REQUIRED = '58d4e13b74924a7d'
EMAIL_CODE_REJECTED = 'abbb8e050426520c'


def observed_error(host, path, status, fingerprint, request_keys):
    if (host, path, status) != ('signin.ggpass.com', '/v1/onepass/auth/login', 422):
        return None
    if fingerprint == EMAIL_CODE_REQUIRED:
        return {'state': 'code_sent' if 'methodType' in request_keys and 'mfaCode' not in request_keys
                else 'verification_required', 'code_sent': True}
    if fingerprint == EMAIL_CODE_REJECTED:
        return {'state': 'code_rejected'}
    return None


def auth_event(host, path, status, body, request=None):
    if host not in AUTH_HOSTS or not path.startswith('/v1/onepass/auth/'):
        return None
    if not isinstance(body, dict):
        return None
    if path == '/v1/onepass/auth/methods' and status == 200 and body.get('availablePasswordLogin') is True:
        return {'state': 'password_entry_available', 'http_status': 200}
    if (path in ('/v1/onepass/auth/login', '/v1/onepass/auth/finalize-additional')
            and status == 201 and isinstance(body.get('accessToken'), str)
            and body['accessToken'].strip()):
        return {'state': 'authenticated'}
    # Derive categories in memory; never retain response text, tokens or OTPs.
    error = ' '.join(str(body.get(key, '')) for key in ('code', 'description', 'message')).lower()
    event = {'state': 'unknown', 'http_status': status}
    if status >= 400:
        fingerprint = hashlib.sha256(str(body['code']).encode()).hexdigest()[:16] if body.get('code') is not None else None
        request = request if isinstance(request, dict) else {}
        observed = observed_error(host, path, status, fingerprint, request)
        if observed:
            # The captured resend repeated login with methodType but omitted
            # mfaCode; the response explicitly reported that an email was sent.
            event.update(observed)
        elif ('code' in error or 'otp' in error) and any(word in error for word in ('invalid', 'incorrect', 'mismatch', 'expired')):
            event['state'] = 'code_expired' if 'expired' in error else 'code_rejected'
        elif re.search(r'(email.{0,30}verif|verif.{0,30}email)', error) and any(word in error for word in ('required', 'needed', 'verify your email')):
            event['state'] = 'verification_required'
        elif status == 429:
            event['state'] = 'rate_limited'
        else:
            event['state'] = 'auth_request_rejected'
        if fingerprint:
            event['server_error_fingerprint'] = fingerprint
    # Resend/verify endpoints must be mapped from a live capture. Merely seeing
    # HTTP 200 or a path containing "code" is not enough to report success.
    return event


def summarize(records, session_id, since, now):
    latest = {'state': 'unknown'}
    for record in sorted((r for r in records if isinstance(r, dict)), key=lambda r: r.get('captured_at', 0)):
        timestamp = record.get('captured_at')
        if (record.get('session_id') != session_id or type(timestamp) not in (int, float)
                or not since <= timestamp <= now + 5):
            continue
        parts = urlsplit(record.get('url', ''))
        if parts.hostname not in AUTH_HOSTS or not parts.path.startswith('/v1/onepass/auth/'):
            continue
        event = record.get('auth_event')
        if not isinstance(event, dict) or event.get('state') == 'unknown':
            continue
        if latest['state'] == 'authenticated':
            continue
        latest = {**event, 'captured_at': timestamp, 'path': parts.path}
    return latest
