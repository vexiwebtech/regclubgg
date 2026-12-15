"""mitmproxy addon: read ClubGG's API verdicts off the decrypted stream and append
them to MITM_RESULT_FILE (JSONL) for the bot to consume.

Currently extracts the NICKNAME submit result -- the pixel-free, 100%-reliable signal:
  POST https://api.clubggnet.com/ggpass  body: p=16&...&nickname=<NAME>&...  (old in-signup)
  POST https://api.clubggnet.com/ggpass  body: p=4&nickname=<NAME>&user_no=..&otp_login_session_key=..
                                                 (NEW post-registration "Change Nickname" screen)
  response: {"result":0}                       -> accepted
            {"result":-400099,"code":"NICKNAME_ALREADY_EXISTS"} -> taken

Loaded by mitmdump via `-s mitm_result_addon.py`. The result file path comes from the
MITM_RESULT_FILE env var (set by the bot when it starts the chained MITM).
"""
import os
import re
import json
import time
import hashlib
from urllib.parse import parse_qs

RESULT_FILE = os.environ.get("MITM_RESULT_FILE", "")

# Avatar selection. ClubGG submits the chosen avatar in the profile request
#   POST api.clubggnet.com/ggpass  body: p=16&...&avatar_ty=1&avatar_no=<avatarId>&...
# where avatar_no is the catalog avatarId and avatar_ty=1 is the DEFAULT type (verified
# 2026-10-18: Confucius avatarId 38502 submitted as avatar_ty=1&avatar_no=38502). When
# MITM_AVATAR_NO is set, set avatar_no (and avatar_ty) on the outgoing request so the
# account gets the dashboard-assigned avatar from the 70-entry catalog regardless of
# which face is selected/visible on screen -- the client no longer has to scroll to or
# click an avatar below the fold.
FORCE_AVATAR_NO = os.environ.get("MITM_AVATAR_NO", "").strip()
FORCE_AVATAR_TY = (os.environ.get("MITM_AVATAR_TY", "").strip() or "1")

# Post-registration AVATAR change via the GGPass web app (opened from the Me-screen avatar
# pencil): the "Apply" click fires  PUT account.ggpass.com/v1/onepass/avatars  {"avatarId":N}
# -> 204. When an avatar is armed we rewrite avatarId so the bot can select ANY visible tile
# (no hunting for the dashboard face among ~70) and the dashboard avatar still lands. The id
# is read from MITM_AVATAR_ID (static, whole-run) OR, preferred for the per-account change,
# re-read from MITM_AVATAR_ID_FILE on every request so the bot can arm/clear it WITHOUT
# restarting mitmdump (env is fixed at subprocess start). avatarId == the catalog avatar_no.
FORCE_AVATAR_ID = os.environ.get("MITM_AVATAR_ID", "").strip()
AVATAR_ID_FILE = os.environ.get("MITM_AVATAR_ID_FILE", "")


def _current_avatar_id():
    """The avatarId to inject on the web avatar PUT: the static env wins, else the control
    file (set by the bot right before it clicks Apply). Empty/absent -> no injection."""
    if FORCE_AVATAR_ID:
        return FORCE_AVATAR_ID
    if AVATAR_ID_FILE:
        try:
            with open(AVATAR_ID_FILE, "r", encoding="utf-8") as f:
                v = (f.read() or "").strip()
            if v.isdigit():
                return v
        except Exception:
            pass
    return ""

# Opt-in full-body capture (for one-off investigations like the avatar catalog). When
# MITM_CATALOG_FILE is set, dump every ClubGG host's request+response bodies to it.
CATALOG_FILE = os.environ.get("MITM_CATALOG_FILE", "")
CATALOG_HOSTS = ("clubggnet.com", "clubgg.com", "clubggcdn.com",
                 "good-game-service.com", "ggpass.com", "service0")


def _write(obj):
    if not RESULT_FILE:
        return
    try:
        with open(RESULT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj) + "\n")
    except Exception:
        pass


def _catalog(line):
    if not CATALOG_FILE:
        return
    try:
        with open(CATALOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _catalog_dump(flow, which):
    if not CATALOG_FILE:
        return
    try:
        host = flow.request.pretty_host
        if not any(h in host for h in CATALOG_HOSTS):
            return
        # Body cap: avatar catalog (api.clubggnet.com/ggpass -> list1) is ~25KB and must
        # be captured whole, so don't truncate those; cap the noisy rest at 8000.
        cap = 8000
        if which == "req":
            body = flow.request.get_text(strict=False) or ""
            _catalog(f"[REQ ] {time.strftime('%H:%M:%S')} {flow.request.method} {flow.request.pretty_url}")
            if body:
                _catalog(f"       reqbody: {body[:cap]}")
        else:
            body = flow.response.get_text(strict=False) or ""
            ct = flow.response.headers.get("content-type", "")
            if '"list1"' in body or "avatarId" in body:
                cap = 2000000
            _catalog(f"[RESP] {time.strftime('%H:%M:%S')} {flow.response.status_code} "
                     f"{flow.request.pretty_url} ct={ct} len={len(body)}")
            if body:
                _catalog(f"       respbody: {body[:cap]}")
    except Exception:
        pass


def _apply_avatar(flow):
    """If MITM_AVATAR_NO is set, set avatar_no/avatar_ty on the p=16 profile submit."""
    if not FORCE_AVATAR_NO:
        return
    try:
        if "api.clubggnet.com" not in flow.request.pretty_host:
            return
        path = flow.request.path or ""
        if not path.startswith("/ggpass"):
            return
        body = flow.request.get_text(strict=False) or ""
        if "nickname=" not in body:
            return
        q = parse_qs(body, keep_blank_values=True)
        if (q.get("p") or [""])[0] != "16":
            return
        old_no = (q.get("avatar_no") or [""])[0]
        # Only the avatar fields change; everything else (nickname, keys, order) stays byte-for-byte.
        new_body = re.sub(r"avatar_no=[^&]*", "avatar_no=" + FORCE_AVATAR_NO, body)
        new_body = re.sub(r"avatar_ty=[^&]*", "avatar_ty=" + FORCE_AVATAR_TY, new_body)
        if new_body != body:
            flow.request.text = new_body
            _write({"ts": time.time(), "type": "avatar_injected", "from": old_no,
                    "avatar_no": FORCE_AVATAR_NO, "avatar_ty": FORCE_AVATAR_TY})
    except Exception as e:
        _write({"ts": time.time(), "type": "addon_error", "error": "avatar:" + str(e)})


def _apply_avatar_web(flow):
    """Rewrite avatarId on the GGPass web avatar submit so the dashboard avatar lands
    regardless of which tile the bot clicked:
      PUT account.ggpass.com/v1/onepass/avatars   body {"avatarId":<id>}  -> 204
    No-op unless an avatar is armed (MITM_AVATAR_ID or the MITM_AVATAR_ID_FILE control
    file). Only the avatarId value changes; the rest of the body is left byte-for-byte."""
    avatar_id = _current_avatar_id()
    if not avatar_id:
        return
    try:
        host = flow.request.pretty_host
        path = flow.request.path or ""
        if "ggpass.com" not in host or "/onepass/avatars" not in path:
            return
        if flow.request.method not in ("PUT", "POST"):
            return
        body = flow.request.get_text(strict=False) or ""
        if "avatarId" not in body:
            return
        new_body, n = re.subn(r'("avatarId"\s*:\s*)\d+', r"\g<1>" + avatar_id, body)
        if n and new_body != body:
            flow.request.text = new_body
            _write({"ts": time.time(), "type": "avatar_web_injected",
                    "avatar_id": avatar_id, "path": path})
    except Exception as e:
        _write({"ts": time.time(), "type": "addon_error", "error": "avatarweb:" + str(e)})


def request(flow):
    _catalog_dump(flow, "req")
    _apply_avatar(flow)
    _apply_avatar_web(flow)


# ── Email verification code (OTP) capture ───────────────────────────────────
# During sign-up the client enters the emailed code; ClubGG submits it to a
# GGPass endpoint. The exact p-value / field names for THIS build are not yet
# known, so for every GGPass POST that carries a code-like field we log:
#   - a compact "ggpass_call" discovery record (p, path, keys, result, code, resp
#     snippet) so the next test sign-up reveals the real endpoint/format, and
#   - a best-effort "code_verify" verdict (accepted / wrong / expired / unknown)
#     the bot can surface to the dashboard as the client's correct/wrong/resend
#     signal once the format is confirmed.
# This is additive logging only -- it never mutates the request or response.
CODE_FIELDS = ("authno", "auth_no", "certno", "certnumber", "cert_no",
               "otp", "otpno", "otp_no", "authcode", "auth_code",
               "verifycode", "verify_code", "emailcode", "email_code",
               "code", "pin", "pincode", "pin_code")

# GGPass OnePass auth/signup hosts. The LOGIN worker's email-code verification is
# signin.ggpass.com/v1/onepass/auth/login (login_verification.py), detected by a
# server_error_fingerprint = sha256(body['code'])[:16] (the endpoint returns 422
# for BOTH "code sent" and "code rejected", so HTTP status alone is useless).
# Registration's sign-up email-verify is very likely a DIFFERENT onepass path, so
# we log every onepass auth/signup call here in the SAME shape (path + request
# keys + fingerprint), making the registration rule a direct clone of the login
# one once a single test sign-up reveals the real path + fingerprints.
ONEPASS_HOSTS = ("ggpass.com", "plservice01.com")


def _onepass_fingerprint(resp_json):
    try:
        if isinstance(resp_json, dict) and resp_json.get("code") is not None:
            return hashlib.sha256(str(resp_json["code"]).encode()).hexdigest()[:16]
    except Exception:
        pass
    return None


def _capture_onepass(flow, host, path):
    """Mirror login_verification.py: record onepass auth/signup calls (request keys,
    status, server_error_fingerprint, token-presence) so registration's verify
    endpoint + sent/rejected fingerprints can be read straight off one capture."""
    try:
        if not (any(h in host for h in ONEPASS_HOSTS) and "/v1/onepass/" in path):
            return
        reqct = flow.request.headers.get("content-type", "")
        req = _parse_body(flow.request.get_text(strict=False) or "", reqct)
        resp = flow.response.get_text(strict=False) or ""
        try:
            rj = json.loads(resp)
        except Exception:
            rj = {}
        status = flow.response.status_code
        fp = _onepass_fingerprint(rj) if isinstance(rj, dict) else None
        has_token = bool(isinstance(rj, dict) and isinstance(rj.get("accessToken"), str)
                         and rj.get("accessToken").strip())
        # request keys only (never the OTP value); mfaCode presence distinguishes a
        # code SUBMIT from the initial send (login contract: methodType w/o mfaCode).
        req_keys = sorted(req.keys())[:40]
        # Capture more of the body for user-info endpoints (additional-infos / profile / me /
        # user) so the auto-assigned ClubGG username can be found for Phase B's
        # result.clubgg_username; keep auth/verify responses short (they carry no username).
        cap = 2000 if any(w in path for w in ("additional-infos", "profile", "/me", "user", "nickname")) else 300
        _write({"ts": time.time(), "type": "onepass_call", "host": host, "path": path,
                "method": flow.request.method, "status": status,
                "req_keys": req_keys, "has_mfacode": any("mfacode" == k or "mfa_code" == k
                                                          or "code" == k for k in req.keys()),
                "server_error_fingerprint": fp, "has_access_token": has_token,
                "resp": resp[:cap]})
    except Exception as e:
        _write({"ts": time.time(), "type": "addon_error", "error": "onepass:" + str(e)})


def _parse_body(text, ct):
    text = text or ""
    if not text:
        return {}
    if "json" in (ct or "").lower() or text.lstrip()[:1] == "{":
        try:
            j = json.loads(text)
            if isinstance(j, dict):
                return {str(k).lower(): ("" if v is None else str(v)) for k, v in j.items()}
        except Exception:
            return {}
        return {}
    try:
        q = parse_qs(text, keep_blank_values=True)
        return {str(k).lower(): (v[0] if v else "") for k, v in q.items()}
    except Exception:
        return {}


def _looks_like_code(val):
    v = (val or "").strip()
    return v.isdigit() and 3 <= len(v) <= 8


def _capture_code_verify(flow, host, path):
    """Log GGPass POSTs that carry an email-verification code. Covers both
    api.clubggnet.com/ggpass and *.ggpass.com (e.g. signin.ggpass.com/onepass)."""
    try:
        if flow.request.method != "POST":
            return
        is_api = "api.clubggnet.com" in host and path.startswith("/ggpass")
        is_ggpass = "ggpass.com" in host
        if not (is_api or is_ggpass):
            return
        reqct = flow.request.headers.get("content-type", "")
        q = _parse_body(flow.request.get_text(strict=False) or "", reqct)
        if not q:
            return
        p_val = q.get("p", "")
        # which code-like fields are present, and whether any holds a short numeric
        # value (an OTP is typically 4-6 digits -- this separates the real code
        # submit from session/token fields that reuse names like "authkey").
        matched = [k for k in CODE_FIELDS if k in q]
        code_field = next((k for k in matched if _looks_like_code(q.get(k))), "")
        # p=16 is the profile/nickname submit (handled elsewhere); never a code call.
        if p_val == "16" and not code_field:
            return
        # Nothing code-like and no obvious OTP path -> skip the noise.
        path_hint = any(w in path.lower() for w in ("auth", "otp", "verify", "cert", "confirm", "onepass"))
        if not code_field and not (matched and path_hint):
            return
        resp = flow.response.get_text(strict=False) or ""
        try:
            j = json.loads(resp)
        except Exception:
            j = {}
        result = j.get("result") if isinstance(j, dict) else None
        rcode = j.get("code", "") if isinstance(j, dict) else ""
        up = ((str(rcode) or "") + " " + resp[:300]).upper()
        ok_empty = (flow.response.status_code == 200 and result is None
                    and not rcode and resp.strip() in ("", "{}", "true"))
        if result == 0 or ok_empty:
            verdict = "accepted"
        elif "EXPIRE" in up or "TIMEOUT" in up:
            verdict = "expired"
        elif result is not None or rcode or flow.response.status_code >= 400:
            verdict = "wrong"
        else:
            verdict = "unknown"
        # discovery record (always) + verdict record (when a code field is present)
        _write({"ts": time.time(), "type": "ggpass_call", "host": host, "path": path,
                "p": p_val, "keys": sorted(q.keys())[:40], "matched": matched,
                "code_field": code_field, "status": flow.response.status_code,
                "result": result, "code": rcode, "resp": resp[:300]})
        if code_field:
            _write({"ts": time.time(), "type": "code_verify", "host": host, "path": path,
                    "p": p_val, "code_field": code_field,
                    "code_len": len(q.get(code_field, "")),
                    "status": flow.response.status_code, "result": result,
                    "code": rcode, "verdict": verdict, "raw": resp[:300]})
    except Exception as e:
        _write({"ts": time.time(), "type": "addon_error", "error": "codeverify:" + str(e)})


def _capture_session_ctx(flow, host, path):
    """Capture the session's actiontoken + the fields/content-type needed to fire
    /v1/onepass/verification-codes/send DIRECTLY (API-based resend), so the bot can
    re-trigger the email code without clicking ClubGG's webview button (which fails on
    coordinate/timing and can't be reached via CDP). The actiontoken is a session action
    token (not an OTP); it is reused across verify + send. See clubgg_bot.fire_resend_code."""
    try:
        if not ("ggpass.com" in host and "/v1/onepass/" in path):
            return
        if flow.request.method != "POST":
            return
        reqct = flow.request.headers.get("content-type", "")
        req = _parse_body(flow.request.get_text(strict=False) or "", reqct)
        token = req.get("actiontoken")
        if not token:
            return
        # Capture the request headers (minus host/content-length, which requests sets) so the
        # API-based resend can replicate what GGPass expects (origin/referer/user-agent/etc.);
        # a /send without them is rejected 403.
        req_headers = {k: v for k, v in flow.request.headers.items()
                       if k.lower() not in ("host", "content-length")}
        _write({"ts": time.time(), "type": "onepass_session", "host": host,
                "actiontoken": token, "brandid": req.get("brandid"),
                "siteid": req.get("siteid"),
                "verificationcodetype": req.get("verificationcodetype"),
                "verificationmethod": req.get("verificationmethod"),
                "email": req.get("email"),
                "content_type": reqct,
                "is_json": reqct.lower().find("json") >= 0 or (flow.request.get_text(strict=False) or "").lstrip()[:1] == "{",
                "req_headers": req_headers})
    except Exception as e:
        _write({"ts": time.time(), "type": "addon_error", "error": "sessionctx:" + str(e)})


def _capture_avatar_change(flow, host, path):
    """Read the GGPass web avatar-change verdict so the bot confirms the change pixel-free:
      PUT account.ggpass.com/v1/onepass/avatars  {"avatarId":N}  -> 204 = changed.
    Logs the avatarId ACTUALLY submitted (post-inject) and the status."""
    try:
        if "ggpass.com" not in host or "/onepass/avatars" not in path:
            return
        if flow.request.method not in ("PUT", "POST"):
            return
        body = flow.request.get_text(strict=False) or ""
        if "avatarId" not in body:
            return
        m = re.search(r'"avatarId"\s*:\s*(\d+)', body)
        avatar_id = m.group(1) if m else ""
        status = flow.response.status_code
        verdict = "accepted" if status in (200, 204) else "error"
        _write({"ts": time.time(), "type": "avatar_change", "host": host, "path": path,
                "method": flow.request.method, "avatar_id": avatar_id,
                "status": status, "verdict": verdict})
    except Exception as e:
        _write({"ts": time.time(), "type": "addon_error", "error": "avatarchange:" + str(e)})


def response(flow):
    _catalog_dump(flow, "resp")
    try:
        host = flow.request.pretty_host
        path = flow.request.path or ""
        _capture_onepass(flow, host, path)
        _capture_session_ctx(flow, host, path)
        _capture_code_verify(flow, host, path)
        _capture_avatar_change(flow, host, path)
        if "api.clubggnet.com" not in host:
            return
        # Exit country at registration time: ClubGG's /clientip tells us the country it
        # derived from the proxy IP (= the account's country). Field is "country" or
        # "clientLocation" depending on the variant; both are 2-letter codes.
        if path.startswith("/clientip"):
            resp = flow.response.get_text(strict=False) or ""
            try:
                cj = json.loads(resp)
            except Exception:
                cj = {}
            cc = str(cj.get("country") or cj.get("clientLocation") or "").strip()
            if cc:
                _write({"ts": time.time(), "type": "country", "country": cc.upper(),
                        "ip": cj.get("clientip") or cj.get("clientIp") or ""})
            return
        if not path.startswith("/ggpass"):
            return
        reqbody = flow.request.get_text(strict=False) or ""
        # Two nickname submits carry nickname=<NAME> on api.clubggnet.com/ggpass:
        #   p=16 -> the OLD in-registration Profile Settings submit (nickname+avatar), and
        #   p=4  -> the NEW post-registration "Change Nickname" screen (Me -> pencil), which
        #           the 2026-10/11 build introduced after it dropped the in-signup nickname
        #           screen. Both return the SAME verdict shape, so one reader covers both:
        #             {"result":0}                                         -> accepted
        #             {"result":-400099,"code":"NICKNAME_ALREADY_EXISTS"}  -> taken
        #   (live-captured 2026-11-30: p=4&nickname=gwbaydsj -> taken, then
        #    p=4&nickname=gwbaydsgse -> {"result":0}). Contract: clubgg-nickname-picture-change-phase.
        if "nickname=" not in reqbody:
            return
        q = parse_qs(reqbody)
        p_val = (q.get("p") or [""])[0]
        if p_val not in ("16", "4"):
            return
        nick = (q.get("nickname") or [""])[0]
        resp = flow.response.get_text(strict=False) or ""
        try:
            j = json.loads(resp)
        except Exception:
            j = {}
        result = j.get("result")
        code = j.get("code", "")
        # ClubGG returns result:-400099 for ALL nickname rejections; the `code` field is the
        # real reason. Do NOT collapse them: NICKNAME_ALREADY_EXISTS = truly taken, but
        # NICKNAME_PROHIBITED = the name is blocked by ClubGG's content/name policy (not taken).
        # The old `or result == -400099` lumped prohibited into "taken", mislabeling it to the
        # operator (live-proven 2026-12-01: 'Jasmin'/'Jasminejeffe' -> code NICKNAME_PROHIBITED).
        if result == 0:
            verdict = "accepted"
        elif code == "NICKNAME_ALREADY_EXISTS":
            verdict = "taken"
        elif code == "NICKNAME_PROHIBITED":
            verdict = "prohibited"
        elif result == -400099:
            verdict = "rejected"   # other -400099 rejection with an unrecognized code
        else:
            verdict = "error"
        _write({"ts": time.time(), "type": "nickname", "nickname": nick, "p": p_val,
                "result": result, "code": code, "verdict": verdict, "raw": resp[:200]})
    except Exception as e:
        _write({"ts": time.time(), "type": "addon_error", "error": str(e)})
