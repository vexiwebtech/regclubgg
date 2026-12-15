"""Credential-free diagnostics for a user-operated GGPass verification test."""
import re

WORDS = ('email', 'verification', 'verify', 'required', 'invalid', 'expired',
         'incorrect', 'code', 'otp', 'rate', 'limit', 'sent', 'success',
         'password', 'challenge', 'additional', 'mismatch', 'resend')
ENUM_KEYS = {'type', 'status', 'action', 'actionType', 'nextAction', 'reason', 'code'}
PRIVATE_KEYS = re.compile(r'password|token|secret|email|phone|cookie|authorization|code|otp|session|user|name|address', re.I)


def shape(value, depth=0):
    if depth > 4:
        return '<depth-limit>'
    if isinstance(value, dict):
        return {str(key): shape(item, depth + 1) for key, item in list(value.items())[:60]}
    if isinstance(value, list):
        return {'type': 'array', 'count': len(value), 'item_shapes': [shape(v, depth + 1) for v in value[:3]]}
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, (int, float)):
        return 'number'
    return 'string' if isinstance(value, str) else 'other'


def safe_response(body):
    if not isinstance(body, dict):
        return {'shape': shape(body)}
    enums, flags = {}, {}
    for key, value in body.items():
        if key in ENUM_KEYS and isinstance(value, str) and re.fullmatch(r'[A-Za-z_. :\-]{2,80}', value):
            if any(word in value.lower() for word in WORDS):
                enums[key] = [word for word in WORDS if word in value.lower()]
        if isinstance(value, bool) and not PRIVATE_KEYS.search(key):
            flags[key] = value
    error_text = ' '.join(str(body.get(k, '')) for k in ('code', 'description', 'message')).lower()
    return {'shape': shape(body), 'safe_enums': enums, 'flags': flags,
            'error_keywords': [word for word in WORDS if word in error_text],
            'access_token_present': isinstance(body.get('accessToken'), str) and bool(body['accessToken'].strip())}
