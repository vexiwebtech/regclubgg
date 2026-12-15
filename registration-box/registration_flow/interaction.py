r"""
Anchor-based interaction + self-validation + recovery for ClubGG registration.

Built on top of screen_model.py. This is the layer that TURNS detections into
reliable actions (spec sections 4, 6, 7, 8):

  * anchor-relative clicking (no fixed coordinates) -- click positions are
    computed from the live-detected template box, so they survive small window
    size/layout shifts;
  * self-validation -- after every important action, recapture and confirm the
    expected screen actually appeared;
  * recovery -- blank/loading/ambiguous/unknown are handled without restarting
    the whole registration;
  * structured, explainable logging for every decision.

It does NOT change proxy, dashboard API, email typing, OTP, or country semantics;
the existing clubgg_bot actions can be migrated onto these helpers screen by
screen. Pure geometry is unit-testable offline; live actions need ClubGG running.
"""
from __future__ import annotations

import os
import sys
import time
import json

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import clubgg_bot as bot
from screen_model import (
    RegistrationScreen, ScreenDetectionResult, detect_registration_state,
    capture_normalized, normalize_image, anchor_match, _pil_to_gray,
    is_transition_allowed, save_failure_bundle, CANON_W, CANON_H,
    CONF_ACT, CONF_REASSESS, SCREEN_HISTORY,
)

log = bot.log

import registration_verification as regverify  # Change 2: email-code accepted/wrong/resend loop

# ── live weak-state sample collection (spec: simultaneous sample collection) ──
# During a live migration run we auto-save frames for the states we still lack
# real screenshots of, plus any low-confidence/unknown frame, into a _pending
# folder for the operator to verify and move into screen_samples/<state>/.
COLLECT_SAMPLES = False
WEAK_STATES = {
    RegistrationScreen.CAPTCHA_OR_CHALLENGE,
    RegistrationScreen.EMAIL_ERROR,
    RegistrationScreen.USERNAME_UNAVAILABLE,
}
PENDING_SAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "screen_samples", "_pending")


def collect_weak_sample(result, norm):
    """Save a candidate screenshot for a weak/unknown state (never auto-labeled
    as verified -- it lands in _pending for the operator to confirm)."""
    if not COLLECT_SAMPLES or result is None or norm is None:
        return
    if not (result.state in WEAK_STATES or result.confidence < CONF_REASSESS):
        return
    label = result.state.value if result.state in WEAK_STATES else "unknown"
    out = os.path.join(PENDING_SAMPLES_DIR, label)
    os.makedirs(out, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out, f"{stamp}_conf{int(result.confidence * 100)}.png")
    try:
        norm.save(path)
        log.info(f"[SAMPLE] candidate={label} conf={result.confidence:.2f} saved={path} "
                 f"(verify, then move into screen_samples/{label}/)")
    except Exception as e:
        log.debug(f"collect_weak_sample failed: {e}")


# ── coordinate mapping (normalized 540x990 -> live window) ────────────────────
def norm_to_screen(nx, ny, region=None):
    """Map a point in the canonical 540x990 space to absolute screen coordinates
    of the live ClubGG window. `region` = (left, top, w, h); fetched live if None."""
    if region is None:
        region = bot.get_clubgg_region()
    if not region:
        return None
    left, top, w, h = region
    return (int(left + (nx / CANON_W) * w), int(top + (ny / CANON_H) * h))


def anchor_center_norm(result: ScreenDetectionResult, template_name):
    """Center of a detected anchor box, in canonical coordinates, or None."""
    a = (result.anchors or {}).get(template_name)
    if not a or not a.get("box"):
        return None
    x, y, bw, bh = a["box"]
    return (x + bw / 2.0, y + bh / 2.0)


def anchor_click_point(result: ScreenDetectionResult, template_name,
                       dx_frac=0.0, dy_frac=0.0, region=None):
    """Absolute screen point to click at a detected anchor's center, plus an
    optional offset expressed in fractions of the anchor's own width/height
    (so offsets scale with the UI). Returns (x, y) or None."""
    a = (result.anchors or {}).get(template_name)
    if not a or not a.get("box"):
        return None
    x, y, bw, bh = a["box"]
    cx = x + bw / 2.0 + dx_frac * bw
    cy = y + bh / 2.0 + dy_frac * bh
    return norm_to_screen(cx, cy, region=region)


def find_anchor_live(template_name, min_score=0.75):
    """Capture the live window (real screen pixels) and locate one template.
    Returns (score, screen_point|None)."""
    norm, _ = _fast_capture()
    if norm is None:
        return 0.0, None
    score, box = anchor_match(_pil_to_gray(norm), template_name)
    if score < min_score or box is None:
        return score, None
    x, y, bw, bh = box
    return score, norm_to_screen(x + bw / 2.0, y + bh / 2.0)


def click_anchor(template_name, min_score=0.80, dx_frac=0.0, dy_frac=0.0):
    """Detect an anchor live and click its center (+ optional fractional offset).
    Returns True on click. Logs the method + resolved location."""
    score, point = find_anchor_live(template_name, min_score=min_score)
    if point is None:
        log.warning(f"[ACTION] method=anchor control={template_name} found=False score={score:.2f}")
        return False
    if dx_frac or dy_frac:
        # recompute with offset from a fresh, higher-level result for accuracy
        norm, _ = _fast_capture()
        res = detect_registration_state(norm, use_history=False) if norm is not None else None
        if res is not None:
            p2 = anchor_click_point(res, template_name, dx_frac, dy_frac)
            if p2:
                point = p2
    x, y = point
    log.info(f"[ACTION] method=anchor control={template_name} score={score:.2f} click=({x},{y})")
    try:
        bot.focus_clubgg_window()
        bot.safe_pyautogui_click(x, y, template_name)
        return True
    except Exception as e:
        log.warning(f"[ACTION] anchor click failed control={template_name}: {e}")
        return False


# ── stable detection with reassess/retry bands (spec section 5) ───────────────
def detect_confirmed(expected=None, attempts=4, gap=0.7, use_history=True):
    """Capture + classify with the confidence bands. Recaptures on the reassess
    band; returns the first 'act'-band result (optionally matching `expected`),
    else the best result seen. Logs each attempt with timing."""
    best = None
    for i in range(1, attempts + 1):
        t0 = time.time()
        norm, meta = _fast_capture()  # real screen pixels, not stale PrintWindow
        result = detect_registration_state(norm, use_history=use_history)
        dt = time.time() - t0
        anchors_found = [n for n, a in (result.anchors or {}).items()
                         if a.get("score", 0) >= 0.75]
        log.info(
            f"[SCREEN] attempt={i} state={result.state.value} conf={result.confidence:.2f} "
            f"band={result.band()} anchors={anchors_found} alts={result.alternatives} "
            f"took={dt:.2f}s"
        )
        log.info(f"[SCREEN] evidence={','.join(result.evidence[:6])}")
        collect_weak_sample(result, norm)
        if best is None or result.confidence > best.confidence:
            best = result
        if result.band() == "act" and (expected is None or result.state in _as_set(expected)):
            return result
        # reassess / retry -> capture another frame
        time.sleep(gap)
    return best


def _as_set(states):
    if states is None:
        return None
    if isinstance(states, RegistrationScreen):
        return {states}
    return set(states)


# ── self-validation + recovery (spec sections 6, 7) ───────────────────────────
def perform_and_confirm(action_fn, expected_states, *, label,
                        retries=2, settle=1.2, recover=True):
    """Run `action_fn`, then confirm we reached one of `expected_states`. Never
    assumes success. On failure, retries the action (and recovers from
    blank/loading/unknown) up to `retries` times. Returns (ok, result)."""
    expected = _as_set(expected_states)
    for attempt in range(1, retries + 2):
        t0 = time.time()
        prev = SCREEN_HISTORY.previous
        log.info(f"[STEP] action={label} attempt={attempt} previous={getattr(prev,'value',None)}")
        try:
            action_fn()
        except Exception as e:
            log.warning(f"[STEP] action={label} raised: {e}")
        time.sleep(settle)
        result = detect_confirmed(expected=expected)
        elapsed = time.time() - t0
        reached = result is not None and result.state in expected and result.band() == "act"
        log.info(
            f"[STEP] action={label} reached={reached} "
            f"state={getattr(result,'state',None) and result.state.value} "
            f"conf={getattr(result,'confidence',0):.2f} took={elapsed:.1f}s"
        )
        if reached:
            return True, result
        if prev is not None and result is not None and not is_transition_allowed(prev, result.state):
            log.warning(f"[STATE] transition_allowed=False {prev.value} -> {result.state.value}")
        if recover:
            recovered = attempt_recovery(result, context=label)
            if recovered is not None and recovered.state in expected:
                return True, recovered
    log.warning(f"[STEP] action={label} FAILED after {retries + 1} attempts")
    if result is not None:
        save_failure_bundle(capture_normalized()[0], result, expected=expected, last_action=label)
    return False, result


def attempt_recovery(result, *, context, blank_wait=3.0, max_wait=20.0):
    """Recover from common non-terminal problems without restarting registration.
    Returns a fresh result if a stable screen was reached, else None."""
    if result is None:
        log.info(f"[RECOVERY] reason=no_capture context={context}; refocusing + waiting")
        bot.focus_clubgg_window()
        time.sleep(blank_wait)
        return detect_confirmed()
    state = result.state
    reasons = []
    if "mostly_blank" in str(result.signals.get("layout", "")) or state == RegistrationScreen.LOADING:
        reasons.append("blank_or_loading")
    if state == RegistrationScreen.UNKNOWN:
        reasons.append("unknown_or_ambiguous")
    if not reasons:
        return None
    log.info(f"[RECOVERY] reason={','.join(reasons)} context={context}; waiting for page to settle")
    waited = 0.0
    while waited < max_wait:
        time.sleep(blank_wait)
        waited += blank_wait
        res = detect_confirmed(attempts=2)
        if res is not None and res.band() == "act":
            log.info(f"[RECOVERY] recovered -> {res.state.value} after {waited:.0f}s")
            return res
    log.warning(f"[RECOVERY] not recovered within {max_wait:.0f}s (context={context})")
    return None


# ── Stage B: migrated EMAIL-ENTRY action (email_entry -> verification_code) ────
# Reuses the PROVEN pieces from clubgg_bot (char-by-char typing + OCR verify) but
# drives them through the new anchor + confirm architecture. Isolated -- it does
# not touch register_via_pyautogui; a dedicated test entrypoint exercises it live.

def _email_ocr_verified(email_addr):
    """Real-pixel OCR check of the typed email. Tri-state:
    True  -> the email is readable in the field
    False -> a frame WAS captured and the field still shows its empty placeholder
             ("Email Address") -- the text really is not there
    None  -> cannot tell (no frame / OCR did not read the field): NOT a failure."""
    norm, _ = _fast_capture()
    if norm is None:
        return None
    try:
        text = (bot.registration_screen_text(norm) or "").lower()
    except Exception:
        text = ""
    if not text:
        return None
    e = str(email_addr).lower()
    if e in text:
        return True
    parts = e.split("@")
    if len(parts) == 2 and parts[0] and parts[1] and parts[0] in text and parts[1] in text:
        return True
    if "email address" in text:
        return False
    return None


def type_email_into_field(email_addr, attempts=3):
    """Anchor-click the email input, type char-by-char (proven CEF-friendly), then
    verify via OCR on the real-pixel capture. Returns True when confirmed.
    Retries ONLY when a captured frame proves the field is still empty. When the
    capture is blind the text is accepted as typed -- on 2026-09-17 a blind
    capture made this clear + retype the email three times in front of the
    operator although the first attempt had already succeeded."""
    for attempt in range(1, attempts + 1):
        clicked = click_anchor("input_email.png", min_score=0.72)
        if not clicked:
            log.info("[ACTION] email_input anchor=miss; using calibrated focus fallback")
            try:
                bot.focus_registration_email_field()
            except Exception as e:
                log.warning(f"[ACTION] email focus fallback failed: {e}")
        time.sleep(0.3)
        # char-by-char typing (clears field first) -- the CEF surface ignores paste
        bot._type_text_into_focused_field(email_addr)
        time.sleep(0.6)
        verdict = _email_ocr_verified(email_addr)
        if verdict is True:
            log.info(f"[STEP] email typed and OCR-verified: {email_addr} (attempt {attempt})")
            return True
        if verdict is None:
            log.info(f"[STEP] email typed; OCR cannot verify (capture blind) -- accepting attempt {attempt} "
                     "without retyping; the Next transition is the real check")
            return False
        log.warning(f"[STEP] field still shows the empty placeholder (attempt {attempt}/{attempts}); retyping")
    log.warning("[STEP] email field still empty after all attempts; continuing to submit check")
    return False


# GGPass email-page layout, MEASURED on the real-pixel normalized (540x990) frame
# (Next button pink band 0.55-0.61 -> center 0.579; email field ~0.46). The page
# is recognized by its stable headings, so this geometry is reliable and robust
# to the btn_next template's state changes.
GGPASS_FORM_NX = 0.50
GGPASS_EMAIL_FIELD_NY = 0.46
GGPASS_EMAIL_NEXT_NY = 0.579


# GGPass runs an INVISIBLE reCAPTCHA on the email step. Clicking Next too fast (before
# it initializes / with no human interaction) yields "Invalid recaptcha". So we settle on
# the email screen (with small mouse movement) before typing, and again before Next.
# 8s (was 20): live runs 2026-09-10..17 still hit one "invalid recaptcha" and passed
# on the 2nd Next regardless of a 20s wait, so the extra 12s bought nothing. A flagged
# IP is handled by rotation (see run_full_registration_test), not by waiting longer.
# Override with EMAIL_RECAPTCHA_SETTLE_SECONDS.
EMAIL_RECAPTCHA_SETTLE = int(os.getenv("EMAIL_RECAPTCHA_SETTLE_SECONDS", "8"))
EMAIL_PRE_NEXT_WAIT = 5       # seconds AFTER typing, BEFORE clicking Next


def _human_mouse_settle(seconds):
    """Wait `seconds` while making small, human-like mouse movements over the ClubGG
    email form (NO clicks) so the invisible reCAPTCHA sees interaction and initializes a
    valid token. Falls back to a plain sleep if the mouse can't move."""
    import pyautogui
    try:
        region = bot.get_clubgg_region()
    except Exception:
        region = None
    pts = ((0.42, 0.36), (0.55, 0.46), (0.50, 0.50), (0.46, 0.40), (0.58, 0.55), (0.50, 0.46))
    t0 = time.time()
    i = 0
    while time.time() - t0 < seconds:
        if region:
            L, T, W, H = region
            nx, ny = pts[i % len(pts)]
            try:
                pyautogui.moveTo(int(L + nx * W), int(T + ny * H), duration=0.35)
            except Exception:
                pass
        i += 1
        time.sleep(1.3)


def submit_email_to_code(max_next_clicks=6, blind_mode=False):
    """Click the GGPass email Next button using real-pixel page GEOMETRY (the
    btn_next template is unreliable on the live page and its state changes), then
    confirm verification_code on the SAME real-pixel path. Handles invisible
    reCAPTCHA by re-clicking Next. NO legacy detector / stale-capture fallback.

    blind_mode: capture is unavailable (headless throttle) but navigation already
    traffic-confirmed we are on the email webview. Click Next by geometry (twice, to
    ride through the common single invalid-reCAPTCHA retry) and return a tentative
    verification_code -- the OTP ARRIVAL at the next stage is the real confirmation,
    so we never need pixels here."""
    import numpy as np
    recheck = None
    recaptcha_hits = 0
    if blind_mode:
        import types
        region = bot.get_clubgg_region()
        point = norm_to_screen(GGPASS_FORM_NX * CANON_W, GGPASS_EMAIL_NEXT_NY * CANON_H, region=region)
        for i in range(2):
            if point:
                try:
                    bot.focus_clubgg_window()
                    bot.safe_pyautogui_click(point[0], point[1], "btn_next_blind")
                    log.info(f"[EMAIL][BLIND] Next click {i+1}/2 at {point} by geometry; "
                             "OTP arrival will confirm (no pixels)")
                except Exception as e:
                    log.warning(f"[EMAIL][BLIND] Next click failed: {e}")
            time.sleep(8)  # let reCAPTCHA token settle + code send between clicks
        log.info("[EMAIL][BLIND] Next clicked; returning tentative verification_code "
                 "(confirmed downstream by a fresh OTP)")
        return True, types.SimpleNamespace(
            state=RegistrationScreen.VERIFICATION_CODE, confidence=0.0,
            by_traffic=True, anchors={}, evidence=["blind:next_clicked"])
    for click_i in range(1, max_next_clicks + 1):
        norm, meta = _fast_capture()
        region = (meta or {}).get("region") or bot.get_clubgg_region()
        tscore = 0.0
        if norm is not None:
            try:
                tscore = float(anchor_match(_pil_to_gray(norm), "btn_next.png")[0])
            except Exception:
                tscore = 0.0
        point = norm_to_screen(GGPASS_FORM_NX * CANON_W, GGPASS_EMAIL_NEXT_NY * CANON_H, region=region)
        log.info(f"[EMAIL] next_button_roi=(x~{GGPASS_FORM_NX}, y~{GGPASS_EMAIL_NEXT_NY}) "
                 f"next_candidate score={tscore:.2f} next_click={point}")
        if point is None:
            log.warning("[EMAIL] no ClubGG region; cannot click Next")
            return False, recheck
        x, y = point
        log.info(f"[ACTION] method=real_pixel_geometry control=btn_next score={tscore:.2f} "
                 f"click=({x},{y}) (attempt {click_i}/{max_next_clicks})")
        try:
            bot.focus_clubgg_window()
            bot.safe_pyautogui_click(x, y, "btn_next")
        except Exception as e:
            log.warning(f"[ACTION] Next click failed: {e}")

        # Confirm the transition on the real-pixel path only (never the legacy detector).
        t0 = time.time()
        before_small = (meta or {}).get("_small")
        while time.time() - t0 < 14:
            time.sleep(1.5)
            n2, m2 = _fast_capture()
            small = (m2 or {}).get("_small")
            fdiff = 0.0
            if small is not None and before_small is not None:
                fdiff = float(np.mean(np.abs(small - before_small)))
            r = detect_registration_state(n2, use_history=False)
            recheck = r
            log.info(f"[TRANSITION] after_next elapsed={time.time()-t0:.1f}s "
                     f"state={r.state.value} conf={r.confidence:.2f} framediff={fdiff:.1f}")
            if r.state == RegistrationScreen.VERIFICATION_CODE:
                log.info(f"[SCREEN] verification_code confidence={r.confidence:.2f}")
                return True, r
            if r.state == RegistrationScreen.EMAIL_ALREADY_REGISTERED:
                # The email already has a GGPass account -> Next advanced to "You already have an
                # account". Re-clicking/rotating the IP cannot help; stop now with this state so the
                # caller reports an accurate "use a different email" reason (not a reCAPTCHA guess).
                log.warning(f"[TRANSITION] email_already_registered (conf={r.confidence:.2f}) -> "
                            "email is already in use; stopping (needs a different email)")
                return False, r
            if r.state in (RegistrationScreen.CAPTCHA_OR_CHALLENGE, RegistrationScreen.EMAIL_ERROR):
                log.warning(f"[TRANSITION] {r.state.value} after Next -> re-clicking Next")
                break
            if r.state == RegistrationScreen.EMAIL_ENTRY and time.time() - t0 >= 5:
                log.info("[TRANSITION] still email_entry after Next -> re-clicking (likely reCAPTCHA)")
                break
        # FAIL-FAST: GGPass's invisible reCAPTCHA shows "Invalid recaptcha" for a flagged
        # proxy IP. Detect it via OCR; if it recurs on a 2nd attempt, STOP (don't hammer
        # Next 6x, which wastes ~90s and worsens the IP score). A cleaner proxy is the fix.
        rc_norm, _rcm = _fast_capture()
        rc_txt = ""
        if rc_norm is not None:
            try:
                rc_txt = bot.normalize_screen_text(bot.run_windows_ocr_on_pil_image(rc_norm) or "")
            except Exception:
                rc_txt = ""
        if "recaptcha" in rc_txt:
            recaptcha_hits += 1
            log.warning(f"[EMAIL] 'invalid recaptcha' detected on the email screen (hit {recaptcha_hits}/2)")
            if recaptcha_hits >= 2:
                log.error("[EMAIL] repeated invalid-recaptcha -> GGPass reCAPTCHA is blocking THIS PROXY IP. "
                          "Failing fast (not hammering Next). Fix: use a cleaner residential proxy IP.")
                return False, recheck
    log.warning(f"[TRANSITION] verification_code not reached after {max_next_clicks} Next clicks "
                f"(last={getattr(recheck, 'state', None)})")
    return False, recheck


def run_email_entry_step(email_addr, confirmed=None):
    """Full migrated email step. Starts from an already-confirmed email_entry when
    provided (from the transition monitor), and uses the SAME real-pixel capture
    path for its own confirmation. Returns (ok, result)."""
    from_confirmed = confirmed is not None and getattr(confirmed, "state", None) == RegistrationScreen.EMAIL_ENTRY
    log.info("[EMAIL] starting from confirmed email_entry" if from_confirmed
             else "[EMAIL] confirming email_entry (no prior confirmation passed)")
    # Re-read on the SAME real-pixel path, and log HWND/rect so we can see both
    # paths are looking at the same physical screen.
    norm, meta = _fast_capture()
    res = detect_registration_state(norm, use_history=False) if norm is not None else None
    log.info(f"[EMAIL] capture_source=screen_region hwnd={(meta or {}).get('hwnd')} "
             f"rect={(meta or {}).get('region')} dims={(meta or {}).get('dims')}")
    log.info(f"[EMAIL] detected_state={getattr(res, 'state', None) and res.state.value} "
             f"conf={getattr(res, 'confidence', 0):.2f}")
    if res is None or res.state != RegistrationScreen.EMAIL_ENTRY:
        # A couple more real-pixel confirmations before giving up.
        res = detect_confirmed(expected={RegistrationScreen.EMAIL_ENTRY}, attempts=4)
    if res is None or res.state != RegistrationScreen.EMAIL_ENTRY:
        # Capture-independent path: if navigation already proved via the GGPass traffic
        # burst that the email webview loaded, do NOT abort on blind pixels -- type the
        # email by locked geometry (same principle the rest of the flow uses).
        if getattr(confirmed, "by_traffic", False):
            log.warning("[EMAIL] capture blind but GGPass webview load was traffic-confirmed; "
                        "proceeding to type email by locked geometry (capture-independent)")
            blind_mode = True
        else:
            log.warning(f"[STEP] not on email_entry (got {getattr(res, 'state', None)}); aborting email step")
            return False, res
    else:
        blind_mode = False
        anchors = [n for n, a in (res.anchors or {}).items() if a.get("score", 0) >= 0.75]
        log.info(f"[SCREEN] email_entry confidence={res.confidence:.2f} anchors={anchors}")
    log.info(f"[EMAIL] email_field_roi=(x~{GGPASS_FORM_NX}, y~{GGPASS_EMAIL_FIELD_NY}) "
             f"next_button_roi=(x~{GGPASS_FORM_NX}, y~{GGPASS_EMAIL_NEXT_NY})")
    # Let the invisible reCAPTCHA initialize on the freshly-loaded email page (clicking
    # too fast -> 'Invalid recaptcha'); settle with human-like mouse movement BEFORE typing.
    log.info(f"[EMAIL] settling {EMAIL_RECAPTCHA_SETTLE}s on the email screen for reCAPTCHA (human-like mouse)...")
    _human_mouse_settle(EMAIL_RECAPTCHA_SETTLE)
    type_email_into_field(email_addr)
    # Give the reCAPTCHA a moment to produce a valid token AFTER the email is entered,
    # before clicking Next.
    log.info(f"[EMAIL] waiting {EMAIL_PRE_NEXT_WAIT}s after typing before Next (reCAPTCHA token)...")
    _human_mouse_settle(EMAIL_PRE_NEXT_WAIT)
    return submit_email_to_code(blind_mode=blind_mode)


# Unity PlayerPrefs values (HKCU\Software\NSUS Limited\ClubGG, each suffixed with
# "_h<hash>") that make ClubGG auto-login as the LAST registered account on launch.
# Seen 2026-09-10: the run after a successful registration booted straight into the
# lobby ("create club") and had to stop. Clearing the CEF cache does not touch these.
CLUBGG_AUTOLOGIN_PREF_PREFIXES = (
    "Password_Auto", "LoginType", "UserID", "recent_user_id", "GGPass_RecentState",
    "MainPanel_idx", "PREFS_KEY_UNION_NO", "PREFS_KEY_CLUB_NO",
)
CLUBGG_PLAYERPREFS_KEY = r"Software\NSUS Limited\ClubGG"


def reset_clubgg_login_state():
    """Delete the auto-login PlayerPrefs so the next launch starts logged OUT at
    the welcome screen. ClubGG must not be running (it rewrites prefs on exit).
    Returns the list of value names removed."""
    import winreg
    removed = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, CLUBGG_PLAYERPREFS_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
            names = []
            i = 0
            while True:
                try:
                    names.append(winreg.EnumValue(k, i)[0]); i += 1
                except OSError:
                    break
            for name in names:
                if any(name.startswith(p) for p in CLUBGG_AUTOLOGIN_PREF_PREFIXES):
                    try:
                        winreg.DeleteValue(k, name); removed.append(name)
                    except OSError as e:
                        log.warning(f"[SESSION] could not delete pref {name}: {e}")
    except FileNotFoundError:
        log.info("[SESSION] no ClubGG PlayerPrefs key; nothing to reset")
    except Exception as e:
        log.warning(f"[SESSION] PlayerPrefs reset failed: {e}")
    log.info(f"[SESSION] auto-login prefs removed: {removed if removed else 'none present'}")
    return removed


def reset_cef_session():
    """Clear ClubGG's CEF (Vuplex) browser cache + cookies AND the native auto-login
    PlayerPrefs so a FRESH registration starts at the welcome screen instead of
    resuming the previous account. Returns True if a cache was cleared."""
    import shutil
    bot.kill_clubgg()
    time.sleep(1.0)  # let ClubGG finish flushing PlayerPrefs before we delete them
    reset_clubgg_login_state()
    cache = os.path.join(os.environ.get("USERPROFILE", ""), "AppData", "LocalLow",
                         "NSUS Limited", "ClubGG", "Vuplex.WebView", "chromium-cache")
    if os.path.isdir(cache):
        try:
            shutil.rmtree(cache, ignore_errors=True)
            still = os.path.isdir(cache)
            log.info(f"[SESSION] cleared CEF cache ({'partial' if still else 'ok'}): {cache}")
            return not still
        except Exception as e:
            log.warning(f"[SESSION] could not clear CEF cache {cache}: {e}")
            return False
    log.info(f"[SESSION] no CEF cache found at {cache}")
    return False


def _save_test_frame(norm, tag):
    if norm is None:
        return None
    try:
        out = getattr(bot, "DEBUG_SCREENS_DIR", os.path.join(ROOT_DIR, "debug_screens"))
        os.makedirs(out, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(out, f"test_email_{tag}_{stamp}.png")
        norm.save(path)
        return path
    except Exception:
        return None


def _read_wininet_proxy():
    """Return (ProxyEnable, ProxyServer) from the live WinINET registry."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            def rd(n):
                try:
                    return winreg.QueryValueEx(k, n)[0]
                except FileNotFoundError:
                    return None
            return rd("ProxyEnable"), rd("ProxyServer")
    except Exception:
        return None, None


def _frame_diff(a, b):
    """Mean absolute grayscale pixel difference between two normalized frames."""
    if a is None or b is None:
        return 0.0
    try:
        import numpy as np
        aa = np.asarray(a.convert("L"), dtype=np.int16)
        bb = np.asarray(b.convert("L"), dtype=np.int16)
        return float(np.mean(np.abs(aa - bb)))
    except Exception:
        return 0.0


def _fast_capture():
    """Region SCREENSHOT of the live ClubGG window (real screen pixels). Unlike a
    PrintWindow/ImageGrab of the HWND -- which can return a STALE composited frame
    for GPU/Unity/CEF surfaces (the cause of pixeldiff=0.0 while the UI visibly
    changed) -- a screen-region grab reflects what is actually displayed.
    Reacquires the window each call so moves/recreation are handled. Returns
    (normalized_image_or_None, meta)."""
    meta = {"method": "screen_region"}
    region = None
    try:
        wins = bot.get_clubgg_windows()
        if wins:
            w = wins[0]
            meta["hwnd"] = getattr(w, "_hWnd", None) or getattr(w, "hWnd", None)
            meta["title"] = str(getattr(w, "title", ""))
        region = bot.get_clubgg_region()
    except Exception as e:
        meta["error"] = str(e)
    meta["region"] = region
    raw = None
    # A region grab is only ClubGG's pixels if ClubGG actually owns those pixels.
    # The console/wrong-window heuristics below cannot recognise an arbitrary
    # occluder (a blank Notepad on top was accepted as a ClubGG frame), so check
    # deterministically: WindowFromPoint at five spots of the rect must all root
    # to the ClubGG hwnd. 0 (no window / suppressed session) is left to the grab.
    occluder = ""
    if region and meta.get("hwnd"):
        x, y, w, h = region
        for fx, fy in ((0.5, 0.5), (0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
            _, root, cls = _window_root_at_point(x + w * fx, y + h * fy)
            if root and root != int(meta["hwnd"]):
                occluder = cls or str(root)
                break
    if occluder:
        meta["error"] = f"region_occluded_by:{occluder}"
        meta["occluder"] = occluder
    elif region:
        try:
            import pyautogui
            raw = pyautogui.screenshot(region=region)
        except Exception as e:
            meta["error"] = f"screen_region_grab_failed: {e}"
            raw = None
        # The region grab captures whatever is visually ON TOP at ClubGG's rect --
        # if the PowerShell console / another window overlaps it, we get THAT, not
        # ClubGG (that produced 'unknown 0.30' with the console's log text). Reject
        # it and fall back to the by-handle window capture.
        if raw is not None:
            try:
                if bot.screenshot_looks_like_console(raw) or bot.screenshot_looks_like_wrong_window(raw):
                    meta["error"] = f"{meta.get('error', '')}; region_captured_wrong_window"
                    raw = None
            except Exception:
                pass
    if raw is None:
        # Fallback 1: PrintWindow(PW_RENDERFULLCONTENT) of ClubGG's OWN surface.
        # Occlusion-proof (a window on top cannot corrupt it) and it was the one
        # method that still returned a real frame when the GDI screen grab threw
        # 'screen grab failed' (RDP display suppressed). Returns None on a black
        # surface, so a CEF screen it cannot render simply falls through. May be
        # stale mid-animation, which is why the live region grab stays primary.
        try:
            raw = bot.capture_clubgg_printwindow(meta.get("hwnd"))
            if raw is not None:
                meta["method"] = "print_window"
        except Exception as e:
            meta["error"] = f"{meta.get('error', '')}; printwindow_failed: {e}"
    if raw is None:
        # Fallback 2: legacy by-handle capture (ImageGrab window grab + guarded
        # region retries that minimize consoles). Slow; last resort.
        try:
            raw = bot.capture_clubgg_window_image()
            if raw is not None:
                meta["method"] = "print_window_fallback"
        except Exception as e:
            meta["error"] = f"{meta.get('error', '')}; legacy_capture_failed: {e}"
    if raw is None:
        meta["method"] = "none"
        return None, meta
    meta["dims"] = raw.size
    norm = normalize_image(raw)
    try:
        import numpy as np
        meta["_small"] = np.asarray(norm.convert("L").resize((32, 32)), dtype=np.int16)
    except Exception:
        meta["_small"] = None
    return norm, meta


def _capture_clubgg_verified(label="capture"):
    """Occlusion-proof capture for RESUME/attach flows (verification/passkey/
    password screens are static, so PrintWindow is accurate). Re-acquires the HWND
    every call, logs the live foreground window + ClubGG window facts, forces ClubGG
    to the true foreground, then captures the window's OWN surface via PrintWindow
    (a terminal on top cannot corrupt it). Only classifies a frame verified to be
    ClubGG. Returns (normalized_image_or_None, meta) with meta['capture_source'] in
    {'print_window_full','screen_region','none'} plus diagnostics."""
    meta = {"capture_source": "none"}
    hwnd = bot.get_clubgg_window_handle()
    fg_hwnd, fg_title = bot.get_foreground_window_info()
    diag = bot.get_window_diagnostics(hwnd)
    meta.update({
        "hwnd": hwnd,
        "foreground_hwnd": fg_hwnd,
        "foreground_title": fg_title,
        "clubgg_title": diag.get("title"),
        "rect": diag.get("rect"),
        "region": diag.get("rect"),
        "visible": diag.get("visible"),
        "minimized": diag.get("minimized"),
        "is_foreground": diag.get("is_foreground"),
    })
    log.info(f"[CAPTURE] {label}: foreground_hwnd={fg_hwnd} foreground_title={fg_title!r}")
    log.info(f"[CAPTURE] {label}: clubgg_hwnd={hwnd} rect={diag.get('rect')} "
             f"visible={diag.get('visible')} minimized={diag.get('minimized')} "
             f"is_foreground={diag.get('is_foreground')}")
    if not hwnd:
        log.warning(f"[CAPTURE] {label}: no ClubGG window handle")
        return None, meta

    fg_ok, _ = bot.force_clubgg_foreground()
    fg_hwnd2, fg_title2 = bot.get_foreground_window_info()
    meta["foreground_after_raise_hwnd"] = fg_hwnd2
    meta["foreground_after_raise_ok"] = bool(fg_ok)
    log.info(f"[CAPTURE] {label}: after raise foreground_hwnd={fg_hwnd2} "
             f"title={fg_title2!r} clubgg_is_foreground={fg_ok}")

    # 1) PRIMARY: PrintWindow full-content -- occlusion-proof, correct for the
    #    static resume screens. Captures ClubGG's own surface regardless of z-order.
    raw = None
    try:
        raw = bot.capture_clubgg_printwindow(hwnd)
    except Exception as e:
        meta["error"] = f"printwindow_exc: {e}"
    if raw is not None:
        bad_console = bad_wrong = False
        try:
            bad_console = bot.screenshot_looks_like_console(raw)
            bad_wrong = bot.screenshot_looks_like_wrong_window(raw)
        except Exception:
            pass
        if bad_console or bad_wrong:
            log.warning(f"[CAPTURE] {label}: PrintWindow frame failed content check "
                        f"(console={bad_console} wrong={bad_wrong}); discarding")
            raw = None
        else:
            meta["capture_source"] = "print_window_full"

    # 2) FALLBACK: region screenshot -- ONLY if ClubGG is verified foreground, so a
    #    terminal cannot be sitting on top of the rect.
    if raw is None and fg_ok:
        region = None
        try:
            region = bot.get_clubgg_region()
            if region:
                import pyautogui
                cand = pyautogui.screenshot(region=region)
                if cand is not None and not bot.screenshot_looks_like_console(cand) \
                        and not bot.screenshot_looks_like_wrong_window(cand):
                    raw = cand
                    meta["capture_source"] = "screen_region"
                else:
                    log.warning(f"[CAPTURE] {label}: region screenshot rejected "
                                "(console/wrong-window)")
        except Exception as e:
            meta["error"] = f"{meta.get('error','')}; region_exc: {e}"

    if raw is None:
        meta["capture_source"] = "none"
        log.warning(f"[CAPTURE] {label}: no valid ClubGG frame obtained "
                    f"(source=none, foreground_ok={fg_ok})")
        return None, meta

    meta["dims"] = raw.size
    norm = normalize_image(raw)
    try:
        import numpy as np
        meta["_small"] = np.asarray(norm.convert("L").resize((32, 32)), dtype=np.int16)
    except Exception:
        meta["_small"] = None
    return norm, meta


def click_join_once():
    """Locate Join on the (stable) welcome screen and click it once."""
    pe, ps = _read_wininet_proxy()
    log.info(f"[PROXY] WinINET before Join: ProxyEnable={pe} ProxyServer={ps}")
    score, point = find_anchor_live("btn_join.png", min_score=0.75)
    if point:
        x, y = point
        log.info(f"[ACTION] Join clicked T=0 score={score:.2f} click=({x},{y})")
        try:
            bot.focus_clubgg_window()
            bot.safe_pyautogui_click(x, y, "btn_join")
        except Exception as e:
            log.warning(f"[ACTION] Join click failed: {e}")
    else:
        log.info(f"[ACTION] Join anchor miss (score={score:.2f}); using calibrated Join image")
        try:
            bot.find_and_click_image("btn_join.png", timeout=6, confidence=0.62)
            log.info("[ACTION] Join clicked T=0 (image fallback)")
        except Exception as e:
            log.warning(f"[ACTION] Join image fallback failed: {e}")
    return score, point


def wait_for_email_after_join(max_seconds=75, before_small=None):
    """Monitor WELCOME->EMAIL after one Join. FAST region-screenshot capture every
    ~1s (frame-diff, cheap) + HEAVY classification only every ~4s or on a real
    frame change. Keeps going (proxy stays ON) until email_entry or timeout, using
    true monotonic elapsed time. Returns (ok, result)."""
    import numpy as np
    t0 = time.time()
    log.info("[TRANSITION] waiting_for_email_after_join")
    last_small = before_small
    last_heavy = -99.0
    last_state = None
    saved = set()
    while time.time() - t0 < max_seconds:
        elapsed = time.time() - t0
        norm, meta = _fast_capture()
        small = meta.get("_small")
        fdiff = 0.0
        if small is not None and last_small is not None:
            fdiff = float(np.mean(np.abs(small - last_small)))
        changed = fdiff > 3.0
        log.info(f"[CAPTURE] elapsed={elapsed:.1f}s hwnd={meta.get('hwnd')} "
                 f"title={meta.get('title')!r} rect={meta.get('region')} "
                 f"dims={meta.get('dims')} framediff={fdiff:.1f}")
        if norm is not None and (changed or elapsed - last_heavy >= 4.0):
            last_heavy = elapsed
            r = detect_registration_state(norm, use_history=False)
            last_state = r.state
            log.info(f"[TRANSITION] elapsed={elapsed:.1f}s state={r.state.value} "
                     f"conf={r.confidence:.2f} ev={r.evidence[:3]}")
            tag = f"afterjoin_{int(round(elapsed))}s"
            if tag not in saved:
                _save_test_frame(norm, tag)
                saved.add(tag)
            if r.state == RegistrationScreen.EMAIL_ENTRY:
                log.info(f"[TEST] reached email_entry after {elapsed:.1f}s")
                log.info("[TRANSITION] email_entry confirmed")
                log.info("[TRANSITION] capture_source=screen_region")
                log.info(f"[TRANSITION] hwnd={meta.get('hwnd')} rect={meta.get('region')} "
                         f"dims={meta.get('dims')}")
                return True, r
        if small is not None:
            last_small = small
        time.sleep(1.0)
    log.warning(f"[TRANSITION] email_entry NOT reached within {max_seconds}s "
                f"(last={last_state and last_state.value}); proxy kept ON the whole time")
    return False, None


# Locked geometry for the welcome-screen Join button (normalized to the ClubGG
# window). Pinned from a capture-confirmed run: click (959,732) in a 418x780 window
# at (751,126) -> nx=0.498, ny=0.777. Used to click Join BLIND when capture can't
# see the welcome screen (headless render throttle); the advance is then confirmed
# by the GGPass webview traffic burst rather than by pixels.
WELCOME_JOIN_NXNY = (0.50, 0.78)
# A CONNECT to any of these hosts proves the GGPass signup/email webview actually
# loaded -- the pixel-free "we advanced off welcome" signal.
GGPASS_WEBVIEW_HOST_MARKERS = ("ggpass.com", "good-game-service.com", "geetest")


def _ggpass_webview_loaded_since(mark):
    """True if the forwarder saw a GGPass/captcha CONNECT since `mark` -- pixel-free
    proof the signup/email webview loaded (immune to the headless render throttle).
    Returns (loaded, hit_hosts)."""
    try:
        ev = bot.forwarder_events_since(mark)
    except Exception:
        return False, []
    hits = [h for (_t, h) in ev if h and any(m in h for m in GGPASS_WEBVIEW_HOST_MARKERS)]
    return (len(hits) > 0), hits


def navigate_to_email_entry(max_seconds=180, max_joins=3, on_before_join=None):
    """From whatever ClubGG shows at launch, reach email_entry using detection and
    valid per-state actions ONLY (no blind clicks). Waits out the transitional
    startup/update-check splash (LOADING/UNKNOWN) for up to max_seconds, clicks
    Join on welcome, and stops SAFELY on a genuine unexpected concrete screen.
    `on_before_join` (if given) is called ONCE at welcome, just before the first
    Join click -- used to enable the system proxy after the update check but
    before the GGPass webview loads. Returns (ready: bool, result)."""
    start = time.time()
    joins = 0
    last = None
    before_join_done = False
    # Blind-navigation fallback state: when capture can't SEE welcome, click Join by
    # locked geometry after a settle window and confirm the advance via the GGPass
    # traffic burst (capture-independent). Re-click periodically until confirmed.
    blind_join_mark = None
    last_blind_join = 0.0
    BLIND_JOIN_AFTER = float(os.getenv("WELCOME_BLIND_JOIN_AFTER", "22"))
    BLIND_JOIN_RECLICK = float(os.getenv("WELCOME_BLIND_JOIN_RECLICK", "15"))
    while time.time() - start < max_seconds:
        remaining = int(max_seconds - (time.time() - start))
        # Capture-independent success: if a blind Join already fired and the GGPass
        # webview traffic burst has appeared, we advanced off welcome -- proceed.
        if blind_join_mark is not None:
            loaded, hits = _ggpass_webview_loaded_since(blind_join_mark)
            if loaded:
                import types
                log.info(f"[NAV] GGPass webview load CONFIRMED by traffic ({sorted(set(hits))[:5]}); "
                         "treating as email_entry (capture-independent, no pixels needed)")
                return True, types.SimpleNamespace(
                    state=RegistrationScreen.EMAIL_ENTRY, confidence=0.0,
                    evidence=["traffic:ggpass_webview"], anchors={}, by_traffic=True)
        result = detect_confirmed(attempts=2, gap=0.8)
        last = result
        state = getattr(result, "state", RegistrationScreen.UNKNOWN)
        if state == RegistrationScreen.EMAIL_ENTRY:
            log.info(f"[TEST] reached email_entry (conf={result.confidence:.2f})")
            return True, result
        if state == RegistrationScreen.WELCOME:
            if not before_join_done and on_before_join is not None:
                # Enable the proxy at welcome, BEFORE Join. Log timing + verify it.
                log.info("[SESSION] proxy enable requested (at welcome, before Join)")
                try:
                    on_before_join()
                except Exception as e:
                    log.warning(f"[TEST] on_before_join hook failed: {e}")
                pe, ps = _read_wininet_proxy()
                log.info(f"[SESSION] proxy enable completed: ProxyEnable={pe} ProxyServer={ps}")
                before_join_done = True

            log.info(f"[SCREEN] welcome confidence={result.confidence:.2f}; performing ONE Join then monitoring transition")
            before_norm, before_meta = _fast_capture()
            _save_test_frame(before_norm, "before_join")
            click_join_once()
            # Monitor for up to 75s (proxy stays ON) -- do NOT re-click Join.
            ok, reached = wait_for_email_after_join(
                max_seconds=75, before_small=(before_meta or {}).get("_small"))
            if ok and reached is not None:
                return True, reached
            log.warning("[TRANSITION] one Join did not reach email_entry within 75s; stopping for diagnosis. "
                        "Inspect before_join / afterjoin_*s frames in debug_screens.")
            return False, reached
        if state in (RegistrationScreen.LOADING, RegistrationScreen.UNKNOWN):
            # Capture is blind/transitional. Instead of waiting forever to SEE welcome
            # (which stalls headless), once the startup/update-check splash has had time
            # to finish, click Join by LOCKED GEOMETRY and confirm the advance via the
            # GGPass traffic burst. Re-click periodically in case the first click landed
            # on the splash (not yet welcome). Proxy must be ON before the webview loads.
            elapsed_s = time.time() - start
            if elapsed_s >= BLIND_JOIN_AFTER and (time.time() - last_blind_join) >= BLIND_JOIN_RECLICK:
                if not before_join_done and on_before_join is not None:
                    log.info("[SESSION] proxy enable requested (blind welcome, before geometry-Join)")
                    try:
                        on_before_join()
                    except Exception as e:
                        log.warning(f"[NAV] on_before_join hook failed: {e}")
                    before_join_done = True
                if blind_join_mark is None:
                    blind_join_mark = bot.forwarder_mark()
                try:
                    reg = bot.get_clubgg_region()
                    sx, sy = norm_to_screen(WELCOME_JOIN_NXNY[0], WELCOME_JOIN_NXNY[1], reg)
                    log.warning(f"[NAV] welcome capture BLIND -> clicking Join by locked geometry "
                                f"nx={WELCOME_JOIN_NXNY} -> screen=({sx},{sy}); confirming via GGPass traffic")
                    bot.focus_clubgg_window()
                    bot.safe_pyautogui_click(sx, sy, "btn_join_geom")
                except Exception as e:
                    log.warning(f"[NAV] geometry Join click failed: {e}")
                last_blind_join = time.time()
            log.info(f"[TEST] transitional state={state.value} conf={result.confidence:.2f}; "
                     f"waiting ({remaining}s left; blind_join={'armed' if blind_join_mark else 'pending'})")
            time.sleep(3.0)
            continue
        # Any other concrete screen is a genuine unexpected start for the email test.
        path = _save_test_frame(capture_normalized()[0], f"unexpected_{state.value}")
        log.warning(f"[TEST] unexpected starting state: {state.value} (conf={result.confidence:.2f}); "
                    "cannot navigate to email safely")
        log.warning(f"[TEST] evidence={','.join(result.evidence[:6])} alternatives={result.alternatives}")
        log.warning(f"[TEST] screenshot={path}")
        return False, result
    log.warning(f"[TEST] did not reach email_entry within {max_seconds}s (last={getattr(last,'state',None)})")
    return False, last


def run_email_migration_test(animator_id=None, reset_session=True):
    """Live, isolated test of the migrated email step. Optionally resets the CEF
    session for a clean start, launches ClubGG on the real proxy, NAVIGATES to
    email_entry via detection, runs the migrated email action, and confirms the
    verification_code transition. Collects weak-state samples throughout. Stops
    after the email transition (does not enter the code)."""
    global COLLECT_SAMPLES
    COLLECT_SAMPLES = True
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    log.info("[TEST] email migration: loading a pending animator for a real email")
    animator, source = bot.load_diagnostic_animator(animator_id)
    email_addr = animator.get("email")
    log.info(f"[TEST] animator={animator.get('id')} email={email_addr} source={source}")
    if not email_addr:
        log.error("[TEST] no email on the loaded animator; aborting")
        return {"success": False, "error": "no_email"}

    try:
        if reset_session:
            log.info("[TEST] resetting CEF session so registration starts at welcome (not a resumed session)")
            reset_cef_session()

        # System proxy from the very first byte (default). With it DEFERRED, ClubGG's
        # Unity startup -- update check AND its country lookup -- ran DIRECT from the
        # server's own IP, so every account came out as the server's country (Poland)
        # even though the proxy exit was correct (2026-09-10: exit=MY, direct=PL).
        # Set CLUBGG_PROXY_AT_START=0 to restore the deferred behaviour if startup
        # ever hangs through a slow residential proxy again.
        proxy_at_start = os.getenv("CLUBGG_PROXY_AT_START", "1") == "1"
        log.info("[TEST] launching ClubGG with system proxy "
                 + ("ENABLED FROM START (country lookup must exit via the proxy)" if proxy_at_start
                    else "DEFERRED (CLUBGG_PROXY_AT_START=0; update check runs direct)"))
        if not bot.launch_clubgg_with_cdp(animator, set_system_proxy=proxy_at_start):
            return {"success": False, "error": "launch_failed"}
        # HARD GUARD (client requirement: never run a direct connection when a proxy
        # is assigned). If the animator carries a proxy but it did NOT wire up into the
        # local forwarder endpoint, ClubGG would route DIRECT from the server IP (wrong
        # country + unproxied). Abort immediately instead of silently running direct.
        if bot.get_proxy_server(animator) and not getattr(bot, "LAST_WEBVIEW_PROXY_ENDPOINT", None):
            log.error("[TEST] assigned proxy did NOT wire up (no local forwarder endpoint); REFUSING to run "
                      "DIRECT. Aborting before consuming anything. Check the animator's proxy credentials "
                      "and that ACTIVE_PROXY_PROVIDER is not locked to a different provider.")
            _pip = "?"
            try:
                _pc = bot.parse_proxy_config(bot.get_proxy_server(animator))
                _pip = (_pc or {}).get("host") or "?"
            except Exception:
                pass
            bot.mark_needs_attention(
                animator.get("id"),
                f"Assigned proxy did not wire up (IP {_pip}); worker refused to run DIRECT. "
                "Check proxy credentials/format for this animator.")
            try:
                bot.kill_clubgg(); bot.restore_system_proxy()
            except Exception:
                pass
            return {"success": False, "error": "proxy_not_wired", "stage": "launch"}
        settle = getattr(bot, "CLUBGG_STARTUP_SETTLE_SECONDS", 15)
        log.info(f"[TEST] ClubGG launched; waiting {settle}s for it to render")
        time.sleep(settle)
        # Make sure ClubGG is on the PRIMARY (capturable VDD) display, not the old
        # blind Basic adapter it may remember a position on. Unity screens only
        # capture on the GPU-backed virtual display headless.
        try:
            bot.move_clubgg_to_primary_display()
        except Exception:
            pass

        # --- startup diagnostics: record the ACTUAL initial state + frame ---
        init_norm, _ = capture_normalized()
        init = detect_registration_state(init_norm, use_history=False)
        init_path = _save_test_frame(init_norm, f"initial_{init.state.value}")
        anchors = [n for n, a in (init.anchors or {}).items() if a.get("score", 0) >= 0.75]
        log.info("[TEST] ClubGG launched")
        log.info(f"[SCREEN] initial_state={init.state.value}")
        log.info(f"[SCREEN] confidence={init.confidence:.2f}")
        log.info(f"[SCREEN] anchors={anchors}")
        log.info(f"[SCREEN] alternatives={init.alternatives} evidence={','.join(init.evidence[:6])}")
        log.info("[TEST] expected_start_state=email_entry")
        log.info(f"[TEST] initial frame saved: {init_path}")

        # --- navigate to email_entry; enable the proxy at welcome (after the
        #     update check, before the GGPass webview loads) ---
        def _enable_proxy_at_welcome():
            ep = getattr(bot, "LAST_WEBVIEW_PROXY_ENDPOINT", None)
            if ep and getattr(bot, "CLUBGG_USE_SYSTEM_PROXY", True):
                bot.enable_system_proxy_for_clubgg(ep)
                log.info(f"[SESSION] system proxy enabled at welcome (before GGPass webview): {ep}")
            else:
                log.info("[SESSION] no forwarder endpoint to enable (running unproxied)")

        ready, nav_result = navigate_to_email_entry(on_before_join=_enable_proxy_at_welcome)
        if not ready:
            final = getattr(nav_result, "state", None)
            log.warning(f"[TEST] stopping: not on email_entry (state={final and final.value}). "
                        "If this is a resumed session, the CEF reset should have started fresh; "
                        "if it persists, inspect the saved initial frame.")
            return {"success": False, "reason": "wrong_start_state",
                    "state": final and final.value}

        # Timestamp the OTP request just before the email step (its Next click is
        # what triggers GGPass to send the code). --test-otp requires a code newer
        # than this, so an old dashboard code is never accepted.
        from datetime import datetime, timezone
        otp_requested_at = datetime.now(timezone.utc).isoformat()
        log.info(f"[TEST] otp_requested_at={otp_requested_at}")

        # --- run the migrated email action (starting from the confirmed state) ---
        ok, result = run_email_entry_step(email_addr, confirmed=nav_result)
        final = getattr(result, "state", None)
        log.info(f"[RESULT] email_migration ok={ok} final_state={final and final.value} "
                 f"conf={getattr(result, 'confidence', 0):.2f}")
        if not ok and result is not None:
            save_failure_bundle(capture_normalized()[0], result, last_action="email_migration_test")
        if ok and final == RegistrationScreen.VERIFICATION_CODE:
            # Checkpoint so --test-otp can resume this exact session/animator + know
            # which OTP-request this registration corresponds to.
            write_checkpoint("verification_code", animator.get("id"), email_addr,
                             otp_requested_at=otp_requested_at)
            log.info("[TEST] STOP - leaving ClubGG open at verification_code")
        return {"success": bool(ok), "final_state": final and final.value}
    finally:
        COLLECT_SAMPLES = False


# ── checkpoint/resume (lightweight; the SCREEN is always re-detected) ──────────
CHECKPOINT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".test_checkpoint.json")


def write_checkpoint(stage, animator_id=None, email=None, otp_requested_at=None):
    """Record which stage a live session is EXPECTED to be at (+ which animator's
    OTP to fetch, + when this registration's OTP was requested). Never trusted
    alone -- the screen is always re-detected before acting."""
    prev = read_checkpoint()
    if otp_requested_at is None:
        otp_requested_at = prev.get("otp_requested_at")  # preserve across stages
    data = {"stage": stage, "animator_id": animator_id, "email": email,
            "otp_requested_at": otp_requested_at,
            "ts": time.strftime("%Y%m%d_%H%M%S")}
    try:
        with open(CHECKPOINT_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
        log.info(f"[TEST] checkpoint={stage} (animator={animator_id})")
    except Exception as e:
        log.warning(f"[TEST] checkpoint write failed: {e}")


def read_checkpoint():
    try:
        with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


# ── Stage: OTP (verification_code -> password_setup) ──────────────────────────
# GGPass geometry measured on the real-pixel normalized (540x990) frame.
# PowerShell takes foreground when --test-otp is launched, so ClubGG must be
# refocused and the first OTP box clicked (focus is NOT guaranteed). There is
# still NO Verify click -- the last (4th) digit auto-submits.
# MEASURED on the LIVE real-pixel verification frame (NOT temp/03_code, which was
# a differently-scaled capture): 4 boxes at y~0.66, first box x~0.23; Verify ~0.79.
OTP_FIRST_BOX = (0.23, 0.66)         # first of 4 code boxes (live real-pixel geometry)
OTP_ROW_Y = 0.66
# MEASURED on the LIVE passkey frame: button row at y~0.767; left "Use password"
# center x~0.27, right red "Next" x~0.73. (temp/04 was mis-scaled at y~0.48, which
# clicked ~290px above the buttons and never transitioned.)
PASSKEY_USE_PASSWORD = (0.27, 0.77)  # "Use password" (LEFT); NEVER the red "Next"


def _geom_point(nxny, region):
    return norm_to_screen(nxny[0] * CANON_W, nxny[1] * CANON_H, region=region)


# ── Change 2 callbacks: code entry / screen-advance / resend for the verification loop ──
# (registration_verification.run_verification drives these; all pixel/geometry stays here.)
def _type_otp_code(code, click_first_box=True):
    """Type the OTP digits (auto-submits on the last digit). On the FIRST attempt the
    first box is already focused when the screen arrives, so the caller passes
    click_first_box=False to type straight in (a re-click can disturb that focus); later
    re-entries pass True to refocus the first box before typing."""
    import pyautogui
    bot.force_clubgg_foreground()
    region = bot.get_clubgg_region()
    box_pt = None
    if click_first_box:
        box_pt = _geom_point(OTP_FIRST_BOX, region)
        if box_pt:
            try:
                _h, root, _c = _window_root_at_point(*box_pt)
                hwnd = bot.get_clubgg_window_handle()
                log.info(f"[OTP] first_box click={box_pt} lands_on_clubgg={root == (hwnd and int(hwnd))}")
            except Exception:
                pass
            bot.safe_pyautogui_click(box_pt[0], box_pt[1], "otp_first_box")
            time.sleep(0.4)
    else:
        log.info("[OTP] first box already focused (first attempt) -> typing without re-click")
    # Re-assert ClubGG foreground IMMEDIATELY before typing. Keystrokes go to whatever window
    # is focused, and an external window (e.g. an operator's RDP VS Code/terminal) can steal
    # focus in the gap after the first-box click -> the code lands in the WRONG window and no
    # /verification-codes/verify ever fires (observed 2026-11-25 on fdsdf's post-resend code
    # #2: typed, but zero verify, run timed out). Raise again, verify it won, and if the field
    # was focused by click, re-click it to restore caret after the raise.
    try:
        fg = bot.force_clubgg_foreground()
        fg_ok = fg[0] if isinstance(fg, tuple) else bool(fg)
    except Exception:
        fg_ok = False
    if not fg_ok and box_pt:
        bot.safe_pyautogui_click(box_pt[0], box_pt[1], "otp_first_box_refocus")
        time.sleep(0.3)
        try:
            fg = bot.force_clubgg_foreground()
            fg_ok = fg[0] if isinstance(fg, tuple) else bool(fg)
        except Exception:
            pass
    if not fg_ok:
        log.warning("[OTP] ClubGG is NOT foreground right before typing -- keystrokes may land in "
                    "another window (close/avoid focusing other windows on the console during code entry)")
    else:
        log.info("[OTP] pre-type clubgg_is_foreground=True")
    for d in str(code):
        # Re-grab foreground before EVERY digit. An external window (an operator's RDP VS Code /
        # terminal) can steal focus MID-typing even after the pre-type check passed, so the rest
        # of the code lands in the wrong window and no verify ever fires (jkhgy att2 "8307" went
        # into VS Code, 2026-11-25). Re-raising ClubGG before each keystroke makes a single focus
        # steal cost at most one misplaced digit instead of the whole code.
        try:
            bot.force_clubgg_foreground()
        except Exception:
            pass
        pyautogui.typewrite(d)
        time.sleep(0.2)
    log.info("[OTP] code typed (auto-submits on the last digit; no Verify click)")
    return True


def _code_screen_advanced():
    """True once ClubGG has moved PAST the verification_code screen (passkey/password/
    complete/profile/home). Confirms an accepted code even if the MITM verify-200 packet
    was missed, so a valid code never stalls the loop."""
    try:
        norm, _m = _capture_clubgg_verified(label="regverify_advance")
        if norm is None:
            return False
        r = detect_registration_state(norm)
        st = getattr(r, "state", None)
        names = ("PASSKEY_PROMPT", "PASSWORD_SETUP", "COMPLETE_SIGNUP",
                 "PROFILE_SETTINGS", "PROFILE_SETUP", "HOME", "PROMO", "LOBBY")
        advanced = {getattr(RegistrationScreen, n) for n in names if hasattr(RegistrationScreen, n)}
        return st in advanced
    except Exception:
        return False


def _click_registration_resend():
    """Click ClubGG's in-app 'Resend code' control on the verification screen so ClubGG
    itself fires /verification-codes/send with its own authenticated webview session (the
    direct API POST is rejected 403 -- the actiontoken is bound to that session). Returns
    True once a click was dispatched onto the ClubGG surface (the caller confirms the real
    send via MITM, so a click that misses is caught there, not here).

    Targeting, most reliable first:
      1) IMAGE DETECTION -- template-match the blue 'Resend Code' link on the live capture
         (btn_resend.png template) and click its centre. Self-locating, immune to layout shifts,
         used whenever the CEF surface is actually capturable (foreground on the console).
      2) COORDINATE fallback -- REG_RESEND_COORD env ("xfrac,yfrac"), else the measured
         default. Used when the capture is blind (CEF GPU-overlay hole). Re-measure the
         default from a current-build verify frame; the Aug coord lands above the link."""
    bot.force_clubgg_foreground()
    # 1) image detection (self-locating; only fires when the link is actually visible)
    try:
        if click_anchor("btn_resend.png", min_score=0.70):
            log.info("[OTP] clicked in-app resend via image detection (btn_resend.png)")
            return True
        log.info("[OTP] btn_resend.png template not located (missing/blind capture); using coord")
    except Exception as e:
        log.warning(f"[OTP] resend image detection errored ({e}); using coord")
    # 2) coordinate fallback
    spec = os.getenv("REG_RESEND_COORD", "").strip() or "0.700,0.881"
    try:
        xf, yf = [float(x) for x in spec.split(",")[:2]]
    except Exception:
        log.warning(f"[OTP] REG_RESEND_COORD malformed: {spec!r}; using default 0.700,0.881")
        xf, yf = 0.700, 0.881
    region = bot.get_clubgg_region()
    pt = _geom_point((xf, yf), region)
    if not pt:
        return False
    bot.safe_pyautogui_click(pt[0], pt[1], "registration_resend")
    log.info(f"[OTP] clicked in-app resend at frac=({xf},{yf})")
    return True


def _resend_via_click(animator):
    """Resend by clicking ClubGG's own in-app button, then CONFIRM the send via MITM.

    ClubGG fires /verification-codes/send from its authenticated webview (no 403), so this
    is the working resend path. We mark the time, click the button (image detection -> coord),
    then poll the decrypted MITM capture for a /send 200 (= a real new code). Returns the
    {ok, code_sent, onepass_id, error} shape run_verification/service_resend expect, with
    code_sent=True ONLY when a /send 200 was actually observed after the click."""
    since = time.time()
    try:
        clicked = _click_registration_resend()
    except Exception as e:
        return {"ok": False, "code_sent": False, "error": f"click_error:{e}"}
    if not clicked:
        return {"ok": False, "code_sent": False, "error": "resend_button_not_found"}
    deadline = time.time() + 18
    while time.time() < deadline:
        try:
            v = bot.read_registration_verification_state(since, want={"code_sent"})
        except Exception:
            v = {}
        if v.get("state") == "code_sent":
            log.info("[OTP] resend confirmed: ClubGG fired /send 200 after the click")
            return {"ok": True, "code_sent": True, "onepass_id": v.get("onepass_id")}
        time.sleep(2)
    log.warning("[OTP] resend click dispatched but no /send 200 seen in 18s (missed the link?)")
    return {"ok": False, "code_sent": False, "error": "no_send_after_click"}


def _wait_for_password_setup(max_seconds=70):
    """After OTP submit, monitor real-pixel transition to password_setup, clicking
    'Use password' if the passkey prompt appears. Stops safely on error screens."""
    t0 = time.time()
    clicked_use_password = False
    last = None
    saved = set()
    log.info("[TRANSITION] waiting_for_password_setup")
    while time.time() - t0 < max_seconds:
        elapsed = time.time() - t0
        norm, meta = _capture_clubgg_verified(label=f"after_otp_{int(round(elapsed))}s")
        r = detect_registration_state(norm, use_history=False)
        last = r
        method = (meta or {}).get("capture_source")
        cap = "ok" if norm is not None else "FAILED(None)"
        log.info(f"[TRANSITION] after_otp elapsed={elapsed:.1f}s state={r.state.value} "
                 f"conf={r.confidence:.2f} capture={cap}/{method} region={(meta or {}).get('region')} "
                 f"evidence={','.join(r.evidence[:3])}")
        # Save transition frames so the post-OTP screen is always inspectable.
        bucket = int(round(elapsed))
        if norm is not None and bucket in (1, 3, 5, 8, 12, 20, 30, 45, 60) and bucket not in saved:
            _save_test_frame(norm, f"after_otp_{bucket}s")
            saved.add(bucket)
        if r.state == RegistrationScreen.PASSWORD_SETUP:
            log.info(f"[SCREEN] password_setup confidence={r.confidence:.2f}")
            return True, r
        if r.state == RegistrationScreen.PASSKEY_PROMPT and not clicked_use_password:
            region = (meta or {}).get("region") or bot.get_clubgg_region()
            pt = _geom_point(PASSKEY_USE_PASSWORD, region)
            log.info(f"[OTP] use_password_geometry={PASSKEY_USE_PASSWORD} window_rect={region}")
            before_pk = norm  # current passkey frame
            _save_test_frame(before_pk, "before_use_password")
            log.info(f"[ACTION] method=real_pixel_geometry control=use_password click={pt}")
            try:
                # Click must land on ClubGG -> force it truly foreground first.
                fg_ok, _ = bot.force_clubgg_foreground()
                log.info(f"[ACTION] pre-click clubgg_is_foreground={fg_ok}")
                if pt:
                    bot.safe_pyautogui_click(pt[0], pt[1], "use_password")
            except Exception as e:
                log.warning(f"[ACTION] use_password click failed: {e}")
            clicked_use_password = True
            time.sleep(1.2)
            after_pk, _m = _capture_clubgg_verified(label="after_use_password")
            _save_test_frame(after_pk, "after_use_password")
            diff = _frame_diff(before_pk, after_pk)
            log.info(f"[OTP] use_password framediff_after_click={diff:.1f} "
                     f"({'screen changed' if diff > 3.0 else 'NO visible change -> click may not be delivered'})")
            continue
        if r.state in (RegistrationScreen.CAPTCHA_OR_CHALLENGE, RegistrationScreen.EMAIL_ERROR,
                       RegistrationScreen.USERNAME_UNAVAILABLE):
            log.warning(f"[TRANSITION] unexpected {r.state.value} after OTP; stopping (ClubGG left open)")
            _save_test_frame(norm, f"otp_after_{r.state.value}")
            return False, r
        # Still on the code screen after a grace period -> the last digit did NOT
        # auto-advance. Do NOT click Verify -- capture, report, and stop safely.
        if r.state == RegistrationScreen.VERIFICATION_CODE and time.time() - t0 >= 8:
            log.warning("[TRANSITION] still verification_code after OTP; no auto-advance. "
                        "Not clicking Verify -- stopping for inspection (ClubGG left open)")
            _save_test_frame(norm, "otp_no_transition")
            return False, r
        time.sleep(1.5)
    return False, last


def _find_field(payload, names, _depth=0):
    """Recursively find the first present value for any of `names` in a dashboard
    response (top-level or nested task/animator/data/record)."""
    if not isinstance(payload, dict) or _depth > 4:
        return None
    for n in names:
        if n in payload and payload[n] not in (None, ""):
            return payload[n]
    for k in ("task", "animator", "data", "record", "code"):
        v = payload.get(k)
        if isinstance(v, dict):
            found = _find_field(v, names, _depth + 1)
            if found is not None:
                return found
    return None


def diagnose_otp_source(animator, ckpt):
    """Log which dashboard record the OTP comes from, scoped to the CURRENT
    animator -- never the actual code. Verifies the record's animator matches."""
    aid = animator.get("id")
    log.info(f"[OTP] checkpoint_animator={ckpt.get('animator_id')}")
    log.info(f"[OTP] checkpoint_email={ckpt.get('email')}")
    log.info(f"[OTP] loaded_animator={aid} loaded_email={animator.get('email')}")
    if ckpt.get("animator_id") and aid and str(ckpt.get("animator_id")) != str(aid):
        log.warning(f"[OTP] loaded animator {aid} != checkpoint animator {ckpt.get('animator_id')}")
    for action, params in (("get-code", {"animator_id": aid}), ("get-task", {"id": aid})):
        try:
            r = bot.api_get(action, params, retries=1, timeout=8)
        except Exception as e:
            log.warning(f"[OTP] code_source={action} query_error={e}")
            continue
        has_code = bool(bot.extract_dashboard_code(r))
        ts = bot.extract_dashboard_code_timestamp(r)
        rec_aid = _find_field(r, ("animator_id", "animatorId", "task_id", "id"))
        status = _find_field(r, ("status", "code_status", "verification_status", "state"))
        age = None
        if ts is not None:
            try:
                from datetime import datetime, timezone
                t = ts if getattr(ts, "tzinfo", None) else ts.replace(tzinfo=timezone.utc)
                age = round((datetime.now(timezone.utc) - t).total_seconds(), 1)
            except Exception:
                age = None
        log.info(f"[OTP] code_source={action} success={r.get('success')} has_code={has_code} "
                 f"code_record_animator={rec_aid} code_age={age}s code_status={status}")


# A current OTP should be recent, and generated AFTER this registration's request.
FRESH_OTP_MAX_AGE = 300   # seconds
OTP_CLOCK_SKEW = 120      # tolerance for local/server clock diff + record timing


def _get_fresh_otp(animator, otp_requested_at, timeout=180):
    """Poll the dashboard for a code that belongs to this animator AND was
    generated after this registration's otp_requested_at AND is fresh. Never
    returns a stale code. Returns the code string, or None on timeout."""
    from datetime import datetime, timezone, timedelta
    aid = animator.get("id")
    start = time.time()
    announced_wait = False
    while time.time() - start < timeout:
        try:
            code, ts = bot.get_current_dashboard_code(aid)
        except Exception as e:
            log.debug(f"[OTP] get_current_dashboard_code error: {e}")
            code, ts = None, None
        if code and ts is not None:
            ts_aware = ts if getattr(ts, "tzinfo", None) else ts.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            age = (now - ts_aware).total_seconds()
            after_request = (otp_requested_at is None
                             or ts_aware >= otp_requested_at - timedelta(seconds=OTP_CLOCK_SKEW))
            fresh = after_request and (age <= FRESH_OTP_MAX_AGE)
            log.info(f"[OTP] candidate_age={age:.0f}s candidate_fresh={fresh}")
            if fresh:
                log.info(f"[OTP] fresh_code_received length={len(str(code).strip())}")
                return str(code).strip()
        else:
            log.info("[OTP] candidate_age=None candidate_fresh=False (no code record yet)")
        if not announced_wait:
            log.info("[OTP] waiting_for_fresh_code...")
            announced_wait = True
        time.sleep(3)
    log.warning(f"[OTP] no fresh verification code within {timeout}s")
    return None


def _enter_otp(animator, ckpt, meta):
    """Fetch the fresh OTP, focus the first box (verified), type the digits. Runs
    only when starting at verification_code. Returns (entered, stop_result)."""
    import numpy as np
    import pyautogui
    from datetime import datetime, timezone
    diagnose_otp_source(animator, ckpt)
    otp_req = None
    if ckpt.get("otp_requested_at"):
        try:
            otp_req = datetime.fromisoformat(ckpt["otp_requested_at"])
            if otp_req.tzinfo is None:
                otp_req = otp_req.replace(tzinfo=timezone.utc)
        except Exception:
            otp_req = None
    log.info(f"[OTP] otp_requested_at={ckpt.get('otp_requested_at')}")
    if otp_req is None:
        log.warning("[OTP] no otp_requested_at in checkpoint; re-run --test-email so a fresh "
                    "code can be scoped to this registration. Stopping (ClubGG left open)")
        return False, {"success": False, "reason": "no_otp_requested_at"}
    code = _get_fresh_otp(animator, otp_req, timeout=int(os.getenv("OTP_WAIT_SECONDS", "360")))
    if not code:
        log.warning("[OTP] no fresh verification code for this registration; NOT typing anything. "
                    "Stopping safely (ClubGG left open)")
        return False, {"success": False, "reason": "no_fresh_code"}

    region = (meta or {}).get("region") or bot.get_clubgg_region()
    box_pt = _geom_point(OTP_FIRST_BOX, region)
    roi = (0.10, OTP_ROW_Y - 0.05, 0.90, OTP_ROW_Y + 0.05)  # the 4-box row
    log.info(f"[OTP] field_roi={roi} click={box_pt} window_rect={region}")

    def _box_sig():
        n, _m = _fast_capture()
        if n is None:
            return None
        ww, hh = n.size
        crop = n.crop((int(roi[0]*ww), int(roi[1]*hh), int(roi[2]*ww), int(roi[3]*hh)))
        return np.asarray(crop.convert("L").resize((48, 12)), dtype=np.int16)

    focused = False
    after = None
    for attempt in range(1, 4):
        before = _box_sig()
        log.info(f"[ACTION] method=real_pixel_geometry control=otp_input click={box_pt} (attempt {attempt})")
        try:
            bot.focus_clubgg_window()
            if box_pt:
                bot.safe_pyautogui_click(box_pt[0], box_pt[1], "otp_first_box")
        except Exception as e:
            log.warning(f"[OTP] first-box click failed: {e}")
        time.sleep(0.5)
        after = _box_sig()
        diff = float(np.mean(np.abs(before - after))) if (before is not None and after is not None) else -1.0
        log.info(f"[OTP] focus_before={'captured' if before is not None else 'None'} "
                 f"focus_after={'captured' if after is not None else 'None'} field_diff={diff:.1f}")
        if diff >= 2.0:
            focused = True
            log.info("[OTP] first box focused (visual change confirmed)")
            break
        log.warning(f"[OTP] no visible focus change (attempt {attempt}); retrying box click")
    if not focused:
        log.warning("[OTP] could not confirm OTP field focus; NOT typing. Saving frame + stopping (ClubGG open)")
        _save_test_frame(_fast_capture()[0], "otp_focus_unconfirmed")
        return False, {"success": False, "reason": "otp_focus_unconfirmed"}

    log.info("[OTP] typing_started")
    log.info(f"[STEP] typing {len(code)}-digit OTP directly into focused field")
    for d in code:
        pyautogui.typewrite(d)
        time.sleep(0.2)
    log.info("[STEP] OTP entered")
    log.info("[OTP] typing_finished")

    time.sleep(0.4)
    typed_sig = _box_sig()
    typed_diff = (float(np.mean(np.abs(after - typed_sig)))
                  if (after is not None and typed_sig is not None) else -1.0)
    delivered = typed_diff >= 3.0
    log.info(f"[OTP] input_delivery field_diff_after_typing={typed_diff:.1f} digits_rendered={delivered} "
             f"({'keystrokes reached CEF' if delivered else 'little/no change -> keystrokes may NOT have reached the CEF field'})")
    _save_test_frame(_fast_capture()[0], "otp_after_typing")
    return True, None


def run_otp_migration_test(animator_id=None):
    """Attach to the ALREADY-OPEN ClubGG session (no launch/reset/proxy change).
    RESUMES from verification_code OR passkey_prompt OR password_setup: enters the
    fresh OTP only if on verification_code, then drives passkey -> password_setup.
    Leaves ClubGG open. Never launches a fresh registration."""
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    ckpt = read_checkpoint()
    animator_id = animator_id or ckpt.get("animator_id")
    log.info(f"[OTP] attaching to existing ClubGG session (checkpoint stage={ckpt.get('stage')} animator={animator_id})")

    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[OTP] no running ClubGG window; run --test-email first and leave it open")
        return {"success": False, "error": "no_clubgg_window"}

    # 1) load the animator for THIS session (needed for OTP + proxy)
    animator = bot.fetch_animator(animator_id) if animator_id else None
    if not animator:
        try:
            animator, _src = bot.load_diagnostic_animator(animator_id)
        except Exception:
            animator = None
    if not animator:
        log.error("[OTP] could not load the animator to fetch the verification code")
        return {"success": False, "error": "no_animator"}
    email_addr = animator.get("email")

    # 2) Re-establish the proxy so the OPEN GGPass session's OTP-verify traffic goes
    #    out the SAME residential IP as registration (--test-email restored it on
    #    exit; MarsProxies session tokens are sticky so the exit IP is unchanged).
    try:
        raw_proxy = bot.get_proxy_server(animator)
        if raw_proxy and getattr(bot, "USE_DASHBOARD_PROXY", True):
            bot.prepare_proxy_for_webview(raw_proxy)  # (re)start forwarder + set endpoint
            ep = getattr(bot, "LAST_WEBVIEW_PROXY_ENDPOINT", None)
            if ep and getattr(bot, "CLUBGG_USE_SYSTEM_PROXY", True):
                bot.enable_system_proxy_for_clubgg(ep)
                log.info(f"[OTP] re-enabled system proxy for the open session: {ep}")
    except Exception as e:
        log.warning(f"[OTP] proxy re-establish failed (continuing): {e}")

    # 3) RAISE ClubGG to the true foreground (do NOT minimize the terminal -- the
    #    operator keeps ClubGG and the console side-by-side to watch). Raising ClubGG
    #    puts it above the console so clicks/capture target ClubGG without hiding the
    #    terminal. Keep ClubGG un-occluded (side-by-side) so its rect is capturable.
    log.info("[OTP] forcing ClubGG to the true foreground (terminal stays visible)")
    try:
        fg_ok, fg_hwnd = bot.force_clubgg_foreground()
        log.info(f"[OTP] ClubGG foreground raise ok={fg_ok} hwnd={fg_hwnd}")
    except Exception as e:
        log.warning(f"[OTP] foreground raise failed: {e}")

    # 4) Detect the current real-pixel state and RESUME from it. Accept
    #    verification_code / passkey_prompt / password_setup. Capture ClubGG's own
    #    surface (PrintWindow, occlusion-proof) and re-acquire the HWND every attempt.
    ATTACH_STATES = (RegistrationScreen.VERIFICATION_CODE,
                     RegistrationScreen.PASSKEY_PROMPT,
                     RegistrationScreen.PASSWORD_SETUP)
    norm = meta = res = None
    for attempt in (1, 2, 3):
        norm, meta = _capture_clubgg_verified(label=f"otp_attempt{attempt}")
        res = detect_registration_state(norm, use_history=False) if norm is not None else None
        state = getattr(res, "state", None)
        log.info(f"[OTP] foreground_hwnd={(meta or {}).get('foreground_hwnd')} "
                 f"capture_source={(meta or {}).get('capture_source')} "
                 f"clubgg_hwnd={(meta or {}).get('hwnd')} rect={(meta or {}).get('rect')} "
                 f"visible={(meta or {}).get('visible')} minimized={(meta or {}).get('minimized')} "
                 f"dims={(meta or {}).get('dims')}")
        log.info(f"[OTP] current_state={state and state.value} "
                 f"conf={getattr(res, 'confidence', 0):.2f} (attempt {attempt})")
        if state in ATTACH_STATES:
            break
        # Save the exact frame/diagnostics that failed so we can inspect real pixels.
        if norm is not None:
            _save_test_frame(norm, f"otp_attach_fail{attempt}_{state and state.value}")
        bot.force_clubgg_foreground()
        time.sleep(1.0)
    _save_test_frame(norm, f"otp_attach_{getattr(res, 'state', None) and res.state.value}")
    state = getattr(res, "state", None)
    if state not in ATTACH_STATES:
        log.warning(f"[OTP] unexpected current state={state and state.value}")
        log.warning("[OTP] expected one of: verification_code / passkey_prompt / password_setup "
                    "(not bypassing; checkpoint is only a hint)")
        _save_test_frame(norm, f"otp_unexpected_{state and state.value}")
        return {"success": False, "reason": "wrong_state", "state": state and state.value}

    # Already at password_setup -> nothing to do.
    if state == RegistrationScreen.PASSWORD_SETUP:
        log.info("[OTP] already at password_setup; nothing to enter")
        write_checkpoint("password_setup", animator.get("id"), email_addr)
        log.info("[TEST] reached password_setup")
        log.info("[TEST] STOP - leaving ClubGG open")
        return {"success": True, "final_state": "password_setup"}

    if state == RegistrationScreen.VERIFICATION_CODE:
        log.info("[OTP] verification_code confirmed")
        _save_test_frame(norm, "otp_verification_code")
        entered, stop_result = _enter_otp(animator, ckpt, meta)
        if not entered:
            return stop_result
    else:  # PASSKEY_PROMPT -- OTP already entered in a prior run; skip OTP entry.
        log.info("[OTP] resuming at passkey_prompt (OTP already entered previously); skipping OTP entry")
        _save_test_frame(norm, "otp_passkey_resume")

    # Drive passkey -> password_setup (clicks Use password if on passkey). Never
    # clicks Verify. Stops safely if it does not advance.
    ok, final = _wait_for_password_setup()
    if ok:
        final_norm, _ = _fast_capture()
        try:
            samp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "screen_samples", "password_setup", "password_setup_live.png")
            if final_norm is not None:
                final_norm.save(samp)
                log.info(f"[TEST] saved real password_setup regression sample: {samp}")
        except Exception:
            pass
        write_checkpoint("password_setup", animator.get("id"), email_addr)
        log.info("[TEST] reached password_setup")
        log.info("[TEST] checkpoint=password_setup")
        log.info("[TEST] STOP - leaving ClubGG open")
        return {"success": True, "final_state": "password_setup"}
    log.warning(f"[OTP] did not reach password_setup (last={getattr(final, 'state', None) and final.state.value}); "
                "ClubGG left open")
    return {"success": False, "final_state": getattr(final, "state", None) and final.state.value}


def _window_root_at_point(x, y):
    """Return (hwnd_at_point, root_hwnd, class_name) for the window under a screen
    point -- lets us verify a click will land on ClubGG WITHOUT any screenshot."""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        h = int(u.WindowFromPoint(wintypes.POINT(int(x), int(y))) or 0)
        if not h:
            return 0, 0, ""
        root = int(u.GetAncestor(h, 2) or 0)  # GA_ROOT
        buf = ctypes.create_unicode_buffer(200)
        u.GetClassNameW(h, buf, 200)
        return h, root, buf.value
    except Exception:
        return 0, 0, ""


def run_passkey_click_experiment(animator_id=None):
    """CONTROLLED EXPERIMENT: separate ACTION DELIVERY from SCREEN CAPTURE.

    Question answered: can the automation still deliver a click to the GPU-rendered
    ClubGG surface even when it cannot capture that surface?

    Steps (per operator spec):
      1. Attach to the already-open ClubGG window (no launch/reset).
      2. Force ClubGG to the true foreground (proven AttachThreadInput method).
      3. Do NOT require a successful screenshot/classification before acting.
      4. Treat the checkpoint stage (passkey_prompt) as the known state.
      5. Deliver EXACTLY ONE geometry click on the verified LEFT 'Use password'
         position (0.27, 0.77) -- NEVER the red/right 'Next'.
      6. Log HWND, foreground HWND, window rect, and the exact click coordinate,
         plus WindowFromPoint at that coordinate (proves the click target).
      7. Wait for the transition; attempt capture AFTERWARD as a SEPARATE diagnostic
         that does NOT gate success.
      8. Leave ClubGG open.
    Success is established by the operator visibly seeing Passkey -> Password Setup,
    NOT by the classifier."""
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()

    ckpt = read_checkpoint()
    animator_id = animator_id or ckpt.get("animator_id")
    log.info("[PKC] === passkey Use-password CLICK-DELIVERY experiment ===")
    log.info(f"[PKC] checkpoint stage={ckpt.get('stage')} (HINT only) animator={animator_id}")
    log.info("[PKC] operator asserts the visible ClubGG screen is passkey_prompt; "
             "capture is NOT required before this click")

    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[PKC] no running ClubGG window; leave ClubGG open and retry")
        return {"success": False, "error": "no_clubgg_window"}

    # 1) Raise ClubGG to the TRUE foreground (proven method). Do NOT minimize the
    #    terminal -- the operator keeps both windows visible side-by-side. Raising
    #    ClubGG above the console is enough for the click to land on ClubGG.
    fg_ok, fg_hwnd = bot.force_clubgg_foreground()
    time.sleep(0.8)

    hwnd = bot.get_clubgg_window_handle()
    diag = bot.get_window_diagnostics(hwnd)
    fg_now, fg_title = bot.get_foreground_window_info()
    region = bot.get_clubgg_region()
    log.info(f"[PKC] clubgg_hwnd={hwnd} rect={diag.get('rect')} visible={diag.get('visible')} "
             f"minimized={diag.get('minimized')}")
    log.info(f"[PKC] foreground_hwnd={fg_now} foreground_title={fg_title!r} "
             f"clubgg_is_foreground={fg_now == (hwnd and int(hwnd))} raise_ok={fg_ok}")

    if not region:
        log.error("[PKC] could not get ClubGG region; aborting")
        return {"success": False, "error": "no_region"}

    # 2) Compute the ONE click coordinate from the VERIFIED left-button geometry.
    pt = _geom_point(PASSKEY_USE_PASSWORD, region)
    if not pt:
        log.error("[PKC] could not compute click point; aborting")
        return {"success": False, "error": "no_point"}
    cx, cy = pt
    # 3) Prove the click TARGET without any screenshot: which window owns that pixel?
    at_hwnd, at_root, at_cls = _window_root_at_point(cx, cy)
    lands_on_clubgg = (hwnd is not None and at_root == int(hwnd))
    log.info(f"[PKC] geometry={PASSKEY_USE_PASSWORD} -> click=({cx},{cy})")
    log.info(f"[PKC] WindowFromPoint(click): hwnd={at_hwnd} root={at_root} class={at_cls!r} "
             f"-> lands_on_clubgg={lands_on_clubgg}")
    # Safety: the red 'Next' sits near x~0.73 of the window; our target is x~0.27.
    left_frac = (cx - region[0]) / max(1, region[2])
    log.info(f"[PKC] click x-fraction within window={left_frac:.2f} "
             f"(LEFT 'Use password' ~0.27; red 'Next' ~0.73 -- must be LEFT)")
    if left_frac > 0.5:
        log.error("[PKC] REFUSING: computed click is on the RIGHT half (near red Next). Aborting.")
        return {"success": False, "error": "would_click_right"}

    # Diagnostic-only BEFORE capture (never gates the experiment).
    before_norm, before_meta = _capture_clubgg_verified(label="pkc_before")
    log.info(f"[PKC] before-click capture (diagnostic only): source={(before_meta or {}).get('capture_source')} "
             f"dims={(before_meta or {}).get('dims')}")
    if before_norm is not None:
        _save_test_frame(before_norm, "pkc_before_click")

    # 4) Deliver EXACTLY ONE click.
    log.info(f"[ACTION] method=real_pixel_geometry control=use_password click=({cx},{cy}) [SINGLE CLICK]")
    delivered = False
    try:
        delivered = bot.safe_pyautogui_click(cx, cy, "use_password_experiment")
    except Exception as e:
        log.warning(f"[PKC] click raised: {e}")
    log.info(f"[PKC] click_delivered={delivered}")

    # 5) Wait for the transition. Attempt capture AFTERWARD purely as diagnostics --
    #    the operator confirms Passkey -> Password Setup visually; the classifier does
    #    not gate this experiment.
    log.info("[PKC] waiting ~18s for the visible transition (watch the ClubGG window)")
    post_states = []
    t0 = time.time()
    while time.time() - t0 < 18:
        time.sleep(3.0)
        elapsed = time.time() - t0
        norm, meta = _capture_clubgg_verified(label=f"pkc_after_{int(round(elapsed))}s")
        src = (meta or {}).get("capture_source")
        if norm is not None:
            r = detect_registration_state(norm, use_history=False)
            post_states.append(r.state.value)
            _save_test_frame(norm, f"pkc_after_{int(round(elapsed))}s")
            log.info(f"[PKC] after-click t={elapsed:.0f}s capture={src} "
                     f"state={r.state.value} conf={r.confidence:.2f} (DIAGNOSTIC ONLY)")
            if r.state == RegistrationScreen.PASSWORD_SETUP:
                log.info("[PKC] classifier ALSO confirms password_setup")
                break
        else:
            log.info(f"[PKC] after-click t={elapsed:.0f}s capture={src} "
                     "(no frame -- capture still blocked; this does NOT mean the click failed)")

    log.info("[PKC] === experiment complete; ClubGG left OPEN ===")
    log.info(f"[PKC] SUMMARY click_delivered={delivered} lands_on_clubgg={lands_on_clubgg} "
             f"post_capture_states={post_states or 'none(capture blocked)'}")
    log.info("[PKC] OPERATOR: did the ClubGG window visibly change Passkey -> Password Setup? "
             "That is the ground truth for click delivery.")
    return {"success": True, "click_delivered": delivered,
            "lands_on_clubgg": lands_on_clubgg, "post_capture_states": post_states}


# 'Set Your Password' geometry. GDI capture of the CEF surface fails here, so the
# field centers were pinned by an OPERATOR-WATCHED move-only cursor sweep (x=0.50):
# the Password box is centered at ny=0.57 and Confirm at ny=0.65 (verified live on the
# 419x780 window; the mouse mapping is faithful, delta=(0,0)). Next has NOT been swept
# yet -- 0.86 is a proportional estimate (fields ~0.08 apart) and MUST be sweep-verified
# before any submit; it is unused in the fill-only test.
PASSWORD_FIELD_EST = (0.50, 0.57)   # operator-verified (sweep)
CONFIRM_FIELD_EST = (0.50, 0.65)    # operator-verified (sweep)
PASSWORD_NEXT_EST = (0.50, 0.90)    # operator-verified (Next sweep, re-chosen)


def _measure_password_geometry(norm):
    """Measure the two input fields + Next from a live 'Set Your Password' frame.
    Input fields = WIDE, short GRAY luminance-dip bands (box on near-white bg); the
    Next button = the pink band below. Returns (password_frac, confirm_frac,
    next_frac); any element is None if not confidently found."""
    try:
        import numpy as np
        arr = np.array(norm.convert("L")).astype(np.int16)
        rgb = np.array(norm.convert("RGB")).astype(np.int16)
        H, W = arr.shape
        center = arr[:, int(0.15 * W):int(0.85 * W)]
        rowfrac = ((center < 236) & (center > 150)).mean(axis=1)
        bands = []; inb = False; start = 0
        for y in range(H):
            if rowfrac[y] > 0.45 and not inb:
                inb = True; start = y
            elif rowfrac[y] <= 0.45 and inb:
                inb = False
                if 14 <= (y - start) <= 80:
                    bands.append((start, y))
        fields = []
        for (y0, y1) in bands:
            cy = int((y0 + y1) / 2)
            row = arr[cy]
            cols = np.where((row < 236) & (row > 150))[0]
            if not (len(cols) and (cols.max() - cols.min()) / W > 0.5):
                continue
            seg = rgb[cy, cols.min():cols.max()]
            mr, mg, mb = seg[:, 0].mean(), seg[:, 1].mean(), seg[:, 2].mean()
            if abs(mr - mg) < 14 and abs(mr - mb) < 22:  # GRAY box, not pink Next
                fields.append(round(cy / H, 3))
        pink = ((rgb[:, :, 0] > 205) & (rgb[:, :, 1] > 150) & (rgb[:, :, 1] < 212)
                & (rgb[:, :, 2] > 150) & (rgb[:, :, 2] < 212))
        prow = pink.mean(axis=1); pb = []; inb = False; start = 0
        for y in range(H):
            if prow[y] > 0.35 and not inb:
                inb = True; start = y
            elif prow[y] <= 0.35 and inb:
                inb = False
                if y - start > 14:
                    pb.append((start, y))
        pw = (0.50, fields[0]) if len(fields) >= 1 else None
        cf = (0.50, fields[1]) if len(fields) >= 2 else None
        nxt = (0.50, round((pb[0][0] + pb[0][1]) / 2 / H, 3)) if pb else None
        return pw, cf, nxt
    except Exception as e:
        log.warning(f"[PASSWORD] geometry measurement failed: {e}")
        return None, None, None


def run_password_migration_test(animator_id=None, submit=False):
    """CONTROLLED, FILL-ONLY password_setup step. Geometry is MEASURED FROM THE LIVE
    FRAME (not the mis-scaled sample). Typing is GATED on VERIFIED field focus (OTP
    approach): capture the field ROI before + after the click and require a real
    visual change before typing; after typing, verify the field ROI changed (the
    password is masked, so page-OCR cannot prove input). Types the EXISTING dashboard
    password (get_account_password -- never generated, never logged) into Password +
    Confirm. Does NOT press Next unless submit=True AND both inputs are confirmed.
    Terminal stays visible (no minimizing); ClubGG left open."""
    import numpy as np
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    ckpt = read_checkpoint()
    animator_id = animator_id or ckpt.get("animator_id")
    log.info("[PASSWORD] === password_setup step (fill-only; focus + input VERIFIED) ===")
    log.info(f"[PASSWORD] checkpoint stage={ckpt.get('stage')} (HINT only) animator={animator_id}")
    log.info(f"[PASSWORD] submit={submit} (False = fill+verify only, never presses Next)")

    bot.restore_clubgg_window()  # self-heal if ClubGG was minimized (off-screen rect)
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[PASSWORD] no running ClubGG window; leave ClubGG open on 'Set Your Password' and retry")
        return {"success": False, "error": "no_clubgg_window"}

    # Load animator + the EXISTING dashboard password. NEVER generate one.
    animator = bot.fetch_animator(animator_id) if animator_id else None
    if not animator:
        try:
            animator, _src = bot.load_diagnostic_animator(animator_id)
        except Exception:
            animator = None
    if not animator:
        log.error("[PASSWORD] could not load the animator to fetch the account password")
        return {"success": False, "error": "no_animator"}
    password = bot.get_account_password(animator)
    if not password:
        log.error("[PASSWORD] dashboard record has NO usable password; REFUSING to generate one. Aborting.")
        try:
            bot.log_missing_password_context(animator)
        except Exception:
            pass
        return {"success": False, "error": "no_password"}
    log.info(f"[PASSWORD] password loaded length={len(password)}")  # NEVER the value

    # Raise ClubGG to the true foreground (no minimizing -- terminal stays visible).
    fg_ok, _ = bot.force_clubgg_foreground()
    time.sleep(0.8)
    hwnd = bot.get_clubgg_window_handle()
    diag = bot.get_window_diagnostics(hwnd)
    fg_now, fg_title = bot.get_foreground_window_info()
    region = bot.get_clubgg_region()
    log.info(f"[PASSWORD] clubgg_hwnd={hwnd} rect={diag.get('rect')} visible={diag.get('visible')} "
             f"minimized={diag.get('minimized')}")
    log.info(f"[PASSWORD] foreground_hwnd={fg_now} clubgg_is_foreground={fg_now == (hwnd and int(hwnd))} raise_ok={fg_ok}")
    if not region:
        log.error("[PASSWORD] could not get ClubGG region; aborting")
        return {"success": False, "error": "no_region"}

    # --- Field geometry. The centers were pinned by an operator-watched cursor sweep
    #     (Password ny=0.57, Confirm ny=0.65) and are AUTHORITATIVE. A live capture is
    #     only allowed to REFINE them, and ONLY if it is a CONFIDENT password_setup frame
    #     AND its measured centers are close to the verified sweep values -- so a flaky
    #     capture (wallpaper/overlay-hole) can never move the click off the boxes. ---
    pw_frac, cf_frac, nxt_frac = PASSWORD_FIELD_EST, CONFIRM_FIELD_EST, PASSWORD_NEXT_EST
    geom_source = "operator_verified_sweep"
    meas_norm = None
    for _i in range(6):
        n, _m = _fast_capture()
        if n is not None and detect_registration_state(n, use_history=False).state == RegistrationScreen.PASSWORD_SETUP:
            meas_norm = n
            break
        time.sleep(0.6)
    if meas_norm is not None:
        _save_test_frame(meas_norm, "password_measure")
        mpw, mcf, mnxt = _measure_password_geometry(meas_norm)
        if (mpw and mcf and abs(mpw[1] - PASSWORD_FIELD_EST[1]) <= 0.05
                and abs(mcf[1] - CONFIRM_FIELD_EST[1]) <= 0.05):
            pw_frac, cf_frac = mpw, mcf
            if mnxt:
                nxt_frac = mnxt
            geom_source = "measured_live_confirmed"
        else:
            log.info(f"[PASSWORD] live measurement {mpw}/{mcf} disagrees with verified sweep; "
                     "keeping operator-verified geometry")
    log.info(f"[PASSWORD] geom_source={geom_source} password={pw_frac} confirm={cf_frac} next={nxt_frac}")

    # Native-resolution field ROI (x 0.12..0.78 avoids the right-side eye icon). Used
    # to VERIFY MASKED INPUT after typing -- NOT to gate typing. A Chromium password
    # input can take focus with no detectable pixel change, so focus is NOT gated.
    def _field_roi(ny):
        n, _m = _fast_capture()
        if n is None:
            return None, None
        ww, hh = n.size
        y0 = max(0, int((ny - 0.028) * hh)); y1 = min(hh, int((ny + 0.028) * hh))
        crop = n.crop((int(0.12 * ww), y0, int(0.78 * ww), y1))
        return np.asarray(crop.convert("L"), dtype=np.int16), n

    def _dot_cols(gray):
        # Masked dots are DARK blobs on a light field; count columns containing a
        # dark pixel (a row of masked dots -> many such columns).
        if gray is None or gray.size == 0:
            return 0
        return int((gray < 120).any(axis=0).sum())

    # Fill one field: click the measured center, TYPE immediately (no focus gate),
    # then VERIFY masked characters via field-specific ROI/pixel analysis.
    def _fill_type_verify(frac, label):
        pt = _geom_point(frac, region)
        if not pt:
            log.warning(f"[PASSWORD] could not compute {label} click point")
            return {"input": False, "lands": False}
        cx, cy = pt
        ny = frac[1]
        _h, root, cls = _window_root_at_point(cx, cy)
        lands = (hwnd is not None and root == int(hwnd))
        log.info(f"[PASSWORD] {label} click=({cx},{cy})")
        log.info(f"[PASSWORD] lands_on_clubgg={lands} (WindowFromPoint root={root} class={cls!r})")
        # empty-field baseline (for the after/before comparison)
        before_gray, _bn = _field_roi(ny)
        before_dots = _dot_cols(before_gray)
        try:
            bot.force_clubgg_foreground()
            bot.safe_pyautogui_click(cx, cy, label)
            time.sleep(0.35)
        except Exception as e:
            log.warning(f"[PASSWORD] {label} click failed: {e}")
        log.info("[PASSWORD] typing_started")
        try:
            bot._type_text_into_focused_field(password)  # clears then types char-by-char
        except Exception as e:
            log.warning(f"[PASSWORD] {label} typing failed: {e}")
        time.sleep(0.5)
        log.info(f"[PASSWORD] {label} typed length={len(password)}")  # keystrokes SENT (not proof)
        after_gray, after_norm = _field_roi(ny)
        after_dots = _dot_cols(after_gray)
        have_both = (before_gray is not None and after_gray is not None
                     and before_gray.shape == after_gray.shape)
        diff = float(np.mean(np.abs(before_gray - after_gray))) if have_both else -1.0
        # STATIC capture = before/after identical (field_diff==0.0 AND no dot-col change).
        # That means we captured the CEF-overlay hole, not the live field -- pixel
        # verification is IMPOSSIBLE this run, so we must NOT claim confirmation.
        static_capture = have_both and diff == 0.0 and after_dots == before_dots
        # A real masked-input signal requires an actual CHANGE (never an absolute count,
        # which fires on all-dark garbage frames like dot_cols=357).
        changed = diff >= 3.0
        dots_increase = (after_dots - before_dots) >= 6
        if static_capture:
            input_ok = False
        else:
            input_ok = bool(changed or dots_increase)
        log.info(f"[PASSWORD] {label}_verify field_diff={diff:.1f} dot_cols_before={before_dots} "
                 f"dot_cols_after={after_dots} static_capture={static_capture}")
        log.info(f"[PASSWORD] {label}_input_confirmed={input_ok}")
        if static_capture:
            log.warning(f"[PASSWORD] {label} pixel verification UNAVAILABLE (static/overlay-hole capture). "
                        "Keystrokes were SENT; masked characters could not be pixel-verified -- rely on "
                        "the operator's visual confirmation of the dots.")
        elif not input_ok:
            _save_test_frame(after_norm, f"{label}_input_unverified")
            log.warning(f"[PASSWORD] {label} input NOT verified (keystrokes were SENT, but masked characters "
                        "could not be confirmed in the field). Saved a diagnostic frame; not claiming success.")
        return {"input": input_ok, "lands": lands, "static": static_capture}

    pw_res = _fill_type_verify(pw_frac, "password_field")
    cf_res = _fill_type_verify(cf_frac, "confirm_field")

    filled_norm, _fm = _fast_capture()
    if filled_norm is not None:
        _save_test_frame(filled_norm, "password_filled")

    both_ok = bool(pw_res["input"] and cf_res["input"])
    # A field is POSITIVELY REFUTED only when we HAD a live (non-static) capture that
    # showed no input. Static/overlay-hole captures are UNVERIFIABLE, not refutations.
    pw_refuted = (not pw_res["input"]) and (not pw_res["static"])
    cf_refuted = (not cf_res["input"]) and (not cf_res["static"])
    lands_ok = bool(pw_res["lands"] and cf_res["lands"])
    log.info(f"[PASSWORD] SUMMARY geom_source={geom_source} "
             f"password_field_input_confirmed={pw_res['input']} "
             f"confirm_field_input_confirmed={cf_res['input']} "
             f"both_input_confirmed={both_ok} lands_ok={lands_ok} "
             f"password_refuted={pw_refuted} confirm_refuted={cf_refuted}")

    if not submit:
        if both_ok:
            log.info("[PASSWORD] fill-only: both fields report INPUT CONFIRMED. Verify the dots visually.")
        else:
            log.warning("[PASSWORD] fill-only: masked input could NOT be pixel-verified on one/both fields "
                        "(keystrokes were sent). Confirm the dots visually. If the ROI capture was static, "
                        "re-run while actively viewing ClubGG so the live CEF surface is captured.")
        log.info("[TEST] STOP - leaving ClubGG open at password_setup (fill-only, no Next)")
        return {"success": True, "filled": True, "submitted": False,
                "password_field_input_confirmed": pw_res["input"],
                "confirm_field_input_confirmed": cf_res["input"],
                "both_input_confirmed": both_ok, "geom_source": geom_source}

    # SUBMIT path. Block ONLY on positive-failure evidence: a click that missed
    # ClubGG's CEF surface, or a field whose live (non-static) capture REFUTED input.
    # Unverifiable (static) input is NOT a block -- the operator's explicit --submit,
    # after watching the dots fill, is the acceptance signal (pixel capture cannot).
    if not lands_ok:
        log.warning("[PASSWORD] refusing to submit: a field click did not land on ClubGG's CEF surface. "
                    "Leaving ClubGG open.")
        return {"success": True, "filled": True, "submitted": False, "reason": "click_missed_clubgg"}
    if pw_refuted or cf_refuted:
        log.warning("[PASSWORD] refusing to submit: a live capture POSITIVELY showed no input in a field. "
                    "Leaving ClubGG open.")
        return {"success": True, "filled": True, "submitted": False, "reason": "input_refuted"}
    if not both_ok:
        log.info("[PASSWORD] proceeding to submit on operator authority (--submit): input could not be "
                 "pixel-verified (static capture), clicks landed on ClubGG, nothing refuted.")
    npt = _geom_point(nxt_frac, region)
    if not npt:
        log.error("[PASSWORD] could not compute Next point; leaving fields filled, not submitting")
        return {"success": True, "filled": True, "submitted": False}
    ncx, ncy = npt
    _h, nroot, ncls = _window_root_at_point(ncx, ncy)
    log.info(f"[PASSWORD] Next geom={nxt_frac} -> click=({ncx},{ncy}) "
             f"WindowFromPoint root={nroot} class={ncls!r} "
             f"lands_on_clubgg={hwnd is not None and nroot == int(hwnd)}")
    log.info(f"[ACTION] method=real_pixel_geometry control=password_next click=({ncx},{ncy}) [SINGLE CLICK]")
    try:
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(ncx, ncy, "password_next")
    except Exception as e:
        log.warning(f"[PASSWORD] Next click failed: {e}")
    log.info("[PASSWORD] Next clicked; waiting ~15s for the visible transition (watch ClubGG)")
    post = []
    t0 = time.time()
    while time.time() - t0 < 15:
        time.sleep(3.0)
        elapsed = time.time() - t0
        norm, meta = _capture_clubgg_verified(label=f"password_after_{int(round(elapsed))}s")
        if norm is not None:
            r = detect_registration_state(norm, use_history=False)
            post.append(r.state.value)
            _save_test_frame(norm, f"password_after_{int(round(elapsed))}s")
            log.info(f"[PASSWORD] after-Next t={elapsed:.0f}s capture={(meta or {}).get('capture_source')} "
                     f"state={r.state.value} conf={r.confidence:.2f} (DIAGNOSTIC ONLY)")
            if r.state != RegistrationScreen.PASSWORD_SETUP and r.confidence >= 0.65:
                log.info(f"[PASSWORD] classifier confirms advance -> {r.state.value}")
                write_checkpoint(r.state.value, animator.get("id"), animator.get("email"))
                break
    log.info(f"[PASSWORD] SUMMARY submitted=True post_capture_states={post or 'none(capture blocked)'}")
    log.info("[TEST] STOP - leaving ClubGG open")
    return {"success": True, "filled": True, "submitted": True, "post_capture_states": post}


def _get_cursor_pos():
    """Physical-pixel cursor position via Win32 GetCursorPos (same space as
    GetWindowRect under per-monitor DPI awareness)."""
    import ctypes
    from ctypes import wintypes
    p = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return (int(p.x), int(p.y))


def run_password_cursor_diagnostic(animator_id=None):
    """MOVE-ONLY coordinate-mapping diagnostic for the Password box. NEVER clicks or
    types. Re-reads the LIVE GetWindowRect (not a stale pygetwindow snapshot),
    computes the Password-field target, moves the mouse there, and verifies that
    GetCursorPos actually equals the target (this catches a DPI/RDP scaling or
    coordinate-space mismatch). Leaves the cursor sitting on the intended box so the
    operator can visually confirm it is on the Password field."""
    import ctypes
    from ctypes import wintypes
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    u = ctypes.windll.user32

    bot.restore_clubgg_window()  # self-heal if ClubGG was minimized (off-screen rect)
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[PASSWORD] no running ClubGG window; open it on 'Set Your Password' and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())

    # --- DPI / scaling context: GetWindowRect, GetCursorPos, and pyautogui must all be
    #     in the SAME physical-pixel space for the mapping to hold. ---
    try:
        aw = ctypes.c_int()
        ctypes.windll.shcore.GetProcessDpiAwareness(0, ctypes.byref(aw))
        awareness = aw.value  # 0=unaware 1=system 2=per-monitor
    except Exception:
        awareness = "?"
    try:
        wdpi = int(u.GetDpiForWindow(hwnd))
        scale = round(wdpi / 96.0, 3)
    except Exception:
        wdpi, scale = "?", "?"
    log.info(f"[PASSWORD] dpi_awareness={awareness} (2=per-monitor) window_dpi={wdpi} scale={scale}")
    log.info(f"[PASSWORD] pyautogui.size()={tuple(pyautogui.size())} "
             f"SM_SCREEN=({u.GetSystemMetrics(0)},{u.GetSystemMetrics(1)}) "
             f"virtual=({u.GetSystemMetrics(78)},{u.GetSystemMetrics(79)})")

    bot.force_clubgg_foreground()
    time.sleep(0.6)

    # --- LIVE GetWindowRect immediately (not the stale pygetwindow rect) ---
    rect = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(rect))
    L, T, Rr, Bb = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    W, H = Rr - L, Bb - T
    frac = PASSWORD_FIELD_EST  # (0.50, 0.64) -- the Password box
    rel = (int(frac[0] * W), int(frac[1] * H))
    target = (L + rel[0], T + rel[1])
    log.info(f"[PASSWORD] window_rect_before_click=({L},{T},{Rr},{Bb}) w={W} h={H}")
    log.info(f"[PASSWORD] target_relative={rel} (frac={frac})")
    log.info(f"[PASSWORD] target_screen={target}")
    cursor_before = _get_cursor_pos()
    log.info(f"[PASSWORD] cursor_before={cursor_before} pyautogui.position()={tuple(pyautogui.position())}")

    # --- Move the mouse to the target; do NOT click. Then verify where it landed. ---
    pyautogui.moveTo(target[0], target[1], duration=0.2)
    time.sleep(0.25)
    cur = _get_cursor_pos()
    pyp = tuple(pyautogui.position())
    log.info(f"[PASSWORD] cursor_after_move={cur} pyautogui.position()={pyp}")
    dx, dy = cur[0] - target[0], cur[1] - target[1]
    matches = (cur == target)
    log.info(f"[PASSWORD] cursor_matches_target={matches} delta=({dx},{dy})")
    moved = (cur != cursor_before)
    if cur == (0, 0) or not moved:
        # SetCursorPos was a no-op: the RDP session is not interactively attached to
        # this process right now (same condition that makes screen capture fail).
        log.warning("[PASSWORD] MOUSE DID NOT MOVE (cursor stayed put / is (0,0)) -> this session is NOT "
                    "interactively attached. This is NOT a scaling bug -- it means the RDP client is not "
                    "the active input desktop. RUN THIS AGAIN while ACTIVELY VIEWING ClubGG on the RDP "
                    "session so the mouse can actually move; only then is the mapping check meaningful.")
    elif not matches:
        sx = round(cur[0] / target[0], 4) if target[0] else "?"
        sy = round(cur[1] / target[1], 4) if target[1] else "?"
        log.warning("[PASSWORD] COORDINATE MISMATCH: mouse moved but did NOT land on the target -> "
                    f"DPI/RDP scaling or coord-space bug (observed_scale_x={sx} observed_scale_y={sy}). "
                    "Do NOT enable click/typing until delta is (0,0).")
    else:
        log.info("[PASSWORD] coordinate mapping OK (cursor == target). Mouse move is faithful; "
                 "if the cursor is visually off the box, the GEOMETRY FRACTION needs adjusting, not the mapping.")

    at_h, at_root, at_cls = _window_root_at_point(cur[0], cur[1])
    log.info(f"[PASSWORD] window_under_cursor root={at_root} class={at_cls!r} is_clubgg={at_root == hwnd}")
    log.info("[PASSWORD] MOVE-ONLY: no click, no typing. Cursor left ON the intended Password box.")
    log.info("[PASSWORD] OPERATOR: is the cursor physically sitting on the Password input box?")
    return {"success": True, "cursor_matches_target": matches, "delta": (dx, dy),
            "target_screen": target, "cursor_after": cur, "window_rect": (L, T, Rr, Bb)}


# Move-only vertical sweep to LOCATE the Password box by eye. x fixed at 0.50.
PASSWORD_SWEEP_YS = (0.55, 0.57, 0.59, 0.61, 0.63, 0.65, 0.67, 0.69, 0.71, 0.73)


def run_password_sweep_diagnostic(animator_id=None):
    """MOVE-ONLY vertical sweep of the cursor down the Password card (x=0.50), so the
    operator can visually identify which normalized Y is centered on the Password
    input box. NEVER clicks, types, or modifies ClubGG. Re-reads the LIVE GetWindowRect
    at every step and logs the screen point + WindowFromPoint (to confirm the cursor
    stays over ClubGG). Capture is NOT used (it is known to fail here)."""
    import ctypes
    from ctypes import wintypes
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    u = ctypes.windll.user32

    bot.restore_clubgg_window()  # self-heal if ClubGG was minimized (off-screen rect)
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[SWEEP] no running ClubGG window; open it on 'Set Your Password' and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())
    bot.force_clubgg_foreground()
    time.sleep(0.6)

    log.info("[SWEEP] MOVE-ONLY vertical sweep (x=0.50). NO click / NO type / NO state change.")
    log.info("[SWEEP] watch the physical cursor and note which y is centered on the Password box.")
    results = []
    for y in PASSWORD_SWEEP_YS:
        rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))  # LIVE rect every step
        L, T, Rr, Bb = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        W, H = Rr - L, Bb - T
        sx = L + int(0.50 * W)
        sy = T + int(y * H)
        try:
            pyautogui.moveTo(sx, sy, duration=0.15)
        except Exception as e:
            log.warning(f"[SWEEP] y={y:.2f} moveTo failed: {e}")
        time.sleep(1.0)
        cur = _get_cursor_pos()
        _h, root, cls = _window_root_at_point(sx, sy)
        on_clubgg = (root == hwnd)
        moved_ok = (cur == (sx, sy))
        log.info(f"[SWEEP] y={y:.2f} screen=({sx},{sy}) cursor_now={cur} moved_ok={moved_ok} "
                 f"WindowFromPoint root={root} class={cls!r} is_clubgg={on_clubgg}")
        results.append({"y": y, "screen": (sx, sy), "cursor_now": cur,
                        "is_clubgg": on_clubgg, "moved_ok": moved_ok})
    if results and results[0]["cursor_now"] == (0, 0):
        log.warning("[SWEEP] cursor stayed at (0,0) -> session NOT interactive; re-run while actively "
                    "viewing the RDP desktop so the mouse actually moves.")
    log.info("[SWEEP] DONE (move-only). OPERATOR: which y was centered on the Password input box?")
    log.info("[SWEEP] give me that y; ny is exact (x stays 0.50) and I will update the password geometry.")
    return {"success": True, "sweep": results, "window_rect": (hwnd,)}


# Move-only sweep to LOCATE the Next button by eye. x fixed at 0.50, lower Y range.
PASSWORD_NEXT_SWEEP_YS = (0.80, 0.82, 0.84, 0.86, 0.88, 0.90, 0.92, 0.94, 0.96)


def run_password_next_sweep_diagnostic(animator_id=None):
    """MOVE-ONLY vertical sweep of the cursor across the lower Next-button band
    (x=0.50, y=0.80..0.96), so the operator can visually identify which normalized Y
    is centered on the 'Next' button. NEVER clicks, types, submits, or modifies ClubGG
    (the password fields are left exactly as they are). Re-reads the LIVE GetWindowRect
    at every step and logs the screen point + WindowFromPoint."""
    import ctypes
    from ctypes import wintypes
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    u = ctypes.windll.user32

    bot.restore_clubgg_window()  # self-heal if ClubGG was minimized (off-screen rect)
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[NEXT_SWEEP] no running ClubGG window; open it on 'Set Your Password' and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())
    bot.force_clubgg_foreground()
    time.sleep(0.6)

    log.info("[NEXT_SWEEP] MOVE-ONLY sweep (x=0.50, Next band). NO click / NO type / NO submit.")
    log.info("[NEXT_SWEEP] watch the physical cursor and note which y is centered on the Next button.")
    results = []
    for y in PASSWORD_NEXT_SWEEP_YS:
        rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))  # LIVE rect every step
        L, T, Rr, Bb = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        W, H = Rr - L, Bb - T
        sx = L + int(0.50 * W)
        sy = T + int(y * H)
        try:
            pyautogui.moveTo(sx, sy, duration=0.15)
        except Exception as e:
            log.warning(f"[NEXT_SWEEP] y={y:.2f} moveTo failed: {e}")
        time.sleep(1.0)
        cur = _get_cursor_pos()
        _h, root, cls = _window_root_at_point(sx, sy)
        on_clubgg = (root == hwnd)
        moved_ok = (cur == (sx, sy))
        log.info(f"[NEXT_SWEEP] y={y:.2f} screen=({sx},{sy}) cursor_now={cur} moved_ok={moved_ok} "
                 f"WindowFromPoint root={root} class={cls!r} is_clubgg={on_clubgg}")
        results.append({"y": y, "screen": (sx, sy), "cursor_now": cur,
                        "is_clubgg": on_clubgg, "moved_ok": moved_ok})
    if results and results[0]["cursor_now"] == (0, 0):
        log.warning("[NEXT_SWEEP] cursor stayed at (0,0) -> session NOT interactive; re-run while actively "
                    "viewing the RDP desktop so the mouse actually moves.")
    log.info("[NEXT_SWEEP] DONE (move-only). OPERATOR: which y was centered on the Next button?")
    log.info("[NEXT_SWEEP] give me that y; I will set PASSWORD_NEXT_EST=(0.50,<that y>) as verified.")
    return {"success": True, "sweep": results, "window_rect": (hwnd,)}


# 'Complete Sign Up' geometry (normalized fractions), from the operator's live
# screenshot of the current window (rect 751,126,1169,906). Primary controls:
COMPLETE_COUNTRY_SELECTOR = (0.50, 0.46)   # country bar (operator-verified sweep)
COMPLETE_TERMS_CHECKBOX = (0.11, 0.58)      # 18+/T&Cs square (operator-verified sweep)
COMPLETE_BUTTON = (0.50, 0.74)              # Complete button (0.76 clicked a touch low; nudged up)
# After clicking the selector the search field AUTO-FOCUSES (operator-confirmed), so we
# type the country directly -- no search-box click. The filtered result row sits at
# ny~0.63 (measured from the operator screenshot: search box ~0.55, result row one below).
COMPLETE_COUNTRY_FIRST_RESULT = (0.50, 0.63)


def _complete_target(frac, label, region, hwnd):
    """Compute a Complete-Sign-Up target, log it + WindowFromPoint (verify it lands on
    ClubGG's CEF surface). Returns (screen_point, lands_on_clubgg)."""
    pt = _geom_point(frac, region)
    if not pt:
        log.warning(f"[COMPLETE] {label}: could not compute point")
        return None, False
    _h, root, cls = _window_root_at_point(*pt)
    lands = (hwnd is not None and root == int(hwnd))
    log.info(f"[COMPLETE] {label}={frac} -> screen={pt} -> lands_on_clubgg={lands} "
             f"(WindowFromPoint root={root} class={cls!r})")
    return pt, lands


def _complete_best_effort_state(label):
    """Best-effort capture + classify (NEVER gates). Returns (state_value_or_None, norm)."""
    norm, meta = _capture_clubgg_verified(label=label)
    if norm is None:
        log.info(f"[COMPLETE] {label}: capture unavailable (best-effort, not a gate)")
        return None, None
    r = detect_registration_state(norm, use_history=False)
    log.info(f"[COMPLETE] {label}: capture={meta.get('capture_source')} state={r.state.value} "
             f"conf={r.confidence:.2f} (DIAGNOSTIC)")
    return r.state.value, norm


def run_complete_signup_stage(animator_id=None, stop_after_country=False, skip_country=None,
                              skip_checkbox=False):
    """Live-geometry 'Complete Sign Up' stage on the CURRENT open session (no restart,
    no new email). Checks the 18+/T&Cs box and clicks Complete. The country dropdown
    is SKIPPED by default: GGPass pre-fills it from the IP (operator-confirmed
    2026-09-17) and the proxy country is derived from the flag, so it already shows
    the right country. Set COMPLETE_SIGNUP_SELECT_COUNTRY=1 (or skip_country=False)
    to select the flag country explicitly again. Capture is best-effort and NEVER
    gates an action; each target is WindowFromPoint-verified before clicking."""
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    if skip_country is None:
        skip_country = os.getenv("COMPLETE_SIGNUP_SELECT_COUNTRY", "0") != "1"
    log.info("[COMPLETE] === Complete Sign Up stage (live geometry; capture best-effort) === "
             f"country_dropdown={'SKIP (pre-filled from IP)' if skip_country else 'select from flag'}")

    bot.restore_clubgg_window()
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[COMPLETE] no running ClubGG window; leave it open on Complete Sign Up and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = bot.get_clubgg_window_handle()

    # Dashboard profile country (independent of proxy country).
    ckpt = read_checkpoint()
    aid = animator_id or ckpt.get("animator_id")
    animator = bot.fetch_animator(aid) if aid else None
    if not animator:
        try:
            animator, _s = bot.load_diagnostic_animator(aid)
        except Exception:
            animator = None
    flag_code, _ff = bot.get_dashboard_field_value(animator or {}, bot.PROFILE_FLAG_FIELDS)
    flag_code = flag_code or "us"
    # Custom proxy: the preflight adopted the proxy's REAL exit country -> register under THAT so
    # the account country always matches the IP it's actually on (the flag follows the proxy).
    if _CUSTOM_DETECTED_COUNTRY and str(_CUSTOM_DETECTED_COUNTRY).lower() != str(flag_code).lower():
        log.info(f"[COMPLETE] custom proxy: using detected exit country '{_CUSTOM_DETECTED_COUNTRY}' "
                 f"instead of flag '{flag_code}' (flag follows the proxy)")
        flag_code = str(_CUSTOM_DETECTED_COUNTRY).lower()
    country_name = bot.complete_signup_country_name(flag_code)
    proxy_code, _pf = bot.get_proxy_country_code(animator or {})
    log.info(f"[COMPLETE] preferred_flag_code={flag_code} -> profile country={country_name!r}")
    log.info(f"[COMPLETE] proxy_country_code={proxy_code} (network only; NOT the profile)")
    if not country_name and not skip_country:
        # Only fatal when we actually intend to SELECT a country. In the normal skip path the
        # country is IP-driven and never touched, so a missing name must not abort the run.
        log.error(f"[COMPLETE] unsupported flag_code={flag_code}; cannot determine country. Stopping (ClubGG open)")
        return {"success": False, "reason": "unsupported_country", "flag_code": flag_code}

    bot.force_clubgg_foreground()
    time.sleep(0.5)
    region = bot.get_clubgg_region()
    import ctypes
    from ctypes import wintypes
    rect = wintypes.RECT()
    ctypes.windll.user32.GetWindowRect(int(hwnd), ctypes.byref(rect))
    log.info(f"[COMPLETE] window_rect=({rect.left},{rect.top},{rect.right},{rect.bottom}) "
             f"width={rect.right-rect.left} height={rect.bottom-rect.top}")

    # Report + verify the three primary targets (requirement: WindowFromPoint each).
    sel_pt, sel_lands = _complete_target(COMPLETE_COUNTRY_SELECTOR, "country_selector", region, hwnd)
    chk_pt, chk_lands = _complete_target(COMPLETE_TERMS_CHECKBOX, "terms_checkbox", region, hwnd)
    cmp_pt, cmp_lands = _complete_target(COMPLETE_BUTTON, "complete_button", region, hwnd)

    # Save a reference frame of complete_signup if capture happens to work.
    st0, norm0 = _complete_best_effort_state("complete_initial")
    if norm0 is not None and st0 == "complete_signup":
        try:
            samp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "screen_samples", "complete_signup", "complete_signup_live.png")
            norm0.save(samp)
            log.info(f"[COMPLETE] saved live reference sample: {samp}")
        except Exception:
            pass

    if not (sel_lands and chk_lands and cmp_lands):
        log.warning("[COMPLETE] one or more targets did NOT resolve onto ClubGG's CEF surface; "
                    "proceeding cautiously (WindowFromPoint may be transiently wrong), but inspect if it misbehaves")

    # ---- STEP 1-6: select the dashboard country (change Mexico -> Argentina) ----
    if skip_country:
        # The account country FOLLOWS the IP -- ClubGG pre-fills it and we must NOT touch the
        # dropdown (operator rule: never choose a flag; the account goes with what the IP carries).
        # Only make sure the dropdown is CLOSED: if it is left open it covers the 18+/T&Cs row, so
        # the checkbox click lands on the dropdown and sign-up fails with 422 REQUIRED_TNC_AGREEMENT
        # (sdds/uiyug/fgggb). Escape dismisses the overlay without selecting anything; a neutral
        # header tap settles focus. This is the ONLY country-area action in the skip path.
        log.info("[COMPLETE] skip_country=True -> NOT touching the country (IP-driven); ensuring the "
                 "dropdown is CLOSED so it can't cover the T&Cs checkbox, then checkbox + Complete")
        bot.force_clubgg_foreground()
        try:
            pyautogui.press("escape")
            time.sleep(0.4)
        except Exception:
            pass
        try:
            # neutral tap on the header (well above the checkbox) to collapse any lingering overlay
            click_relative_to_clubgg = getattr(bot, "click_relative_to_clubgg", None)
            if callable(click_relative_to_clubgg):
                bot.click_relative_to_clubgg(0.50, 0.33, "complete-signup header (close dropdown, no selection)")
                time.sleep(0.5)
        except Exception:
            pass
        _complete_best_effort_state("country_dropdown_closed")
    else:
        log.info(f"[COMPLETE] selecting profile country: {country_name}")
        bot.force_clubgg_foreground()
        # Reset any already-open dropdown so we always start from the closed selector.
        try:
            pyautogui.press("escape")
            time.sleep(0.4)
        except Exception:
            pass
        if sel_pt:
            bot.safe_pyautogui_click(sel_pt[0], sel_pt[1], "country_selector")
            log.info(f"[ACTION] control=country_selector click={sel_pt} [open dropdown]")
        time.sleep(1.0)
        _complete_best_effort_state("country_dropdown_open")  # inspect (best-effort)
        # The search field AUTO-FOCUSES on open -> type directly with the CEF-friendly per-key
        # method (pyautogui.typewrite), the SAME that works for email/OTP/password. NOTE:
        # SendInput-unicode (windows_type_unicode) did NOT register in the CEF search field.
        try:
            pyautogui.typewrite(str(country_name), interval=0.08)
            log.info(f"[COMPLETE] typed country search: {country_name} (pyautogui.typewrite)")
        except Exception as e:
            log.warning(f"[COMPLETE] country typing failed: {e}")
        time.sleep(0.9)
        _complete_best_effort_state("country_filtered")
        res_pt, _ = _complete_target(COMPLETE_COUNTRY_FIRST_RESULT, "country_first_result", region, hwnd)
        bot.force_clubgg_foreground()
        if res_pt:
            bot.safe_pyautogui_click(res_pt[0], res_pt[1], "country_first_result")
            log.info(f"[ACTION] control=country_first_result click={res_pt}")
        time.sleep(1.0)
        _complete_best_effort_state("country_after_select")
        try:
            shown = bot.read_complete_signup_selected_country()
            log.info(f"[COMPLETE] selector_shows={shown!r} (expected {country_name}); "
                     f"match={bool(shown and country_name.lower() in str(shown).lower())}")
        except Exception:
            log.info("[COMPLETE] selector country read unavailable (capture); continuing")

        if stop_after_country:
            log.info("[COMPLETE] stop_after_country=True -> STOPPING before checkbox/Complete (safety).")
            log.info("[COMPLETE] OPERATOR: does the selector now show ARGENTINA? If it shows the wrong country "
                     "or nothing changed, tell me the y of the Argentina row (result geometry) and I'll fix it. "
                     "We will NOT check T&Cs or click Complete until the country is confirmed Argentina.")
            log.info("[TEST] STOP - leaving ClubGG open (country step only; no checkbox/Complete)")
            return {"success": True, "stopped_after_country": True, "country": country_name}

    # ---- STEP 7-8: check the 18+/T&Cs checkbox (skip if already checked) ----
    if skip_checkbox:
        log.info("[COMPLETE] skip_checkbox=True -> leaving the (already-checked) T&Cs box as-is; "
                 "clicking Complete only (re-clicking the box would UNcheck it)")
    else:
        # Prefer IMAGE-DETECTION (same as btn_resend): locate the whole 18+/T&Cs row by
        # template, then click the checkbox SQUARE at its far left via a MEASURED offset.
        # Template checkbox_terms_complete_signup.png is 538x76 and the square's center sits
        # at fraction (0.125, 0.388) of it -> dx_frac=-0.375, dy_frac=-0.112 from the matched
        # box center. This is robust to the Oct-31 layout drift that made the blind
        # COMPLETE_TERMS_CHECKBOX coordinate miss the box -> sign-up 422 REQUIRED_TNC_AGREEMENT.
        # Fall back to the blind coordinate only when detection fails (capture blocked).
        bot.force_clubgg_foreground()
        checked_via_anchor = False
        try:
            checked_via_anchor = click_anchor("checkbox_terms_complete_signup.png",
                                              min_score=0.70, dx_frac=-0.375, dy_frac=-0.112)
        except Exception as e:
            log.warning(f"[COMPLETE] terms checkbox anchor click raised: {e}")
        if checked_via_anchor:
            log.info("[ACTION] control=terms_checkbox method=anchor (square via measured offset)")
        else:
            log.info("[COMPLETE] terms checkbox anchor not found; falling back to blind coordinate")
            _complete_target(COMPLETE_TERMS_CHECKBOX, "terms_checkbox_recheck", region, hwnd)
            bot.force_clubgg_foreground()
            if chk_pt:
                bot.safe_pyautogui_click(chk_pt[0], chk_pt[1], "terms_checkbox")
                log.info(f"[ACTION] control=terms_checkbox method=coord_fallback click={chk_pt}")
        time.sleep(0.8)
        _complete_best_effort_state("after_checkbox")

    # ---- STEP 9-11: Complete (best-effort enable check; click once) ----
    cmp_pt2, _ = _complete_target(COMPLETE_BUTTON, "complete_button_final", region, hwnd)
    bot.force_clubgg_foreground()
    if cmp_pt2:
        bot.safe_pyautogui_click(cmp_pt2[0], cmp_pt2[1], "complete_button")
        log.info(f"[ACTION] control=complete_button click={cmp_pt2} [SINGLE CLICK]")

    # ---- STEP 12-13: observe the next screen ----
    log.info("[COMPLETE] waiting ~20s to observe the screen after Complete (watch ClubGG)")
    post = []
    t0 = time.time()
    while time.time() - t0 < 20:
        time.sleep(4.0)
        stv, nm = _complete_best_effort_state(f"complete_after_{int(round(time.time()-t0))}s")
        if stv:
            post.append(stv)
            if nm is not None:
                _save_test_frame(nm, f"complete_after_{int(round(time.time()-t0))}s")
    log.info(f"[COMPLETE] SUMMARY country={country_name} post_complete_states={post or 'none(capture blocked)'}")
    log.info("[COMPLETE] OPERATOR: what screen is ClubGG visibly showing after Complete? (ground truth)")
    log.info("[TEST] STOP - leaving ClubGG open")
    return {"success": True, "country": country_name, "post_complete_states": post}


def run_complete_button_sweep_diagnostic(animator_id=None):
    """MOVE-ONLY sweep of the Complete button band (x=0.50, y=0.70..0.85 in 0.01 steps).
    NEVER clicks or types. Re-reads the LIVE GetWindowRect each step, pauses ~1.1s, and
    logs normalized + screen + cursor + WindowFromPoint so the operator can pin the
    Complete button center."""
    import ctypes
    from ctypes import wintypes
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    u = ctypes.windll.user32

    bot.restore_clubgg_window()
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[COMPLETE_BTN] no running ClubGG window; leave it open on Complete Sign Up and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())
    bot.force_clubgg_foreground()
    time.sleep(0.6)

    log.info("[COMPLETE_BTN] MOVE-ONLY sweep (x=0.50, y=0.70..0.85). NO click / NO type.")
    results = []
    for i in range(16):
        ny = round(0.70 + i * 0.01, 2)
        rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))  # LIVE rect every step
        L, T, Rr, Bb = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        W, H = Rr - L, Bb - T
        sx, sy = L + int(0.50 * W), T + int(ny * H)
        try:
            pyautogui.moveTo(sx, sy, duration=0.12)
        except Exception as e:
            log.warning(f"[COMPLETE_BTN] y={ny:.2f} moveTo failed: {e}")
        time.sleep(1.1)
        cur = _get_cursor_pos()
        _h, root, cls = _window_root_at_point(sx, sy)
        log.info(f"[COMPLETE_BTN] y={ny:.2f} screen=({sx},{sy}) cursor_now={cur} moved_ok={cur == (sx, sy)} "
                 f"WindowFromPoint root={root} is_clubgg={root == hwnd}")
        results.append({"y": ny, "screen": (sx, sy), "cursor_now": cur, "is_clubgg": root == hwnd})
    if results and results[0]["cursor_now"] == (0, 0):
        log.warning("[COMPLETE_BTN] cursor stayed at (0,0) -> session NOT interactive; re-run while actively viewing.")
    log.info("[COMPLETE_BTN] DONE (move-only). OPERATOR: which y is centered on the Complete button?")
    return {"success": True, "sweep": results}


# 'Profile Settings' geometry (normalized), initial measurements from the operator's
# 416x782 screenshot; verified move-only before use. Country is FIXED (non-editable).
PROFILE_NICKNAME = (0.67, 0.20)
PROFILE_COUNTRY = (0.67, 0.30)
PROFILE_AVATAR = (0.14, 0.60)   # first avatar (av01); avatar_02 is the next column
PROFILE_CONFIRM = (0.50, 0.95)


# Inline avatar grid geometry (Profile Settings). 4 columns; rows ~0.115 apart.
# av01 = col0 (operator-verified 0.14, 0.60); avatar_NN maps by index (NN-1).
PROFILE_AVATAR_COL_X = (0.14, 0.38, 0.62, 0.86)
PROFILE_AVATAR_ROW_Y = (0.60, 0.715, 0.83)


# ── POST-REGISTRATION "Change Nickname" screen (the 2026-10/11 build) ────────────────
# The new build dropped the in-signup Profile Settings screen; the account lands on home
# with an AUTO-assigned nickname. The nickname is changed afterwards on a NATIVE ClubGG
# screen reached from the Me tab -> the pencil next to the nickname -> "Change Nickname".
# Submit fires POST api.clubggnet.com/ggpass  p=4&nickname=<NAME>&user_no=..&otp_login_session_key=..
# (the native client fills user_no + the session key itself; the bot only drives the UI),
# verdict read authoritatively off the MITM (type:"nickname" record) -- NOT pixels.
#   {"result":0} -> accepted ; {"result":-400099,"code":"NICKNAME_ALREADY_EXISTS"} -> taken.
# The FIRST change per account is FREE; the 2nd+ needs WSOP+ Premium + 5,000 Diamonds, so
# an already-changed account shows "Get Membership" instead of a Save button.
#
# GEOMETRY BELOW IS PROVISIONAL (from the 2026-11-30 capture on an ALREADY-USED account,
# whose screen showed the paid gate). It MUST be re-verified MOVE-ONLY on a FRESH account's
# free Change-Nickname screen (run --change-nickname-sweep) before --change-nickname-submit
# is ever trusted. Contract: clubgg-nickname-picture-change-phase.
CHANGE_NICK_ME_TAB = (0.93, 0.955)      # bottom-right "Me" tab on the home lobby
CHANGE_NICK_PENCIL = (0.64, 0.218)      # pencil/edit icon next to the nickname on the Me screen
CHANGE_NICK_FIELD = (0.50, 0.20)        # nickname input on the Change Nickname screen
CHANGE_NICK_SUBMIT = (0.50, 0.94)       # Save button on a FRESH account (UNVERIFIED; "Get Membership" on a used one)
CHANGE_NICK_FIELD_OCR_REGION = (0.05, 0.165, 0.95, 0.235)  # the nickname field text (native screen, OCR-able)

# POST-registration AVATAR change via the GGPass web app (opened from the Me-screen avatar
# pencil). Live-measured on the current build 2026-11-30 (obs_me.png / obs_avatar_loaded.png /
# obs_outer1.png). Flow: Me tab -> avatar pencil -> web picker loads -> click ANY visible tile
# (red ring = selected) -> SCROLL THE OUTER PAGE (the Apply button lives BELOW the avatar grid,
# not inside the grid's own scroll) -> click Apply -> the app fires PUT /v1/onepass/avatars
# {"avatarId":N} -> 204. The MITM rewrites avatarId to the dashboard avatar, so which tile we
# click does not matter. Contract: clubgg-nickname-picture-change-phase / clubgg-avatar-catalog-injection.
CHANGE_AVATAR_PENCIL = (0.58, 0.11)     # green pencil on the avatar (top of the Me screen)
AVATAR_FIRST_TILE = (0.50, 0.43)        # "Andrew" (first real avatar; NOT col0 = Upload Image/file picker)
AVATAR_OUTER_SCROLL_AT = (0.50, 0.135)  # tab/header row ABOVE the grid box -> scrolls the OUTER page
AVATAR_OUTER_SCROLL_AMOUNT = -1500      # scroll DOWN far enough to bring Apply into view
AVATAR_APPLY = (0.50, 0.90)             # red "Apply" button after the outer scroll
# OCR gate: confirm the GGPass avatar picker is actually up before we click tiles/Apply.
AVATAR_PICKER_OCR_REGION = (0.0, 0.25, 1.0, 0.40)
AVATAR_PICKER_TERMS = ("upload image", "andrew", "barry", "poker players", "custom")


def _avatar_slot_frac(avatar_key):
    """Map an avatar_key ('avatar_02') to its (nx, ny) slot in the inline grid."""
    import re
    m = re.search(r"(\d+)$", str(avatar_key or ""))
    num = int(m.group(1)) if m else 1
    idx = max(0, num - 1)  # av01 -> index 0
    col = idx % 4
    row = min(idx // 4, len(PROFILE_AVATAR_ROW_Y) - 1)
    return (PROFILE_AVATAR_COL_X[col], PROFILE_AVATAR_ROW_Y[row]), num


# Nickname-conflict detection RECALIBRATED for the NEW Unity 'Profile Settings' screen.
# The nickname field is upper-right (~0.67, 0.20); a TAKEN-name error renders as red
# text/border on and just below that field. This region is SPECIFIC to this layout --
# do NOT reuse the old 'Create your profile' band at y~0.42-0.68.
PROFILE_NICK_ERROR_REGION = (0.36, 0.17, 0.99, 0.28)
PROFILE_CONFLICT_OCR_TERMS = ("unavailable", "already", "duplicate", "use another",
                              "another nickname", "another username", "taken", "in use",
                              "preferred username", "try another")
# Markers confirming we are on Profile Settings (keeps the detector screen-specific so
# it cannot false-positive on other screens).
PROFILE_SETTINGS_MARKERS = ("profile settings", "nickname", "referral", "avatar",
                            "confirm", "country")
# On a blind (unknown) result, how long to wait for the operator to supply a replacement
# nickname on the dashboard before assuming the name was accepted (ClubGG advanced).
UNKNOWN_WAIT_SECONDS = 240
# Home/lobby OCR markers -- reaching the lobby is the definitive 'nickname accepted' signal
# (ClubGG now shows a transient popup for a taken name instead of a persistent red line, so
# 'did we land in home?' is the robust check).
PROFILE_HOME_MARKERS = ("search club", "create club", "live event", "get membership",
                        "membership zone", "refer a friend", "final stage")
# The home PROMO banner appears ONLY on the lobby, so even ONE of these = reached home.
# This is the easy, reliable "advanced to lobby" signal (big visual change) the taken-
# nickname detection leans on, since reading the tiny 'already in use' popup is unreliable.
PROFILE_PROMO_MARKERS = ("don't show this again", "dont show this again", "poker iq",
                         "wsop circuit", "road to wsop", "get your poker iq", "one winner",
                         "circuit ticket", "poker iq quiz")


def _ocr_norm_crop(norm, region):
    """OCR a normalized-frame crop -> normalized lowercase text ('' on failure)."""
    try:
        ww, hh = norm.size
        x0, y0, x1, y1 = region
        crop = norm.crop((int(x0 * ww), int(y0 * hh), int(x1 * ww), int(y1 * hh)))
        return bot.normalize_screen_text(bot.run_windows_ocr_on_pil_image(crop) or "")
    except Exception:
        return ""


def _profile_settings_visible(norm):
    """True if the frame looks like the Profile Settings screen (>=2 OCR markers)."""
    txt = _ocr_norm_crop(norm, (0.0, 0.0, 1.0, 1.0))
    return sum(1 for m in PROFILE_SETTINGS_MARKERS if m in txt) >= 2


def _home_visible(norm):
    """True if the frame looks like the ClubGG home/lobby. Reaching the lobby is the
    definitive 'nickname accepted' signal. Two independent ways to tell (either wins):
      - >=2 home nav markers (search club / create club / live event / ...), OR
      - ANY promo-banner marker (the promo pops ONLY on the lobby).
    The promo path matters because the lobby is a big, bright screen that captures more
    readily than the small 'already in use' popup -- so 'reached home' is far more
    reliably detectable than the error text."""
    txt = _ocr_norm_crop(norm, (0.0, 0.0, 1.0, 1.0))
    if any(m in txt for m in PROFILE_PROMO_MARKERS):
        return True
    return sum(1 for m in PROFILE_HOME_MARKERS if m in txt) >= 2


def _detect_profile_or_home(max_seconds=12):
    """Does a Profile Settings / nickname screen ACTUALLY appear, or did ClubGG go straight to
    home/promo (State 2: ClubGG auto-assigned the username from the email)? Returns
    'profile_settings' ONLY on a positive profile detection; 'home' if the lobby/promo is seen;
    'unknown' if every frame was blind. The caller treats anything other than 'profile_settings'
    as State 2 -- on the current build no nickname screen appears, so typing a nickname by
    locked geometry just clicks into the home screen and then can't be confirmed (which used to
    trigger the nickname_unconfirmed 240s roadblock that FAILED the account)."""
    t0 = time.time()
    saw_home = False
    while time.time() - t0 < max_seconds:
        try:
            norm, _m = _capture_clubgg_verified(label="profile_detect")
        except Exception:
            norm = None
        if norm is not None:
            try:
                if _profile_settings_visible(norm):
                    return "profile_settings"
                if _home_visible(norm):
                    saw_home = True
            except Exception:
                pass
        time.sleep(2)
    return "home" if saw_home else "unknown"


def _restore_console_windows():
    """Un-minimize terminal windows we minimized for a clean ClubGG capture."""
    try:
        import pygetwindow as gw
        terms = ("powershell", "administrator:", "cmd.exe", "command prompt", "windows terminal", "pwsh")
        for win in gw.getAllWindows():
            t = str(getattr(win, "title", "") or "").strip().lower()
            if t and t != "clubgg" and any(term in t for term in terms):
                try:
                    if win.isMinimized:
                        win.restore()
                except Exception:
                    pass
    except Exception:
        pass


def _profile_nickname_result(max_seconds=18):
    """Reliable-capture wrapper for the nickname result. Briefly MINIMIZES the terminal
    so it cannot occlude ClubGG's rect during the ~15s result poll -- console occlusion
    was making the region grab catch the terminal (capture_source=none) -> result stayed
    'unknown', so `mark_nickname_unavailable` never fired and the dashboard never learned
    the name was taken. Restores the terminal afterward, then delegates to the detector."""
    try:
        bot.MINIMIZE_CONSOLE_FOR_PYAUTOGUI = True
        bot.minimize_console_windows_for_pyautogui()
    except Exception:
        pass
    try:
        return _profile_nickname_result_inner(max_seconds)
    finally:
        _restore_console_windows()


def _profile_nickname_result_inner(max_seconds=45):
    """Nickname result after Confirm: 'accepted' / 'rejected' / 'unknown'. ClubGG now shows
    a TRANSIENT popup for a taken name (not a persistent red line), so the ROBUST signal is
    'did we land in HOME?'. Accepted = reached the lobby. Rejected = did NOT advance (still
    on the profile form after the settle window), OR the classifier/ocr flags the taken
    name. CAPTURE-GATED: if we never get a clear frame -> 'unknown' (never a false verdict).
    Emits [PROFILE] diagnostics each poll."""
    import numpy as np
    t0 = time.time()
    SETTLE = 6.0  # an ACCEPTED name advances to home within this; a TAKEN name stays on the form
    saw_not_home_after_settle = False
    POLL = 2.0  # poll a bit more often -> more chances to catch the (animated) lobby settling
    # PIXEL-FREE traffic signal (immune to the headless rendering throttle). Mark a
    # moment just before the result window and watch the forwarder: an ACCEPTED name
    # advances to home -> a BURST of lobby/club API CONNECTs; a TAKEN name stays on
    # the form -> little/no new traffic. Logged every poll so a labeled run lets us
    # calibrate a threshold before this ever drives the verdict.
    try:
        _traf_mark = bot.forwarder_mark() - 3.0  # small lookback to catch the first check call
    except Exception:
        _traf_mark = None
    # AUTHORITATIVE signal (when routing through the decrypting MITM): ClubGG's own API
    # answer to the nickname submit (POST api.clubggnet.com/ggpass p=16) -- read from the
    # MITM result file. 100% reliable, pixel-free. mitm_mark has a lookback so the submit
    # that fired right at/just before Confirm is still matched; a fresh mark per call keeps
    # a retry from reading the previous attempt's verdict.
    use_mitm = bool(getattr(bot, "USE_MITM", False))
    mitm_mark = time.time() - 8.0
    while time.time() - t0 < max_seconds:
        if use_mitm:
            try:
                v = bot.read_nickname_verdict(since_ts=mitm_mark)
            except Exception:
                v = None
            if v:
                log.info(f"[PROFILE][MITM] nickname='{v.get('nickname')}' verdict={v.get('verdict')} "
                         f"result={v.get('result')} code={v.get('code')!r}")
                if v.get("verdict") == "accepted":
                    return "accepted"
                if v.get("verdict") == "taken":
                    return "rejected"
                # 'error' -> fall through to the pixel/traffic heuristics below
        norm, meta = _capture_clubgg_verified(label="profile_result")
        src = (meta or {}).get("capture_source")
        elapsed = time.time() - t0
        # PIXEL-FREE traffic snapshot EVERY poll -- logged even when capture is blind
        # (that is exactly when this signal matters). An ACCEPTED name advances to the
        # native home -> a burst of clubgg lobby hosts; a TAKEN name stays on the GGPass
        # form -> only the validation call, then silence.
        traf = None
        if _traf_mark is not None:
            try:
                traf = bot.forwarder_activity_since(_traf_mark)
            except Exception:
                traf = None
        if traf is not None:
            log.info(f"[PROFILE][TRAFFIC] t={elapsed:.0f}s conns={traf['connections']} "
                     f"hosts={traf['distinct_hosts']} top={traf['hosts'][:8]}")
        if norm is None:
            log.info(f"[PROFILE] capture_source=none t={elapsed:.0f}s (blind; retrying for the lobby)")
            time.sleep(POLL)
            continue
        on_profile = _profile_settings_visible(norm)
        home = _home_visible(norm)
        ww, hh = norm.size
        rx0, ry0, rx1, ry1 = PROFILE_NICK_ERROR_REGION
        crop = norm.crop((int(rx0 * ww), int(ry0 * hh), int(rx1 * ww), int(ry1 * hh)))
        a = np.asarray(crop.convert("RGB")).astype(np.int16)
        R, G, B = a[:, :, 0], a[:, :, 1], a[:, :, 2]
        red_frac = float(((R >= 125) & (R > G + 28) & (R > B + 28)).mean())
        ocr = _ocr_norm_crop(norm, PROFILE_NICK_ERROR_REGION)
        ocr_hit = next((t for t in PROFILE_CONFLICT_OCR_TERMS if t in ocr), None)
        st = detect_registration_state(norm, use_history=False).state.value
        log.info(f"[PROFILE] capture_source={src} t={elapsed:.0f}s state={st} on_profile={on_profile} "
                 f"home={home} red_frac={red_frac:.3f} conflict_ocr={ocr_hit!r}")
        # ACCEPTED: reached the HOME/lobby (advanced off the profile form). This is the
        # definitive positive signal. The home promo ("Don't show this again...") ONLY
        # appears on the lobby, and PrintWindow reads it reliably even when the animated
        # home is otherwise hard to capture -> treat state 'promo' as reached-home.
        if home or st == "promo" or ((not on_profile) and st == "completed"):
            log.info(f"[PROFILE] nickname_result=accepted (reached home/lobby; signal={'home' if home else st})")
            return "accepted"
        # REJECTED (fast, when visible): the classifier's dedicated username_unavailable
        # screen, or an OCR conflict term on the profile form.
        if st == "username_unavailable" or (on_profile and ocr_hit):
            log.info(f"[PROFILE] nickname_result=rejected (state={st} ocr={ocr_hit!r})")
            return "rejected"
        # REJECTED (operator's rule): still on the profile FORM after the settle window ->
        # it did NOT advance to home -> the name was taken (transient popup, no advance).
        if on_profile and elapsed >= SETTLE:
            saw_not_home_after_settle = True
        time.sleep(POLL)
    if saw_not_home_after_settle:
        log.info("[PROFILE] nickname_result=rejected (did NOT reach home; still on the profile form after "
                 "Confirm -> name taken)")
        return "rejected"
    log.info("[PROFILE] nickname_result=unknown (never got a clear home/profile frame; capture blind)")
    return "unknown"


def run_profile_settings_stage(animator_id=None, submit=False, max_nickname_retries=3):
    """Live-geometry 'Profile Settings' stage on the CURRENT open session (no restart,
    no new email). Uses the DASHBOARD-provided nickname (preferred_username) and avatar
    (preferred_avatar_key -> _avatar_slot_frac tile). COUNTRY IS FIXED HERE and is NEVER
    clicked. If submit=False, fills nickname + avatar then STOPS before Confirm (verify).
    If submit=True, clicks Confirm and, on a TAKEN nickname, reports it to the dashboard
    (mark_nickname_unavailable), waits for a new one (wait_for_profile_setup_values), and
    RETRIES only this profile stage (same avatar unless the dashboard sends a new one) --
    without restarting the whole registration. Each target is WindowFromPoint-verified;
    capture is best-effort. Leaves ClubGG open."""
    import pyautogui  # noqa: F401
    import ctypes
    from ctypes import wintypes
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    log.info("[PROFILE] === Profile Settings stage (dashboard-driven; live geometry) ===")

    bot.restore_clubgg_window()
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[PROFILE] no running ClubGG window; leave it open on Profile Settings and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = bot.get_clubgg_window_handle()

    ckpt = read_checkpoint()
    aid = animator_id or ckpt.get("animator_id")
    animator = bot.fetch_animator(aid) if aid else None
    if not animator:
        try:
            animator, _s = bot.load_diagnostic_animator(aid)
        except Exception:
            animator = None
    if not animator:
        log.error("[PROFILE] could not load animator")
        return {"success": False, "error": "no_animator"}
    pv = bot.get_profile_setup_values(animator)
    nickname = pv.get("preferred_username") or bot.get_dashboard_nickname(animator)
    avatar_key = pv.get("preferred_avatar_key") or "avatar_01"
    if not nickname:
        log.error("[PROFILE] no preferred_username on the dashboard; cannot fill nickname. Stopping.")
        return {"success": False, "error": "no_nickname"}
    log.info(f"[PROFILE] preferred_username={nickname!r} preferred_avatar_key={avatar_key!r} submit={submit}")

    def _type_nickname(nick):
        """Click the nickname field, CLEAR it, and type `nick`. Country is FIXED -> NEVER
        clicked. Returns the current window region."""
        bot.force_clubgg_foreground()
        time.sleep(0.4)
        region = bot.get_clubgg_region()
        rect = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(int(hwnd), ctypes.byref(rect))
        log.info(f"[PROFILE] window_rect=({rect.left},{rect.top},{rect.right},{rect.bottom})")
        nick_pt = _geom_point(PROFILE_NICKNAME, region)
        _h, root, _c = _window_root_at_point(*nick_pt)
        log.info(f"[PROFILE] nickname_field={PROFILE_NICKNAME} -> screen={nick_pt} "
                 f"lands_on_clubgg={root == int(hwnd)}")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(nick_pt[0], nick_pt[1], "nickname_field")
        time.sleep(0.3)
        try:
            bot._type_text_into_focused_field(nick)  # Ctrl+A + delete (CLEARS) then types
        except Exception as e:
            log.warning(f"[PROFILE] nickname typing failed: {e}")
        time.sleep(0.4)
        log.info(f"[PROFILE] nickname field CLEARED + typed new name (length={len(nick)})")
        return region

    def _select_avatar(av_key, region):
        """Select the dashboard avatar tile via _avatar_slot_frac (NEVER the country)."""
        av_frac, av_num = _avatar_slot_frac(av_key)
        av_pt = _geom_point(av_frac, region)
        _h, root, _c = _window_root_at_point(*av_pt)
        log.info(f"[PROFILE] avatar_{av_num:02d} (dashboard {av_key}) slot={av_frac} -> screen={av_pt} "
                 f"lands_on_clubgg={root == int(hwnd)}")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(av_pt[0], av_pt[1], f"avatar_{av_num:02d}")
        time.sleep(0.5)
        log.info(f"[PROFILE] selected avatar_{av_num:02d}")
        return av_num

    def _confirm(region):
        cf_pt = _geom_point(PROFILE_CONFIRM, region)
        _h, root, _c = _window_root_at_point(*cf_pt)
        log.info(f"[PROFILE] confirm_button={PROFILE_CONFIRM} -> screen={cf_pt} "
                 f"lands_on_clubgg={root == int(hwnd)}")
        log.info(f"[ACTION] control=profile_confirm click={cf_pt} [SINGLE CLICK]")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(cf_pt[0], cf_pt[1], "profile_confirm")
        time.sleep(2.0)

    # ---- Phase B State detection FIRST (submit mode), BEFORE mark_profile_setup_required.
    #      On the current build NO nickname/profile screen appears -- after Complete Sign Up the
    #      account is created and ClubGG goes straight to home with the username AUTO-assigned from
    #      the email (operator-confirmed; no username-change API). Typing a nickname by locked
    #      geometry into a screen that isn't there used to trigger the 240s nickname_unconfirmed
    #      roadblock that FAILED a created account. Detect here so a State 2 run NEVER routes
    #      through profile_setup_required (contract) -- only a POSITIVELY detected Profile Settings
    #      screen proceeds to type. ----
    if submit:
        _pstate = _detect_profile_or_home(max_seconds=12)
        if _pstate != "profile_settings":
            log.info(f"[PROFILE] no nickname screen detected (state={_pstate}) -> State 2: ClubGG "
                     "auto-assigned the username from the email. Skipping nickname entry + the "
                     "confirm roadblock + profile_setup_required; marking registered "
                     "(nickname_source=auto).")
            try:
                _dismiss_home_promo_action_first()
            except Exception:
                pass
            # accepted=True -> worker marks registered; no_profile_screen flags State 2 so the
            # caller reports nickname_applied=false / nickname_source=auto.
            return {"success": True, "submitted": True, "accepted": True,
                    "no_profile_screen": True, "nickname": nickname}

    # ---- Tell the dashboard this registration has REACHED profile setup (State 1 only: a real
    #      Profile Settings screen was detected above), so it can track us + supply a new nickname
    #      on a conflict. ----
    try:
        bot.mark_profile_setup_required(animator)
        log.info("[PROFILE] dashboard updated -> registration is at profile_setup")
    except Exception as e:
        log.warning(f"[PROFILE] could not update dashboard to profile_setup: {e}")

    # ---- Fill-only (verify) mode: fill nickname + avatar, STOP before Confirm ----
    if not submit:
        region = _type_nickname(nickname)
        av_num = _select_avatar(avatar_key, region)
        log.info(f"[PROFILE] submit=False -> STOP before Confirm. OPERATOR: verify nickname {nickname!r} + "
                 f"avatar_{av_num:02d}. Re-run with --run-profile-submit to Confirm.")
        log.info("[TEST] STOP - leaving ClubGG open (nickname + avatar filled, no Confirm)")
        return {"success": True, "submitted": False, "nickname": nickname, "avatar": avatar_key}

    # ---- Submit + nickname-conflict retry loop. On a taken name we DO NOT re-run
    #      registration: we just CLEAR the nickname field, type the new dashboard name,
    #      and Confirm again. The avatar is selected on the first attempt and re-selected
    #      only if the dashboard sends a NEW avatar. ----
    current_nick = nickname
    current_avatar = avatar_key
    reselect_avatar = True
    for attempt in range(1, max_nickname_retries + 1):
        log.info(f"[PROFILE] === attempt {attempt}/{max_nickname_retries}: nickname={current_nick!r} "
                 f"avatar={current_avatar!r} reselect_avatar={reselect_avatar} ===")
        region = _type_nickname(current_nick)
        if reselect_avatar:
            _select_avatar(current_avatar, region)
            reselect_avatar = False
        _confirm(region)
        result = _profile_nickname_result()
        log.info(f"[PROFILE] nickname_result={result}")
        if result != "rejected":
            # The home promo appears a few seconds after landing on the lobby. Dismiss
            # it NOW (action-first) instead of after the up-to-240 s unknown-wait below
            # -- the operator saw the popup sit there for 4 minutes on 2026-09-17. If
            # the name was in fact rejected (still on Profile Settings) the footer
            # click just re-presses Confirm and the Club-tab tap hits nothing.
            time.sleep(3.0)
            _dismiss_home_promo_action_first()
        if result == "accepted":
            log.info("[PROFILE] nickname ACCEPTED -> profile complete; continue to the next stage")
            log.info("[TEST] STOP - leaving ClubGG open (profile accepted)")
            return {"success": True, "submitted": True, "accepted": True,
                    "nickname": current_nick, "avatar": current_avatar}
        if result == "rejected":
            # DETECTED taken -> notify the dashboard and WAIT for the OPERATOR to type a new
            # nickname himself (client wants full manual control -- no stored spare pool, no
            # AI names). Bot picks up the operator's new name and retries; NO restart.
            log.warning(f"[PROFILE] nickname {current_nick!r} is TAKEN -> notifying dashboard "
                        "(mark_nickname_unavailable) + waiting for the operator to type a new one")
            try:
                bot.mark_nickname_unavailable(animator, attempt=attempt,
                                              max_attempts=max_nickname_retries, nickname=current_nick)
            except Exception as e:
                log.warning(f"[PROFILE] mark_nickname_unavailable failed: {e}")
            latest, values = bot.wait_for_profile_setup_values(animator, rejected_username=current_nick)
            if not values:
                log.error("[PROFILE] timed out waiting for a new preferred_username from the dashboard")
                return {"success": True, "submitted": True, "accepted": False,
                        "reason": "no_new_nickname_timeout", "nickname": current_nick}
            if values.get("profile_already_accepted"):
                log.info("[PROFILE] dashboard indicates profile already advanced past nickname -> accepted")
                return {"success": True, "submitted": True, "accepted": True, "nickname": current_nick}
            animator = latest or animator
            current_nick = values.get("preferred_username") or current_nick
            new_avatar = values.get("preferred_avatar_key")
            if new_avatar and new_avatar != current_avatar:
                current_avatar = new_avatar
                reselect_avatar = True  # dashboard changed the avatar -> re-select it
            log.info(f"[PROFILE] retry: CLEAR nickname field + type new name={current_nick!r} "
                     f"(avatar={current_avatar!r}, reselect={reselect_avatar}); same session, NO restart")
            continue
        # unknown -> capture couldn't decide (the native Unity screen is intermittently
        # unreadable, so we can't SEE 'name already exists' vs the lobby). OPTION 2
        # (client-requested): do NOT guess "accepted". NOTIFY the website immediately so
        # the operator can either supply a NEW nickname (-> retry) or confirm it actually
        # went through (-> accept). If neither arrives in the window, leave it FLAGGED as
        # unconfirmed (accepted=False) -- never a false "registered".
        log.warning("[PROFILE] nickname result UNKNOWN (capture unreadable). Notifying website "
                    "(nickname_unconfirmed) so the operator can choose a new nickname or confirm; "
                    f"waiting up to {UNKNOWN_WAIT_SECONDS}s for a response.")
        try:
            bot.mark_nickname_unconfirmed(animator)
        except Exception as e:
            log.warning(f"[PROFILE] mark_nickname_unconfirmed failed: {e}")
        latest, values = bot.wait_for_profile_setup_values(
            animator, rejected_username=current_nick, deadline=time.time() + UNKNOWN_WAIT_SECONDS)
        if values and values.get("profile_already_accepted"):
            log.info("[PROFILE] operator/screen confirms profile advanced past nickname -> accepted")
            return {"success": True, "submitted": True, "accepted": True, "nickname": current_nick}
        new_name = values.get("preferred_username") if values else None
        if new_name and str(new_name).strip().lower() != str(current_nick).strip().lower():
            animator = latest or animator
            current_nick = new_name
            new_avatar = values.get("preferred_avatar_key")
            if new_avatar and new_avatar != current_avatar:
                current_avatar = new_avatar
                reselect_avatar = True
            log.info(f"[PROFILE] operator supplied a NEW nickname={current_nick!r}; retrying "
                     "(clear field + type new name); NO restart")
            continue
        # No operator response -> do NOT claim registered. Leave it flagged for review.
        log.warning("[PROFILE] no operator response in the window -> leaving account FLAGGED as "
                    "nickname_unconfirmed (NOT marked registered). Operator can resolve on the website.")
        return {"success": True, "submitted": True, "accepted": False,
                "reason": "nickname_unconfirmed", "nickname": current_nick}
    log.warning(f"[PROFILE] exhausted {max_nickname_retries} nickname attempts without acceptance")
    return {"success": True, "submitted": True, "accepted": None, "reason": "max_retries",
            "nickname": current_nick}


def _read_change_nick_verdict(name, since_ts, max_seconds=20):
    """Poll the MITM result file for the p=4 Change-Nickname verdict for `name` submitted
    at/after since_ts. Returns 'accepted' / 'taken' / 'error' / None (no verdict seen).
    Authoritative + pixel-free -- the native client fires POST api.clubggnet.com/ggpass
    p=4 on submit and the addon records a type:'nickname' verdict."""
    t0 = time.time()
    while time.time() - t0 < max_seconds:
        try:
            v = bot.read_nickname_verdict(nickname=name, since_ts=since_ts)
        except Exception:
            v = None
        if v and v.get("verdict"):
            return v.get("verdict")
        time.sleep(1.0)
    return None


def run_change_nickname_sweep(animator_id=None):
    """MOVE-ONLY geometry verification of the POST-REGISTRATION Change-Nickname targets
    (Me tab, nickname pencil, nickname field, Save button). NEVER clicks/types/submits.
    Attaches to the open ClubGG on the home lobby, forces foreground, re-reads the LIVE
    GetWindowRect, moves the cursor to each target one at a time (dwelling for inspection),
    and logs screen + WindowFromPoint + lands_on_clubgg. Run this on a FRESH account's
    screens to pin CHANGE_NICK_* before --change-nickname-submit is trusted."""
    import ctypes
    from ctypes import wintypes
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    u = ctypes.windll.user32

    bot.restore_clubgg_window()
    if not bot.get_clubgg_windows():
        log.error("[CHGNICK_SWEEP] no running ClubGG window; leave it open on home and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())
    bot.force_clubgg_foreground()
    time.sleep(0.6)

    targets = [("me_tab", CHANGE_NICK_ME_TAB), ("nick_pencil", CHANGE_NICK_PENCIL),
               ("nick_field", CHANGE_NICK_FIELD), ("submit", CHANGE_NICK_SUBMIT)]
    results = {}
    log.info("[CHGNICK_SWEEP] MOVE-ONLY. NO click / NO type / NO submit / NO screen change.")
    log.info("[CHGNICK_SWEEP] NOTE: me_tab + pencil are on different screens -- navigate the "
             "operator manually (tap Me, then the pencil) between dwell steps to inspect each.")
    for label, (nx, ny) in targets:
        rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))  # LIVE rect each target
        L, T, R, B = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        W, H = R - L, B - T
        sx, sy = L + int(nx * W), T + int(ny * H)
        try:
            pyautogui.moveTo(sx, sy, duration=0.15)
        except Exception as e:
            log.warning(f"[CHGNICK_SWEEP] {label} moveTo failed: {e}")
        time.sleep(1.8)  # dwell so the operator can visually inspect the cursor
        _h, root, cls = _window_root_at_point(sx, sy)
        lands = (root == hwnd)
        log.info(f"[CHGNICK_SWEEP] {label}: n=({nx:.2f},{ny:.2f}) screen=({sx},{sy}) "
                 f"WindowFromPoint root={root} class={cls!r} lands_on_clubgg={lands}")
        results[label] = {"norm": (nx, ny), "screen": (sx, sy), "lands_on_clubgg": lands}
    log.info("[CHGNICK_SWEEP] DONE (move-only). OPERATOR: confirm each target is centered; "
             "adjust CHANGE_NICK_* in interaction.py if any is off.")
    return {"success": True, "sweep": results}


def run_nickname_change_stage(animator_id=None, submit=False, max_nickname_retries=4):
    """POST-REGISTRATION nickname change on the CURRENT open ClubGG session (home lobby).

    The 2026-10/11 build auto-assigns a nickname at sign-up; this stage changes it to the
    dashboard's preferred_username afterwards on the NATIVE "Change Nickname" screen
    (Me tab -> pencil -> type -> Save). The verdict is read AUTHORITATIVELY off the MITM
    (p=4 submit -> {"result":0}=accepted / NICKNAME_ALREADY_EXISTS=taken), never pixels,
    because CEF capture is unreliable. On a taken name we notify the dashboard
    (mark_nickname_unavailable), wait for the operator's replacement, CLEAR+retype+resubmit
    on the SAME screen (NO re-navigation, NO restart). The first change per account is FREE.

    submit=False -> navigate + type the name, then STOP before Save (operator verifies the
    screen + geometry on a FRESH account). submit=True -> also click Save and read the verdict.
    Leaves ClubGG open. NOT wired into the live worker -- invoke via the CLI flags until the
    geometry is move-only-verified on a fresh account (run_change_nickname_sweep)."""
    import ctypes
    from ctypes import wintypes
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    log.info("[CHGNICK] === Post-registration Change Nickname stage (dashboard-driven) ===")

    if not bool(getattr(bot, "USE_MITM", False)):
        log.warning("[CHGNICK] USE_MITM is OFF -- the p=4 verdict can't be read. The submit will "
                    "fire but acceptance/taken cannot be confirmed. Enable MITM for this stage.")

    bot.restore_clubgg_window()
    if not bot.get_clubgg_windows():
        log.error("[CHGNICK] no running ClubGG window; leave it open on the home lobby and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())

    ckpt = read_checkpoint()
    aid = animator_id or ckpt.get("animator_id")
    animator = bot.fetch_animator(aid) if aid else None
    if not animator:
        try:
            animator, _s = bot.load_diagnostic_animator(aid)
        except Exception:
            animator = None
    if not animator:
        log.error("[CHGNICK] could not load animator")
        return {"success": False, "error": "no_animator"}
    pv = bot.get_profile_setup_values(animator)
    nickname = pv.get("preferred_username") or bot.get_dashboard_nickname(animator)
    if not nickname:
        log.error("[CHGNICK] no preferred_username on the dashboard; cannot change nickname. Stopping.")
        return {"success": False, "error": "no_nickname"}
    log.info(f"[CHGNICK] preferred_username={nickname!r} submit={submit}")

    def _navigate_to_change_nickname():
        """Home lobby -> Me tab -> nickname pencil -> Change Nickname screen. Each target is
        WindowFromPoint-verified; capture is best-effort (CEF often blind)."""
        bot.force_clubgg_foreground()
        time.sleep(0.6)
        region = bot.get_clubgg_region()
        me_pt = _geom_point(CHANGE_NICK_ME_TAB, region)
        _h, root, _c = _window_root_at_point(*me_pt)
        log.info(f"[CHGNICK] me_tab={CHANGE_NICK_ME_TAB} -> screen={me_pt} lands_on_clubgg={root == hwnd}")
        bot.safe_pyautogui_click(me_pt[0], me_pt[1], "me_tab")
        time.sleep(2.0)
        bot.force_clubgg_foreground()
        region = bot.get_clubgg_region()
        pen_pt = _geom_point(CHANGE_NICK_PENCIL, region)
        _h, root, _c = _window_root_at_point(*pen_pt)
        log.info(f"[CHGNICK] nick_pencil={CHANGE_NICK_PENCIL} -> screen={pen_pt} lands_on_clubgg={root == hwnd}")
        bot.safe_pyautogui_click(pen_pt[0], pen_pt[1], "nick_pencil")
        time.sleep(3.0)  # let the Change Nickname screen fully settle before the field click
        return bot.get_clubgg_region()

    def _type_nick(nick, region):
        """Click the nickname field, CLEAR it, type `nick`, and OCR-VERIFY the field holds it.

        The CEF text input needs a moment to take keyboard focus after the click; a type that
        fires too early lands NOWHERE and leaves the auto-nickname in the field (the cause of
        the first live run's miss -- it then submitted the UNCHANGED name and no p=4 fired).
        So: click -> wait for focus -> clear+type -> OCR the native field -> retry on mismatch.
        Only returns once the field reads `nick` (or after 3 tries, proceeding best-effort)."""
        import re as _re
        want = _re.sub(r"[^a-z0-9]", "", str(nick).lower())
        for focus_try in range(1, 4):
            bot.force_clubgg_foreground()
            time.sleep(0.6)
            region = bot.get_clubgg_region() or region
            fld_pt = _geom_point(CHANGE_NICK_FIELD, region)
            _h, root, _c = _window_root_at_point(*fld_pt)
            log.info(f"[CHGNICK] nick_field={CHANGE_NICK_FIELD} -> screen={fld_pt} "
                     f"lands_on_clubgg={root == hwnd} (focus try {focus_try}/3)")
            bot.safe_pyautogui_click(fld_pt[0], fld_pt[1], "nick_field")
            time.sleep(0.8)  # CEF field focus latency -- too short a wait = type lands nowhere
            try:
                bot._type_text_into_focused_field(nick)  # Ctrl+A + delete (CLEARS) then types
            except Exception as e:
                log.warning(f"[CHGNICK] nickname typing failed: {e}")
            time.sleep(0.6)
            # OCR-verify the native field actually shows the typed name before we submit.
            got = ""
            try:
                norm, _m = _capture_clubgg_verified(label="nick_field_verify")
                if norm is not None:
                    got = _re.sub(r"[^a-z0-9]", "", _ocr_norm_crop(norm, CHANGE_NICK_FIELD_OCR_REGION).lower())
            except Exception:
                got = ""
            if want and want in got:
                log.info(f"[CHGNICK] field verified = {nick!r} (ocr={got!r})")
                return region
            log.warning(f"[CHGNICK] field did NOT show {nick!r} after type (ocr={got!r}); "
                        f"re-focusing + retyping (try {focus_try}/3)")
        log.warning(f"[CHGNICK] could not OCR-verify the field holds {nick!r} after 3 tries; "
                    "submitting best-effort (OCR may be misreading the native field)")
        return region

    def _click_submit(region):
        sub_pt = _geom_point(CHANGE_NICK_SUBMIT, region)
        _h, root, _c = _window_root_at_point(*sub_pt)
        log.info(f"[CHGNICK] submit={CHANGE_NICK_SUBMIT} -> screen={sub_pt} lands_on_clubgg={root == hwnd}")
        log.info(f"[ACTION] control=change_nickname_submit click={sub_pt} [SINGLE CLICK]")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(sub_pt[0], sub_pt[1], "change_nickname_submit")
        time.sleep(1.5)

    # ---- Navigate to the Change Nickname screen ----
    region = _navigate_to_change_nickname()

    # ---- Fill-only (verify) mode: type the name, STOP before Save ----
    if not submit:
        region = _type_nick(nickname, region)
        log.info(f"[CHGNICK] submit=False -> STOP before Save. OPERATOR: verify we are on the "
                 f"Change Nickname screen and the field holds {nickname!r}. Re-run with "
                 "--change-nickname-submit to Save.")
        log.info("[TEST] STOP - leaving ClubGG open (nickname typed, no Save)")
        return {"success": True, "submitted": False, "nickname": nickname}

    # ---- Submit + taken-name retry loop (CLEAR+retype+resubmit on the SAME screen) ----
    current_nick = nickname
    taken_names = []  # operator-chosen names that came back taken, oldest first
    for attempt in range(1, max_nickname_retries + 1):
        log.info(f"[CHGNICK] === attempt {attempt}/{max_nickname_retries}: nickname={current_nick!r} ===")
        region = _type_nick(current_nick, region)
        submit_mark = time.time() - 3.0  # small lookback so the submit fired at the click is matched
        _click_submit(region)
        verdict = _read_change_nick_verdict(current_nick, submit_mark, max_seconds=20)
        log.info(f"[CHGNICK] p=4 verdict for {current_nick!r} = {verdict}")

        if verdict == "accepted":
            log.info(f"[CHGNICK] nickname {current_nick!r} ACCEPTED (p=4 result:0) -> change complete")
            try:
                _push_changed_nickname_to_dashboard(animator, current_nick)
            except Exception as e:
                log.warning(f"[CHGNICK] push changed nickname to dashboard failed: {e}")
            # Clear any suggestions we pushed so the card doesn't keep showing a pick-list.
            try:
                _clear_nickname_suggestions(animator)
            except Exception as e:
                log.warning(f"[CHGNICK] clear suggestions failed: {e}")
            log.info("[TEST] STOP - leaving ClubGG open (nickname changed)")
            return {"success": True, "submitted": True, "accepted": True, "nickname": current_nick}

        if verdict in ("taken", "prohibited", "rejected"):
            taken_names.append(current_nick)
            _reason_word = {"taken": "TAKEN (already exists)",
                            "prohibited": "PROHIBITED (not allowed by ClubGG)",
                            "rejected": "REJECTED by ClubGG"}.get(verdict, verdict.upper())
            log.warning(f"[CHGNICK] nickname {current_nick!r} is {_reason_word} -> "
                        "notifying dashboard + waiting for the operator to supply a new one")
            try:
                bot.mark_nickname_unavailable(animator, attempt=attempt,
                                              max_attempts=max_nickname_retries, nickname=current_nick,
                                              reason=verdict)
            except Exception as e:
                log.warning(f"[CHGNICK] mark_nickname_unavailable failed: {e}")
            # After the operator's name comes back taken TWICE, stop asking him to keep
            # typing: generate variations of the names he tried and push them so the card
            # offers a pick-list on the 3rd round (Kelvin's spec: suggest after 2x).
            if len(taken_names) >= 2:
                try:
                    _push_nickname_suggestions(animator, taken_names, n=3)
                except Exception as e:
                    log.warning(f"[CHGNICK] suggestion push failed: {e}")
            latest, values = bot.wait_for_profile_setup_values(animator, rejected_username=current_nick)
            if not values:
                log.error("[CHGNICK] timed out waiting for a new preferred_username from the dashboard")
                return {"success": True, "submitted": True, "accepted": False,
                        "reason": "no_new_nickname_timeout", "nickname": current_nick}
            if values.get("profile_already_accepted"):
                log.info("[CHGNICK] dashboard indicates nickname already accepted -> done")
                return {"success": True, "submitted": True, "accepted": True, "nickname": current_nick}
            animator = latest or animator
            current_nick = values.get("preferred_username") or current_nick
            log.info(f"[CHGNICK] retry: CLEAR field + type new name={current_nick!r} (same screen, NO restart)")
            continue

        # verdict is None (no p=4 seen) or 'error' -> do NOT guess accepted. Most likely the
        # Save click missed (geometry off / paid-gate screen with no Save) or MITM is off.
        log.warning(f"[CHGNICK] NO p=4 verdict captured for {current_nick!r} (verdict={verdict}). The "
                    "Save click may have missed, this may be the paid 'Get Membership' gate (2nd+ "
                    "change), or MITM is off. NOT claiming accepted.")
        return {"success": True, "submitted": True, "accepted": None,
                "reason": "no_verdict", "nickname": current_nick}

    log.warning(f"[CHGNICK] exhausted {max_nickname_retries} attempts without an accepted nickname")
    return {"success": True, "submitted": True, "accepted": None, "reason": "max_retries",
            "nickname": current_nick}


def _push_changed_nickname_to_dashboard(animator, nickname):
    """After the post-registration nickname change is ACCEPTED, tell the dashboard the real
    ClubGG username so 'the website adopts it' (spec point 2). Best-effort; reuses the
    existing complete-registration body shape (clubgg_username + nickname_applied=true)."""
    aid = animator.get("id") if isinstance(animator, dict) else None
    if not aid:
        return False
    try:
        ts = bot.utc_now_iso()
        payload = {
            "animator_id": aid,
            "clubgg_username": nickname,
            "nickname_applied": True,
            "nickname_source": "change_nickname_screen",
            "held_on_nickname": False,  # clear any lingering hold flag in the merged result
            # Carry the live step so bot-api keeps worker_status pinned to 'registered' through
            # personalization (any non-'complete' stage pins it); without it this incremental
            # body let worker_status fall to idle mid-sequence.
            "personalization_stage": "changing_nickname",
            "updated_at": ts,
        }
        r = bot.api_post("complete-registration", payload, retries=2, timeout=15)
        log.info(f"[CHGNICK][DASH] pushed changed nickname -> clubgg_username={nickname!r} (resp ok={bool(r and r.get('success'))})")
        return bool(r and r.get("success"))
    except Exception as e:
        log.warning(f"[CHGNICK][DASH] push failed: {e}")
        return False


def _generate_nickname_variations(taken_names, n=3):
    """Build up to n LIKELY-FREE nickname suggestions as variations of the names the operator
    already tried (Kelvin's spec: keep them close to his intent, not AI-invented). We cannot
    pre-verify availability on the Change Nickname screen (submit == apply), so these are
    best-effort: random enough to usually be free, derived from his own roots."""
    import random, re
    roots = []
    for nm in taken_names:
        root = re.sub(r'[_\-\d]+$', '', str(nm or '').strip())   # drop trailing digits/underscores
        root = re.sub(r'[^A-Za-z0-9]', '', root)
        if len(root) >= 3 and root.lower() not in {r.lower() for r in roots}:
            roots.append(root)
    if not roots:
        base = re.sub(r'[^A-Za-z0-9]', '', str((taken_names or ['player'])[-1]))[:10] or 'player'
        roots = [base]
    taken_lower = {str(t).strip().lower() for t in taken_names}
    # ClubGG nickname rule: 4-12 LETTERS/NUMBERS ONLY (no spaces, no symbols). bot-api drops any
    # suggestion that fails this rule and writes NULL if none survive -- so EVERY candidate must be
    # 4-12 alphanumeric or the whole pick-list silently vanishes. Build within a 12-char budget by
    # trimming the ROOT to leave room for the suffix; never truncate the suffix (cutting it can
    # reproduce a taken name) and never use '_' (a symbol -> rejected).
    MAXLEN = 12
    out = []
    attempts = 0
    while len(out) < n and attempts < 120:
        attempts += 1
        root = random.choice(roots)
        if random.random() < 0.5:
            suf = str(random.randint(10, 9999))
        else:
            suf = random.choice(('x', 'z', 'gg', 'io', 'xo', 'pro', 'hq', 'tv')) + str(random.randint(1, 99))
        root_budget = max(2, MAXLEN - len(suf))
        cand = (root[:root_budget] + suf)[:MAXLEN]
        cl = cand.lower()
        if len(cand) < 4 or not cand.isalnum():
            continue
        if cl in taken_lower or cl in {c.lower() for c in out}:
            continue
        out.append(cand)
    return out


def _push_nickname_suggestions(animator, taken_names, n=3):
    """Push nickname suggestions to the dashboard so the taken-interrupt card offers a pick-list
    on the 3rd round. The operator picks one -> dashboard writes it to preferred_username (same
    write-back as the manual re-entry) -> the bot's poll picks it up. Returns the list pushed."""
    aid = animator.get("id") if isinstance(animator, dict) else None
    if not aid:
        return []
    sugg = _generate_nickname_variations(taken_names, n=n)
    if not sugg:
        return []
    bot.update_animator_fields(aid, nickname_suggestions=sugg, updated_at=bot.utc_now_iso())
    log.info(f"[CHGNICK] {len(taken_names)} names taken -> pushed {len(sugg)} suggestions: {sugg}")
    return sugg


def _clear_nickname_suggestions(animator):
    """Clear the suggestions once a nickname is accepted so the card drops the pick-list."""
    aid = animator.get("id") if isinstance(animator, dict) else None
    if not aid:
        return
    bot.update_animator_fields(aid, nickname_suggestions=None, updated_at=bot.utc_now_iso())


# ── POST-registration AVATAR change (GGPass web picker + MITM avatarId inject) ──────────
AVATAR_PICKER_BACK = (0.055, 0.082)   # "<" back arrow in the web picker header -> returns to Me


def _avatar_picker_up():
    """True if the GGPass web avatar picker is on screen (OCR the tab/label row)."""
    try:
        norm, _m = _capture_clubgg_verified(label="avatar_picker_check")
    except Exception:
        norm = None
    if norm is None:
        return False
    try:
        txt = _ocr_norm_crop(norm, AVATAR_PICKER_OCR_REGION)
    except Exception:
        return False
    return any(t in txt for t in AVATAR_PICKER_TERMS)


def _read_avatar_change_verdict(avatar_no, since_ts, max_seconds=22):
    """Poll MITM_RESULT_FILE for the web avatar-change verdict (PUT /v1/onepass/avatars ->
    204). Returns 'accepted' / 'error' / None (not seen)."""
    deadline = time.time() + max_seconds
    while time.time() < deadline:
        try:
            v = bot.read_avatar_change_verdict(since_ts=since_ts, avatar_id=avatar_no)
            if not v:  # accept an id-agnostic match too (inject may land a different id in the log)
                v = bot.read_avatar_change_verdict(since_ts=since_ts)
        except Exception:
            v = None
        if v and v.get("verdict"):
            return v.get("verdict")
        time.sleep(1.0)
    return None


def _push_avatar_to_dashboard(animator, avatar_key, avatar_no):
    """Tell the dashboard the post-registration avatar change succeeded (best-effort)."""
    aid = animator.get("id") if isinstance(animator, dict) else None
    if not aid:
        return False
    try:
        payload = {"animator_id": aid, "avatar_applied": True,
                   "avatar_source": "change_avatar_screen",
                   "preferred_avatar_key": avatar_key, "clubgg_avatar_no": str(avatar_no),
                   # Keep worker_status pinned to 'registered' through this step (see nickname push).
                   "personalization_stage": "changing_avatar",
                   "updated_at": bot.utc_now_iso()}
        r = bot.api_post("complete-registration", payload, retries=2, timeout=15)
        log.info(f"[CHGAVATAR][DASH] pushed avatar_applied avatar_no={avatar_no} "
                 f"(resp ok={bool(r and r.get('success'))})")
        return bool(r and r.get("success"))
    except Exception as e:
        log.warning(f"[CHGAVATAR][DASH] push failed: {e}")
        return False


def _push_player_id_to_dashboard(animator, player_id):
    """Push the scraped public ClubGG player ID (e.g. '7018-4026') to the dashboard."""
    aid = animator.get("id") if isinstance(animator, dict) else None
    if not aid or not player_id:
        return False
    try:
        payload = {"animator_id": aid, "clubgg_player_id": str(player_id),
                   # Keep worker_status pinned to 'registered' through this step (see nickname push).
                   "personalization_stage": "capturing_player_id",
                   "updated_at": bot.utc_now_iso()}
        r = bot.api_post("complete-registration", payload, retries=2, timeout=15)
        log.info(f"[PLAYERID][DASH] pushed clubgg_player_id={player_id} "
                 f"(resp ok={bool(r and r.get('success'))})")
        return bool(r and r.get("success"))
    except Exception as e:
        log.warning(f"[PLAYERID][DASH] push failed: {e}")
        return False


def run_avatar_change_stage(animator_id=None, submit=False):
    """POST-registration AVATAR change on the CURRENT open ClubGG session (home lobby).

    Me tab -> avatar pencil -> GGPass web picker -> click ANY visible tile -> SCROLL THE
    OUTER PAGE (Apply lives below the grid) -> Apply. The MITM rewrites avatarId to the
    dashboard avatar (resolve_avatar_no(preferred_avatar_key)), so which tile we click does
    not matter. The verdict is read AUTHORITATIVELY off the MITM (PUT /v1/onepass/avatars ->
    204), never pixels. submit=False stops after the picker loads (operator verifies geometry);
    submit=True selects + Applies + reads the verdict. Leaves ClubGG open."""
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    log.info("[CHGAVATAR] === Post-registration Change Avatar stage (dashboard-driven) ===")

    if not bool(getattr(bot, "USE_MITM", False)):
        log.warning("[CHGAVATAR] USE_MITM is OFF -- the avatarId cannot be injected and the 204 "
                    "verdict cannot be read. Enable MITM for this stage.")

    bot.restore_clubgg_window()
    if not bot.get_clubgg_windows():
        log.error("[CHGAVATAR] no running ClubGG window; leave it open on the home lobby and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())

    ckpt = read_checkpoint()
    aid = animator_id or ckpt.get("animator_id")
    animator = bot.fetch_animator(aid) if aid else None
    if not animator:
        try:
            animator, _s = bot.load_diagnostic_animator(aid)
        except Exception:
            animator = None
    if not animator:
        log.error("[CHGAVATAR] could not load animator")
        return {"success": False, "error": "no_animator"}
    pv = bot.get_profile_setup_values(animator)
    avatar_key = pv.get("preferred_avatar_key")
    avatar_no, avatar_ty = bot.resolve_avatar_no(avatar_key)
    if not avatar_no:
        log.error(f"[CHGAVATAR] dashboard avatar_key={avatar_key!r} does not resolve to a catalog "
                  "avatar_no; cannot inject the avatar. Stopping (set a real avatar on the dashboard).")
        return {"success": False, "error": "no_avatar_no", "avatar_key": avatar_key}
    log.info(f"[CHGAVATAR] preferred_avatar_key={avatar_key!r} -> avatar_no={avatar_no} submit={submit}")

    # ---- Navigate: Me tab -> avatar pencil -> wait for the web picker ----
    bot.force_clubgg_foreground()
    time.sleep(0.6)
    region = bot.get_clubgg_region()
    me_pt = _geom_point(CHANGE_NICK_ME_TAB, region)
    _h, root, _c = _window_root_at_point(*me_pt)
    log.info(f"[CHGAVATAR] me_tab={CHANGE_NICK_ME_TAB} -> screen={me_pt} lands_on_clubgg={root == hwnd}")
    bot.safe_pyautogui_click(me_pt[0], me_pt[1], "me_tab")
    time.sleep(2.0)
    bot.force_clubgg_foreground()
    region = bot.get_clubgg_region()
    pen_pt = _geom_point(CHANGE_AVATAR_PENCIL, region)
    _h, root, _c = _window_root_at_point(*pen_pt)
    log.info(f"[CHGAVATAR] avatar_pencil={CHANGE_AVATAR_PENCIL} -> screen={pen_pt} lands_on_clubgg={root == hwnd}")
    bot.safe_pyautogui_click(pen_pt[0], pen_pt[1], "avatar_pencil")
    # The GGPass web app loads in the webview; it can take several seconds.
    up = False
    for _ in range(10):
        time.sleep(1.5)
        if _avatar_picker_up():
            up = True
            break
    if not up:
        log.error("[CHGAVATAR] GGPass avatar picker did not appear (OCR). Aborting (geometry/timing). "
                  "Re-run --avatar-sweep to check the avatar pencil coord.")
        return {"success": False, "error": "picker_not_up", "avatar_no": avatar_no}
    log.info("[CHGAVATAR] GGPass avatar picker is up")

    if not submit:
        log.info("[CHGAVATAR] submit=False -> STOP (picker loaded). OPERATOR: verify the avatar grid "
                 "is visible; re-run with --change-avatar-submit to select + Apply.")
        log.info("[TEST] STOP - leaving ClubGG open (avatar picker loaded, no Apply)")
        return {"success": True, "submitted": False, "avatar_no": avatar_no, "avatar_key": avatar_key}

    # ---- Select ANY tile (MITM makes the exact face irrelevant), reveal Apply, Apply ----
    bot.arm_avatar_inject(avatar_no)
    try:
        bot.force_clubgg_foreground()
        tile_pt = _geom_point(AVATAR_FIRST_TILE, bot.get_clubgg_region() or region)
        log.info(f"[CHGAVATAR] selecting first tile {AVATAR_FIRST_TILE} -> screen={tile_pt} (red ring = selected)")
        bot.safe_pyautogui_click(tile_pt[0], tile_pt[1], "avatar_first_tile")
        time.sleep(1.2)
        # Scroll the OUTER page (hover ABOVE the grid box) so Apply comes into view -- the
        # button is NOT inside the avatar grid's own scroll.
        region = bot.get_clubgg_region() or region
        rx, ry, rw, rh = region
        sx = int(rx + rw * AVATAR_OUTER_SCROLL_AT[0])
        sy = int(ry + rh * AVATAR_OUTER_SCROLL_AT[1])
        bot.force_clubgg_foreground()
        pyautogui.moveTo(sx, sy)
        time.sleep(0.3)
        pyautogui.scroll(AVATAR_OUTER_SCROLL_AMOUNT)
        log.info(f"[CHGAVATAR] outer-scrolled {AVATAR_OUTER_SCROLL_AMOUNT} over ({sx},{sy}) "
                 f"n={AVATAR_OUTER_SCROLL_AT} to reveal Apply")
        time.sleep(1.4)
        # Click Apply -> the app fires PUT /v1/onepass/avatars (MITM rewrites avatarId).
        apply_pt = _geom_point(AVATAR_APPLY, bot.get_clubgg_region() or region)
        submit_mark = time.time() - 3.0
        log.info(f"[CHGAVATAR] clicking Apply {AVATAR_APPLY} -> screen={apply_pt}")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(apply_pt[0], apply_pt[1], "avatar_apply")
        verdict = _read_avatar_change_verdict(avatar_no, submit_mark, max_seconds=22)
    finally:
        bot.clear_avatar_inject()
    log.info(f"[CHGAVATAR] avatar PUT verdict = {verdict}")

    if verdict == "accepted":
        try:
            _push_avatar_to_dashboard(animator, avatar_key, avatar_no)
        except Exception as e:
            log.warning(f"[CHGAVATAR] dashboard push failed: {e}")
        # Return to the Me screen (close the web picker via its back arrow).
        try:
            bot.click_relative_to_clubgg(AVATAR_PICKER_BACK[0], AVATAR_PICKER_BACK[1], "avatar picker back")
            time.sleep(1.2)
        except Exception:
            pass
        log.info("[TEST] STOP - leaving ClubGG open (avatar changed)")
        return {"success": True, "submitted": True, "accepted": True,
                "avatar_no": avatar_no, "avatar_key": avatar_key}

    log.warning(f"[CHGAVATAR] NO avatar 204 verdict (verdict={verdict}). The Apply click may have "
                "missed, the outer scroll may not have revealed Apply, or MITM is off. NOT claiming changed.")
    return {"success": True, "submitted": True, "accepted": None, "reason": "no_verdict",
            "avatar_no": avatar_no, "avatar_key": avatar_key}


def run_avatar_change_sweep(animator_id=None):
    """MOVE-ONLY verification of the avatar-change targets (Me tab, avatar pencil, first tile,
    Apply). NEVER clicks/scrolls/changes anything. Mirrors run_change_nickname_sweep so the
    geometry is checked on a fresh account before --change-avatar-submit is trusted."""
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    bot.restore_clubgg_window()
    if not bot.get_clubgg_windows():
        log.error("[AVATAR_SWEEP] no running ClubGG window; leave it open on the Me screen and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())
    bot.force_clubgg_foreground()
    time.sleep(0.6)
    targets = [("me_tab", CHANGE_NICK_ME_TAB), ("avatar_pencil", CHANGE_AVATAR_PENCIL),
               ("first_tile", AVATAR_FIRST_TILE), ("outer_scroll_at", AVATAR_OUTER_SCROLL_AT),
               ("apply", AVATAR_APPLY)]
    log.info("[AVATAR_SWEEP] MOVE-ONLY. NO click / NO scroll / NO screen change.")
    for label, (nx, ny) in targets:
        region = bot.get_clubgg_region()
        px, py = _geom_point((nx, ny), region)
        try:
            pyautogui.moveTo(px, py, duration=0.15)
        except Exception as e:
            log.warning(f"[AVATAR_SWEEP] {label} moveTo failed: {e}")
        time.sleep(1.4)
        _h, root, cls = _window_root_at_point(px, py)
        log.info(f"[AVATAR_SWEEP] {label}: n=({nx:.3f},{ny:.3f}) screen=({px},{py}) "
                 f"root={root} class={cls!r} lands_on_clubgg={root == hwnd}")
    log.info("[AVATAR_SWEEP] done -- adjust CHANGE_AVATAR_PENCIL / AVATAR_* in interaction.py if any is off.")
    return {"success": True}


def _push_personalization_stage(aid, stage):
    """Tell the dashboard which post-registration step is in progress so its derived spinner
    follows it exactly (worker_status stays 'registered' through personalization, so the
    dashboard can't infer the step from it). stage in: changing_nickname | changing_avatar |
    capturing_player_id | complete. Best-effort; never blocks the sequence."""
    if not aid:
        return
    try:
        bot.api_post("complete-registration",
                     {"animator_id": aid, "personalization_stage": stage,
                      "updated_at": bot.utc_now_iso()}, retries=1, timeout=12)
        log.info(f"[PERSONALIZE] stage -> {stage}")
    except Exception as e:
        log.warning(f"[PERSONALIZE] stage push {stage} failed: {e}")


def run_post_registration_personalization(animator_id=None, do_promo=True, do_nickname=True,
                                          do_avatar=True, do_player_id=True):
    """PAID phase orchestrator: on the just-registered (or current open) account, dismiss the
    home promo, change the nickname to the dashboard preferred_username, change the avatar to
    the dashboard preferred_avatar_key, then scrape + push the public ClubGG player ID.
    STRICT ORDER: the nickname must be ACCEPTED before the avatar/player-ID run -- if it is
    taken the stage parks in place for a new name, and if it never resolves the sequence HOLDS
    (avatar + player-ID skipped) rather than personalizing an account with the wrong name.
    Pushes personalization_stage so the dashboard spinner tracks the live step.
    Leaves ClubGG open. Gated into the live flow by POST_REGISTRATION_PERSONALIZE."""
    out = {"success": True, "steps": {}}
    log.info("[PERSONALIZE] === post-registration nickname + avatar + player-ID sequence ===")
    ckpt = read_checkpoint()
    aid = animator_id or ckpt.get("animator_id")
    if do_promo:
        try:
            out["steps"]["promo_dismissed"] = _dismiss_home_promo_action_first()
        except Exception as e:
            log.warning(f"[PERSONALIZE] promo dismiss failed: {e}")
            out["steps"]["promo_dismissed"] = False
    # STRICT ORDER (Kelvin): the nickname must fully COMPLETE before the avatar. If the chosen
    # name is taken, run_nickname_change_stage parks IN PLACE on the Change Nickname screen and
    # waits for a new name; we only advance to the avatar once the nickname is ACCEPTED. If it
    # never resolves (timeout / unconfirmed), we HOLD here and do NOT set the avatar or capture
    # the player ID -- the account stays parked on nickname so we never personalize an account
    # whose name is still wrong. When the operator supplies a name, the stage retries in place.
    nick_accepted = (not do_nickname)  # if the nickname step is disabled, don't block downstream
    if do_nickname:
        _push_personalization_stage(aid, "changing_nickname")
        try:
            nick_result = run_nickname_change_stage(animator_id=animator_id, submit=True)
        except Exception as e:
            log.warning(f"[PERSONALIZE] nickname change failed: {e}")
            nick_result = {"success": False, "error": str(e)}
        out["steps"]["nickname"] = nick_result
        nick_accepted = isinstance(nick_result, dict) and nick_result.get("accepted") is True

    if (do_avatar or do_player_id) and not nick_accepted:
        log.warning("[PERSONALIZE] HOLD: nickname NOT completed (taken/timeout/unconfirmed) -> "
                    "NOT setting avatar or capturing player ID; account stays parked for a nickname")
        if do_avatar:
            out["steps"]["avatar"] = {"skipped": "nickname_incomplete"}
        if do_player_id:
            out["steps"]["player_id"] = None
        out["held_on_nickname"] = True
        # Push held_on_nickname + keep the stage on nickname so the dashboard renders the hold
        # (covers the non-taken holds too, where the nickname_unavailable signals aren't set).
        try:
            bot.api_post("complete-registration",
                         {"animator_id": aid, "personalization_stage": "changing_nickname",
                          "held_on_nickname": True, "updated_at": bot.utc_now_iso()},
                         retries=1, timeout=12)
        except Exception as e:
            log.warning(f"[PERSONALIZE] held_on_nickname push failed: {e}")
        log.info("[PERSONALIZE] sequence HELD at nickname; avatar + player-ID skipped")
        return out

    if do_nickname:
        # Nickname is DONE -> leave the Change Nickname screen (no bottom nav) back to Me so the
        # avatar stage's Me-tab click lands.
        try:
            if bot.get_clubgg_region():
                log.info(f"[PERSONALIZE] returning to Me (back arrow {AVATAR_PICKER_BACK}) before avatar")
                bot.force_clubgg_foreground()
                time.sleep(0.5)
                bot.click_relative_to_clubgg(AVATAR_PICKER_BACK[0], AVATAR_PICKER_BACK[1],
                                             "back to Me (post-nickname)")
                time.sleep(1.5)
        except Exception as e:
            log.warning(f"[PERSONALIZE] back-to-Me nav failed (non-fatal): {e}")
    if do_avatar:
        _push_personalization_stage(aid, "changing_avatar")
        try:
            out["steps"]["avatar"] = run_avatar_change_stage(animator_id=animator_id, submit=True)
        except Exception as e:
            log.warning(f"[PERSONALIZE] avatar change failed: {e}")
            out["steps"]["avatar"] = {"success": False, "error": str(e)}
    if do_player_id:
        _push_personalization_stage(aid, "capturing_player_id")
        try:
            animator = bot.fetch_animator(aid) if aid else None
            pid = bot.scrape_player_id_core(navigate=True)
            out["steps"]["player_id"] = pid
            if pid and animator:
                _push_player_id_to_dashboard(animator, pid)
        except Exception as e:
            log.warning(f"[PERSONALIZE] player-ID scrape/push failed: {e}")
            out["steps"]["player_id"] = None
    _push_personalization_stage(aid, "complete")
    log.info(f"[PERSONALIZE] sequence complete: "
             f"promo={out['steps'].get('promo_dismissed')} "
             f"nickname={(out['steps'].get('nickname') or {}).get('accepted') if isinstance(out['steps'].get('nickname'), dict) else out['steps'].get('nickname')} "
             f"avatar={(out['steps'].get('avatar') or {}).get('accepted') if isinstance(out['steps'].get('avatar'), dict) else out['steps'].get('avatar')} "
             f"player_id={out['steps'].get('player_id')}")
    return out


def run_profile_sweep_diagnostic(animator_id=None):
    """MOVE-ONLY verification of the 'Profile Settings' targets (nickname, country,
    avatar, confirm). NEVER clicks/types/submits/changes the screen. Attaches to the
    open ClubGG, forces foreground, re-reads the LIVE GetWindowRect, moves the cursor to
    each target one at a time (dwelling for visual inspection), and logs screen + cursor
    + WindowFromPoint + lands_on_clubgg. Prints a [PROFILE_SWEEP] summary block."""
    import ctypes
    from ctypes import wintypes
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    u = ctypes.windll.user32

    bot.restore_clubgg_window()
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[PROFILE_SWEEP] no running ClubGG window; leave it open on Profile Settings and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())
    bot.force_clubgg_foreground()
    time.sleep(0.6)

    targets = [("nickname", PROFILE_NICKNAME), ("country", PROFILE_COUNTRY),
               ("avatar", PROFILE_AVATAR), ("confirm", PROFILE_CONFIRM)]
    results = {}
    log.info("[PROFILE_SWEEP] MOVE-ONLY. NO click / NO type / NO submit / NO screen change.")
    for label, (nx, ny) in targets:
        rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))  # LIVE rect each target
        L, T, R, B = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        W, H = R - L, B - T
        sx, sy = L + int(nx * W), T + int(ny * H)
        try:
            pyautogui.moveTo(sx, sy, duration=0.15)
        except Exception as e:
            log.warning(f"[PROFILE_SWEEP] {label} moveTo failed: {e}")
        time.sleep(1.6)  # dwell so the operator can visually inspect the cursor
        cur = _get_cursor_pos()
        _h, root, cls = _window_root_at_point(sx, sy)
        lands = (root == hwnd)
        log.info(f"[PROFILE_SWEEP] {label}: n=({nx:.2f},{ny:.2f}) screen=({sx},{sy}) cursor={cur} "
                 f"moved_ok={cur == (sx, sy)} WindowFromPoint root={root} class={cls!r} lands_on_clubgg={lands}")
        results[label] = {"n": (nx, ny), "screen": (sx, sy), "cursor": cur, "lands": lands}

    log.info("[PROFILE_SWEEP]")
    for label in ("nickname", "country", "avatar", "confirm"):
        r = results[label]
        log.info(f"{label}={r['n']} screen={r['screen']} cursor={r['cursor']} lands_on_clubgg={r['lands']}")
    log.info("[PROFILE_SWEEP] DONE (move-only). No clicks/typing; screen unchanged.")
    return {"success": True, "results": results}


def run_complete_signup_sweep_diagnostic(animator_id=None):
    """MOVE-ONLY geometry discovery for the 'Complete Sign Up' screen. NEVER clicks or
    types (no state change). Re-reads the LIVE GetWindowRect at every step. Two passes:
    (A) centre column x=0.50 down y=0.40..0.70 to locate the country selector row and
    the Complete button; (B) left column x=0.11 y=0.50..0.60 to locate the 18+/T&Cs
    checkbox. Logs each screen point + WindowFromPoint so the operator can pin them."""
    import ctypes
    from ctypes import wintypes
    import pyautogui
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    u = ctypes.windll.user32

    bot.restore_clubgg_window()
    wins = bot.get_clubgg_windows()
    if not wins:
        log.error("[COMPLETE_SWEEP] no running ClubGG window; leave it open on Complete Sign Up and retry")
        return {"success": False, "error": "no_clubgg_window"}
    hwnd = int(bot.get_clubgg_window_handle())
    bot.force_clubgg_foreground()
    time.sleep(0.6)

    def _hover(nx, ny, tag):
        rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))  # LIVE rect every step
        L, T, Rr, Bb = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        W, H = Rr - L, Bb - T
        sx, sy = L + int(nx * W), T + int(ny * H)
        try:
            pyautogui.moveTo(sx, sy, duration=0.12)
        except Exception as e:
            log.warning(f"[COMPLETE_SWEEP] {tag} moveTo failed: {e}")
        time.sleep(0.9)
        cur = _get_cursor_pos()
        _h, root, cls = _window_root_at_point(sx, sy)
        log.info(f"[COMPLETE_SWEEP] {tag} n=({nx:.2f},{ny:.2f}) screen=({sx},{sy}) cursor_now={cur} "
                 f"moved_ok={cur == (sx, sy)} WindowFromPoint root={root} is_clubgg={root == hwnd}")

    log.info("[COMPLETE_SWEEP] MOVE-ONLY. NO click / NO type. Pass A: centre column (country selector + Complete).")
    for i in range(16):
        _hover(0.50, 0.40 + i * 0.02, f"A_y={0.40 + i * 0.02:.2f}")
    log.info("[COMPLETE_SWEEP] Pass B: left column (18+/T&Cs checkbox).")
    for i in range(6):
        _hover(0.11, 0.50 + i * 0.02, f"B_checkbox_y={0.50 + i * 0.02:.2f}")
    log.info("[COMPLETE_SWEEP] DONE (move-only). OPERATOR: report the y centered on (1) the country "
             "selector bar, (2) the Complete button, and the (x,y) centered on (3) the checkbox.")
    return {"success": True}


def _best_effort_wait_for(target_states, max_wait, tag):
    """Wait up to max_wait for one of target_states, polling capture BEST-EFFORT.
    NEVER gates: always returns after detecting the state OR the timeout, and reports
    which happened. Capture failure does not stop the flow."""
    t0 = time.time()
    seen = None
    while time.time() - t0 < max_wait:
        norm, _m = _fast_capture()
        if norm is not None:
            r = detect_registration_state(norm, use_history=False)
            seen = r.state
            if r.state in target_states:
                log.info(f"[FULL] {tag}: detected {r.state.value} (conf={r.confidence:.2f}) "
                         f"after {time.time()-t0:.0f}s")
                return True, r.state
        time.sleep(1.0)
    log.info(f"[FULL] {tag}: not detected within {max_wait:.0f}s (last={seen and seen.value}); "
             "PROCEEDING action-first anyway (capture is best-effort, not a gate)")
    return False, seen


def _clear_stale_local_system_proxy():
    """If the WinINET system proxy points at a local 127.0.0.1 forwarder (left over from
    a previously-KILLED run that never restored it), disable it -- otherwise ClubGG's
    startup routes through a dead forwarder and shows 'Connection failed'. Safe: the
    deferred-proxy flow re-enables the LIVE forwarder at welcome."""
    try:
        import winreg
        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as rk:
            try:
                enable = winreg.QueryValueEx(rk, "ProxyEnable")[0]
            except FileNotFoundError:
                enable = 0
            try:
                server = winreg.QueryValueEx(rk, "ProxyServer")[0]
            except FileNotFoundError:
                server = ""
        if enable and "127.0.0.1" in str(server):
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_WRITE) as wk:
                winreg.SetValueEx(wk, "ProxyEnable", 0, winreg.REG_DWORD, 0)
                try:
                    winreg.DeleteValue(wk, "ProxyServer")
                except FileNotFoundError:
                    pass
            try:
                bot._wininet_notify_settings_changed()
            except Exception:
                pass
            log.info(f"[FULL] cleared a STALE local system proxy ({server}) left by a prior killed run")
    except Exception as e:
        log.warning(f"[FULL] could not check/clear stale system proxy: {e}")


def _set_dashboard_registration_status(animator_id, status, why, fallback=None):
    """Best-effort dashboard registration_status update (never gates the run).
    `fallback` is tried when the API rejects `status` (e.g. an enum value the
    deployed bot-api does not know yet)."""
    if not animator_id:
        return False
    try:
        r = bot.update_registration_status(animator_id, status)
        ok = bool(r and r.get("success"))
        log.info(f"[DASH] registration_status -> {status} ({why}) ok={ok}")
        if not ok and fallback:
            r = bot.update_registration_status(animator_id, fallback)
            ok = bool(r and r.get("success"))
            log.info(f"[DASH] registration_status -> {fallback} (fallback for {status}) ok={ok}")
        return ok
    except Exception as e:
        log.warning(f"[DASH] registration_status -> {status} failed: {e}")
        return False


def _mark_registered_on_dashboard(animator, nickname, nickname_applied=True,
                                  nickname_outcome=None, registration_country=None):
    """Finish the registration on the dashboard the way the worker does
    (complete-registration with the ClubGG username/password), falling back to a
    plain registered status. Called once the profile was submitted and not rejected.
    nickname_applied=False (Phase B State 2: no nickname screen) OMITS clubgg_username so
    the dashboard shows the real username as 'unknown' and never overwrites an
    operator-entered value with the chosen (unapplied) name.

    The Phase B outcome + registration_country go in the complete-registration BODY (bot-api
    fbffcd9): complete-registration is the call that cascade-COMPLETES the register_animator task,
    so putting the fields here means they land in bot_tasks.result atomically and the custom-proxy
    flag mirror runs -- instead of the old race where a late complete-task (after the 60s logout
    wait) hit an already-finished task (409) and dropped them."""
    aid = animator.get("id") if isinstance(animator, dict) else None
    if not aid:
        return False
    try:
        ts = bot.utc_now_iso()
        payload = {
            "animator_id": aid,
            "clubgg_password": bot.get_account_password(animator),
            "clubgg_player_id": None,
            "registered_at": ts,
            "updated_at": ts,
            # Pass the gate + mark the task result registered (bot-api afca5a5/fbffcd9).
            "success": True,
            "worker_status": bot.REGISTRATION_STATUS_REGISTERED,
        }
        # Phase B outcome into the body so it reaches bot_tasks.result (and the flag mirror).
        outcome = nickname_outcome if isinstance(nickname_outcome, dict) else {
            "nickname_applied": nickname_applied}
        for k in ("nickname_applied", "nickname_source", "nickname_message",
                  "clubgg_username_guess"):
            if k in outcome:
                payload[k] = outcome[k]
        payload["nickname_applied"] = outcome.get("nickname_applied", nickname_applied)
        # Custom proxy: the country we actually registered under -> bot-api mirrors it onto
        # preferred_flag_code (registration_country primary; proxy_id must be null).
        if registration_country:
            payload["registration_country"] = str(registration_country).lower()
        # Phase B: only report clubgg_username when the chosen nickname was ACTUALLY applied
        # (State 1). In State 2 omit the key entirely -- never the chosen name, never null.
        if payload["nickname_applied"]:
            payload["clubgg_username"] = nickname or animator.get("preferred_username")
        # ClubGG's actual exit country this run (from the decrypted /clientip API, read
        # via the MITM). Lets the dashboard flag a mismatch with the chosen flag.
        try:
            rc = bot.read_registered_country()
            if rc:
                payload["registered_country"] = rc
                log.info(f"[DASH] registered_country={rc}")
        except Exception:
            pass
        r = bot.api_post("complete-registration", payload, retries=2, timeout=15)
        if not (r and r.get("success")):
            log.warning(f"[DASH] complete-registration failed ({r}); falling back to registered status")
        # ALWAYS flip to the terminal 'registered' status (not only on failure). Without
        # this, a complete-registration that records registered_country but leaves
        # registration_status 'pending' keeps the animator in the worker's pending queue,
        # so it is re-picked and a later failed retry overwrites the record with
        # needs_attention -- a registered account then looks "needs attention" on the
        # dashboard. Setting the status here guarantees is_pending_status()==False.
        try:
            bot.update_registration_status(aid, bot.REGISTRATION_STATUS_REGISTERED)
        except Exception as e:
            log.warning(f"[DASH] could not set terminal registered status: {e}")
        try:
            bot.update_registration_complete_fields(aid, ts)
        except Exception as e:
            log.warning(f"[DASH] update_registration_complete_fields failed: {e}")
        log.info(f"[DASH] registration marked REGISTERED (nickname={nickname})")
        return True
    except Exception as e:
        log.warning(f"[DASH] mark registered failed: {e}")
        return False


# Post-registration home promo (the WSOP circuit promo). RE-PINNED for the current build
# (live-verified 2026-11-30). The promo is a bottom SHEET:
#   - "Don't show today." is a RADIO at the TOP-LEFT (~0.06/0.213), just under the search bar.
#   - the green "Confirm" button at the BOTTOM (~0.50/0.95) is the WSOP Academy DEEPLINK CTA.
# The OLD code clicked the bottom footer (0.49/0.954) -> on this build that is CONFIRM -> it
# opened the deeplink (external WSOP Academy page in Edge) EVERY run and never set "don't show".
# Correct dismiss = check the TOP radio, then tap a NEUTRAL area ABOVE the sheet to close it.
# NEVER click the bottom Confirm; NEVER the window X (that closes all of ClubGG).
HOME_PROMO_DONT_SHOW_TODAY = (0.06, 0.213)  # "Don't show today." radio (top-left)
HOME_PROMO_DISMISS_ABOVE = (0.70, 0.12)     # neutral header backdrop above the sheet -> taps out
HOME_CLUB_TAB = (0.14, 0.975)               # leftmost bottom-nav tab on the lobby
# OCR gate so we only click when the promo sheet is actually up (never misfire on clean home).
HOME_PROMO_DONT_SHOW_OCR_REGION = (0.0, 0.185, 0.46, 0.245)
HOME_PROMO_DONT_SHOW_TERMS = ("don't show", "dont show", "show today", "show this again")


def _promo_modal_up():
    """True if the home promo bottom-sheet is up -- OCR the 'Don't show today.' control
    (specific to the promo, so it won't false-positive on the clean lobby)."""
    try:
        norm, _m = _capture_clubgg_verified(label="promo_check")
    except Exception:
        norm = None
    if norm is None:
        return False
    try:
        txt = _ocr_norm_crop(norm, HOME_PROMO_DONT_SHOW_OCR_REGION)
    except Exception:
        return False
    return any(t in txt for t in HOME_PROMO_DONT_SHOW_TERMS)


def _dismiss_home_promo_action_first():
    """Dismiss the post-registration home promo WITHOUT triggering its WSOP deeplink.
    This build's promo is a bottom SHEET: the "Don't show today." RADIO is TOP-left
    (HOME_PROMO_DONT_SHOW_TODAY) and the green "Confirm" button (the deeplink CTA) is at the
    BOTTOM. The old code clicked the bottom footer -> that is now Confirm -> it opened the
    external WSOP Academy page every run and never suppressed the promo. Correct flow
    (operator-described + live-verified 2026-11-30): (1) check "Don't show today." (top radio),
    (2) tap a NEUTRAL area ABOVE the sheet to close it. NEVER the bottom Confirm, NEVER the X."""
    # Capture guard: CLUBGG_SKIP_PROMO_DISMISS=1 leaves the promo UP (for geometry capture).
    if os.getenv("CLUBGG_SKIP_PROMO_DISMISS", "0") == "1":
        log.warning("[FULL] promo dismiss SKIPPED (CLUBGG_SKIP_PROMO_DISMISS=1) -- leaving the promo "
                    "on screen for capture; no dismiss click performed")
        return False
    try:
        bot.force_clubgg_foreground()
        time.sleep(0.8)
        hwnd = bot.get_clubgg_window_handle()
        region = bot.get_clubgg_region()
        if not hwnd or not region:
            log.warning("[FULL] promo dismiss: no ClubGG window; skipping")
            return False
        # The promo renders ~12-29s after Complete; wait briefly for the sheet before acting.
        up = False
        for _ in range(8):
            if _promo_modal_up():
                up = True
                break
            time.sleep(1.5)
        if not up:
            log.info("[FULL] promo dismiss: no promo sheet detected (OCR 'Don't show today'); nothing to do")
            return False
        # 1) check "Don't show today." (TOP radio) so the promo is suppressed next time.
        bot.force_clubgg_foreground()
        log.info(f"[FULL] promo dismiss: checking 'Don't show today' radio {HOME_PROMO_DONT_SHOW_TODAY}")
        bot.click_relative_to_clubgg(HOME_PROMO_DONT_SHOW_TODAY[0], HOME_PROMO_DONT_SHOW_TODAY[1],
                                     "promo Don't-show-today radio (top)")
        time.sleep(1.0)
        # 2) tap a NEUTRAL area ABOVE the sheet to close it (taps out). NEVER the bottom Confirm.
        log.info(f"[FULL] promo dismiss: tapping above the sheet {HOME_PROMO_DISMISS_ABOVE} to close it")
        bot.click_relative_to_clubgg(HOME_PROMO_DISMISS_ABOVE[0], HOME_PROMO_DISMISS_ABOVE[1],
                                     "promo dismiss (tap above sheet)")
        time.sleep(1.5)
        # 3) if still up, tap above once more.
        if _promo_modal_up():
            log.info("[FULL] promo still up after first dismiss; tapping above again")
            bot.click_relative_to_clubgg(HOME_PROMO_DISMISS_ABOVE[0], HOME_PROMO_DISMISS_ABOVE[1],
                                         "promo dismiss retry (tap above)")
            time.sleep(1.2)
        # 4) end on the lobby (Club tab); harmless if already there.
        cx, cy = _geom_point(HOME_CLUB_TAB, bot.get_clubgg_region() or region)
        _, root2, _ = _window_root_at_point(cx, cy)
        if root2 == int(hwnd):
            bot.click_relative_to_clubgg(HOME_CLUB_TAB[0], HOME_CLUB_TAB[1], "Club tab (return to lobby)")
            time.sleep(1.0)
        still_up = _promo_modal_up()
        log.info(f"[FULL] promo dismissed (don't-show checked + tapped above); still_up={still_up}")
        return True
    except Exception as e:
        log.warning(f"[FULL] promo dismiss failed: {e}")
        return False


# Set by _preflight_proxy_check for a CUSTOM proxy (proxy_id null) to the proxy's detected exit
# country. Complete Sign Up then registers under THAT country -- the flag FOLLOWS the proxy, it
# never constrains it. Reset at the start of every run_full_registration_test so a prior custom
# run can't leak into a provider run.
_CUSTOM_DETECTED_COUNTRY = None


def _preflight_proxy_check(animator_id, max_rotations=None):
    """Before consuming an email, prove the assigned proxy egresses. For a PROVIDER proxy
    (proxy_id set) the exit country must match the flag -> rotate on mismatch, fail if none.
    For a CUSTOM proxy (proxy_id null) the flag FOLLOWS the proxy: adopt the detected exit
    country as the registration country (stored in _CUSTOM_DETECTED_COUNTRY) and NEVER fail on a
    country 'mismatch'. Returns True if a usable IP was found (or if it can't be checked ->
    never blocks the run on our own error)."""
    global _CUSTOM_DETECTED_COUNTRY
    import requests
    if max_rotations is None:
        max_rotations = int(os.getenv("PREFLIGHT_PROXY_ROTATIONS", "2"))
    animator = None
    try:
        animator = bot.fetch_animator(animator_id) if animator_id else None
    except Exception:
        animator = None
    if not animator:
        try:
            animator, _s = bot.load_diagnostic_animator(animator_id)
        except Exception:
            animator = None
    if not animator:
        log.warning("[PREFLIGHT] could not load animator; skipping proxy IP check")
        return True
    try:
        flag = str((bot.get_dashboard_field_value(animator, bot.PROFILE_FLAG_FIELDS)[0] or "")).lower()
    except Exception:
        flag = ""
    # Custom proxy = no provider row (proxy_id null). For custom, the flag follows the proxy.
    is_custom = not animator.get("proxy_id")
    last_detail = "proxy egress check did not succeed"
    proxy_ip = "?"
    try:
        _cfg = bot.parse_proxy_config(bot.get_proxy_server(animator))
        proxy_ip = (_cfg or {}).get("host") or "?"
    except Exception:
        pass
    for attempt in range(1, max_rotations + 2):
        proxy = bot.get_proxy_server(animator)
        if not proxy:
            log.warning("[PREFLIGHT] animator has no proxy; skipping IP check")
            return True
        try:
            # Normalize the proxy to proper URLs before handing it to requests: a raw
            # host:port:user:pass string is NOT a valid proxy URL and requests fails to
            # parse it (wrongly reading a good proxy as dead). proxy_requests_dict builds
            # http://user:pass@host:port for any supported format.
            proxies = bot.proxy_requests_dict(proxy) or {"http": proxy, "https": proxy}
            r = requests.get(
                "http://ip-api.com/json/?fields=status,country,countryCode,proxy,hosting,query",
                proxies=proxies, timeout=20).json()
            cc = str(r.get("countryCode") or "").lower()
            ok_country = (not flag) or (cc == flag)
            log.info(f"[PREFLIGHT] proxy exit ip={r.get('query')} country={cc} flag={flag} "
                     f"custom={is_custom} country_match={ok_country} hosting={r.get('hosting')} "
                     f"(attempt {attempt})")
            if r.get("status") == "success":
                if is_custom and cc:
                    # CUSTOM proxy: the flag FOLLOWS the proxy. Adopt the real exit country as the
                    # registration country (Complete Sign Up + the result mirror read it) and never
                    # fail on a 'mismatch'. A residential custom proxy in ANY country registers under
                    # that country. (hosting-flagged custom IPs still risk reCAPTCHA at the email
                    # step -- that's a separate concern, logged for info.)
                    _CUSTOM_DETECTED_COUNTRY = cc
                    log.info(f"[PREFLIGHT] custom proxy (proxy_id null) -> adopting detected exit "
                             f"country '{cc}' as the registration country; hosting={r.get('hosting')}")
                    return True
                if ok_country:
                    log.info("[PREFLIGHT] proxy IP OK -> safe to consume an email")
                    return True
                log.warning(f"[PREFLIGHT] provider proxy exit country {cc} != flag {flag}; rotating "
                            "for a matching IP")
                last_detail = (f"proxy exit country {cc.upper() or '?'} != animator flag "
                               f"{flag.upper() or '?'} (IP {r.get('query') or proxy_ip})")
            else:
                last_detail = f"proxy did not egress (ip-api status={r.get('status')}) on IP {proxy_ip}"
        except Exception as e:
            log.warning(f"[PREFLIGHT] proxy egress check failed (attempt {attempt}): {e}")
            last_detail = f"proxy egress check failed on IP {proxy_ip}: {e}"
        if attempt <= max_rotations:
            bot.rotate_proxy_session("pf")
    log.error("[PREFLIGHT] no usable proxy IP after rotations; aborting BEFORE consuming an email "
              "(check the proxy/country pool)")
    bot.mark_needs_attention(
        animator_id,
        f"Proxy pre-flight failed: {last_detail}. Swap to a working {(flag or '?').upper()} IP.")
    return False


def run_full_registration_test(animator_id=None, task_id=None):
    """SINGLE continuous end-to-end registration on ONE fresh email, run FAST so the
    GGPass signup token cannot expire. All stages use the LOCKED operator-verified
    geometry; capture is best-effort and NEVER gates an action.

    Join -> Email -> Next -> fresh OTP (auto-submits) -> Passkey 'Use password' ->
    Password -> Confirm -> Next. Leaves ClubGG OPEN and reports the final visible
    state (the goal is to learn what screen follows a successful password submit)."""
    import numpy as np  # noqa: F401
    import pyautogui
    from datetime import datetime, timezone
    bot.enable_windows_dpi_awareness()
    bot.ensure_windows_admin()
    # Reset the per-run custom-proxy country so a prior custom run can't leak into this one
    # (the preflight re-detects it below for a custom proxy).
    global _CUSTOM_DETECTED_COUNTRY
    _CUSTOM_DETECTED_COUNTRY = None
    log.info("[FULL] === CONTINUOUS end-to-end registration (one fresh email, action-first) ===")

    # ---- PRE-FLIGHT: the RDP session MUST be interactively attached (mouse can move)
    #      or clicks won't land -- abort BEFORE consuming a fresh email/session. ----
    sw, sh = pyautogui.size()
    tx, ty = sw // 2, sh // 2
    before = _get_cursor_pos()
    try:
        pyautogui.moveTo(tx, ty, duration=0.1)
    except Exception as e:
        log.error(f"[FULL] PRE-FLIGHT: moveTo raised {e}; aborting before consuming an email")
        return {"success": False, "stage": "preflight", "reason": "movete_error"}
    time.sleep(0.2)
    after = _get_cursor_pos()
    # Interactive if the cursor landed NEAR the target (a few px of 125%-scaling tween
    # rounding is fine). Only a stuck/(0,0) cursor means a non-interactive session.
    near = (after != (0, 0) and abs(after[0] - tx) <= 15 and abs(after[1] - ty) <= 15)
    if not near:
        log.error(f"[FULL] PRE-FLIGHT FAILED: mouse did not move to target (before={before} after={after} "
                  f"target={(tx, ty)}). The RDP session is NOT interactively attached, so clicks would not "
                  "land. ABORTING before consuming an email -- re-run while ACTIVELY VIEWING the RDP desktop.")
        return {"success": False, "stage": "preflight", "reason": "session_not_interactive"}
    log.info(f"[FULL] pre-flight OK: mouse interactive (moved {before}->{after}, near target {(tx, ty)}); "
             "safe to consume a fresh email")

    # ---- Clear a STALE local system proxy left by a previously-killed run ----
    # Killed runs never restore the WinINET proxy, leaving it pointed at a dead
    # 127.0.0.1 forwarder -> ClubGG startup then shows "Connection failed". The
    # deferred-proxy flow enables the LIVE forwarder at welcome, so starting with no
    # system proxy is correct.
    _clear_stale_local_system_proxy()

    # ---- PRE-FLIGHT PROXY CHECK: verify the assigned IP egresses and matches the
    #      flag country BEFORE consuming an email. Rotate to a fresh IP (same country)
    #      if the first is dead/wrong. Aborts without spending an email if none work. ----
    bot.PROXY_SESSION_OVERRIDE = None  # start from the dashboard-assigned session
    if os.getenv("PREFLIGHT_PROXY_CHECK", "1") == "1":
        if not _preflight_proxy_check(animator_id):
            return {"success": False, "stage": "preflight_proxy", "reason": "no_usable_proxy_ip"}

    # ---- STAGE 1: launch + email -> verification_code (proven path) ----
    # reCAPTCHA on the email step scores the proxy IP. If the email step cannot reach
    # the code screen (typically a flagged IP), rotate to a FRESH IP in the SAME
    # country (new _session- token) and relaunch. EMAIL_PROXY_ROTATIONS controls how
    # many fresh IPs to try (default 1 -> up to 2 email attempts total).
    # (PROXY_SESSION_OVERRIDE may already be set by the pre-flight check above -> keep it.)
    max_email_attempts = 1 + int(os.getenv("EMAIL_PROXY_ROTATIONS", "1"))
    r1 = None
    for email_attempt in range(1, max_email_attempts + 1):
        r1 = run_email_migration_test(animator_id, reset_session=True)
        if r1.get("success") and r1.get("final_state") == "verification_code":
            break
        if r1.get("final_state") == "email_already_registered":
            break  # email already has a GGPass account -> a fresh IP cannot help; stop retrying
        if email_attempt < max_email_attempts:
            log.warning(f"[FULL] email stage did not reach verification_code "
                        f"(got {r1.get('final_state')}); rotating to a fresh IP in the same "
                        f"country and retrying (attempt {email_attempt + 1}/{max_email_attempts})")
            bot.rotate_proxy_session()
    if not r1 or not r1.get("success") or r1.get("final_state") != "verification_code":
        # DUPLICATE EMAIL: the email already has a GGPass account. Not a proxy/reCAPTCHA problem --
        # report an accurate reason so the operator changes the email instead of swapping the IP.
        if r1 and r1.get("final_state") == "email_already_registered":
            _dup_reason = ("Email already has a GGPass account -- this address is already "
                           "registered. Use a different email for this animator.")
            log.error(f"[FULL] email stage stopped: {_dup_reason}")
            bot.mark_needs_attention(animator_id, _dup_reason)
            return {"success": False, "stage": "email_already_registered",
                    "reason": _dup_reason, "error": _dup_reason, "state": "email_already_registered"}
        log.error(f"[FULL] email stage did not reach verification_code "
                  f"(got {r1.get('final_state') if r1 else None}) after {max_email_attempts} "
                  "attempt(s) incl. IP rotation; stopping")
        # proxy_not_wired already posted its own needs_attention in the launch guard.
        _email_reason = (f"email step never reached the code screen after {max_email_attempts} "
                         "attempt(s) incl. IP rotation (likely GGPass reCAPTCHA blocking this IP)")
        if not (r1 and r1.get("error") == "proxy_not_wired"):
            _pip, _flag = "?", "?"
            try:
                _a = bot.fetch_animator(animator_id) if animator_id else None
                if _a:
                    _pc = bot.parse_proxy_config(bot.get_proxy_server(_a))
                    _pip = (_pc or {}).get("host") or "?"
                    _flag = str((bot.get_dashboard_field_value(_a, bot.PROFILE_FLAG_FIELDS)[0] or "?"))
            except Exception:
                pass
            _email_reason = (
                f"Email step never reached the code screen on IP {_pip} ({_flag.upper()}) after "
                f"{max_email_attempts} attempt(s) — likely GGPass reCAPTCHA blocking this IP. "
                "Swap to a cleaner IP in the same country.")
            bot.mark_needs_attention(animator_id, _email_reason)
        # Carry the specific reason into the result so the worker's fail-task error_message is
        # meaningful (not "email stage: None") -- avoid the word "timed out" so bot-api's
        # cascade doesn't mis-key it as verification_timeout.
        return {"success": False, "stage": "email", "reason": _email_reason,
                "error": _email_reason, "state": r1.get("final_state") if r1 else None}
    log.info("[FULL] stage=email OK -> verification_code")

    ckpt = read_checkpoint()
    aid = animator_id or ckpt.get("animator_id")
    animator = bot.fetch_animator(aid) if aid else None
    if not animator:
        try:
            animator, _s = bot.load_diagnostic_animator(aid)
        except Exception:
            animator = None
    if not animator:
        log.error("[FULL] could not load animator after email stage; stopping")
        return {"success": False, "stage": "otp", "reason": "no_animator"}
    _set_dashboard_registration_status(aid, bot.REGISTRATION_STATUS_PENDING_VERIFICATION,
                                       "verification screen reached; awaiting the dashboard code")
    otp_req = None
    if ckpt.get("otp_requested_at"):
        try:
            otp_req = datetime.fromisoformat(ckpt["otp_requested_at"])
            if otp_req.tzinfo is None:
                otp_req = otp_req.replace(tzinfo=timezone.utc)
        except Exception:
            otp_req = None

    # ---- STAGE 2: email-code verification (Change 2) ----
    # Replaces the old "grab one code, type it, assume success" step with a loop that
    # reports result.verification on the register_animator task (checking_code /
    # code_rejected / code_expired / rate_limited / resend_requested / awaiting_new_code),
    # re-enters a newer code after a rejection, and services the dashboard Resend side
    # task. Acceptance is confirmed by the MITM verify-200 OR the screen advancing, so a
    # valid code never stalls. Happy path (code arrives, types, advances) is unchanged.
    reg = regverify.run_verification(
        bot, animator, task_id, otp_req,
        enter_code_fn=_type_otp_code,
        # Click-and-confirm resend: ClubGG clicks its OWN in-app Resend button (image
        # detection -> coord) so the webview fires /verification-codes/send with its bound
        # session, then we confirm the real send via MITM. Replaces the direct API POST,
        # which GGPass rejects 403 (actiontoken bound to the webview session).
        resend_fn=lambda: _resend_via_click(animator),
        screen_advanced_fn=_code_screen_advanced,
        timeout=int(os.getenv("OTP_WAIT_SECONDS", "360")))
    if not reg.get("accepted"):
        log.error(f"[FULL] email-code verification did not succeed "
                  f"(reason={reg.get('reason')}, attempts={reg.get('attempts')}); stopping")
        # Tell the dashboard the code was never accepted so it leaves 'awaiting code' and
        # shows its verification-timeout / retry panel; then close ClubGG so the next
        # animator starts clean.
        _set_dashboard_registration_status(aid, bot.REGISTRATION_STATUS_VERIFICATION_TIMEOUT,
                                           "no accepted verification code within the wait window")
        try:
            reset_cef_session()
        except Exception:
            bot.kill_clubgg()
        return {"success": False, "stage": "otp", "reason": reg.get("reason") or "no_fresh_code",
                "error": reg.get("error") or "Email-code verification did not succeed"}
    log.info(f"[FULL] email code ACCEPTED (attempts={reg.get('attempts')}, "
             f"via={reg.get('reason')}); proceeding to password")
    # The dashboard leaves "awaiting code" the moment the code is consumed.
    # `password_setup` was added to the dashboard enum on 2026-09-10 ("Code entered -
    # setting password"); the profile stage then moves it to profile_setup_required.
    _set_dashboard_registration_status(aid, bot.REGISTRATION_STATUS_PASSWORD_SETUP,
                                       "code consumed; setting the password",
                                       fallback=bot.REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED)

    # ---- STAGE 3: Passkey -> 'Use password' (LEFT; never the red Next) ----
    _best_effort_wait_for((RegistrationScreen.PASSKEY_PROMPT,), max_wait=12, tag="await_passkey")
    bot.force_clubgg_foreground()
    region = bot.get_clubgg_region()
    up_pt = _geom_point(PASSKEY_USE_PASSWORD, region)
    if up_pt:
        _h, root, _c = _window_root_at_point(*up_pt)
        hwnd = bot.get_clubgg_window_handle()
        log.info(f"[FULL] use_password click={up_pt} lands_on_clubgg={root == (hwnd and int(hwnd))}")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(up_pt[0], up_pt[1], "use_password")
        log.info("[FULL] 'Use password' clicked (LEFT button)")

    # ---- STAGE 4: Password + Confirm + Next (LOCKED verified geometry) ----
    _best_effort_wait_for((RegistrationScreen.PASSWORD_SETUP,), max_wait=12, tag="await_password")
    password = bot.get_account_password(animator)
    if not password:
        log.error("[FULL] no dashboard password; NOT generating one. Stopping (ClubGG open)")
        return {"success": False, "stage": "password", "reason": "no_password"}
    log.info(f"[FULL] password loaded length={len(password)}")
    bot.force_clubgg_foreground()
    region = bot.get_clubgg_region()
    hwnd = bot.get_clubgg_window_handle()
    for frac, label in ((PASSWORD_FIELD_EST, "password_field"), (CONFIRM_FIELD_EST, "confirm_field")):
        pt = _geom_point(frac, region)
        if not pt:
            continue
        _h, root, _c = _window_root_at_point(*pt)
        log.info(f"[FULL] {label} click={pt} lands_on_clubgg={root == (hwnd and int(hwnd))}")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(pt[0], pt[1], label)
        time.sleep(0.35)
        bot._type_text_into_focused_field(password)
        time.sleep(0.4)
        log.info(f"[FULL] {label} typed length={len(password)}")
    npt = _geom_point(PASSWORD_NEXT_EST, region)
    if npt:
        _h, root, _c = _window_root_at_point(*npt)
        log.info(f"[FULL] password_next click={npt} lands_on_clubgg={root == (hwnd and int(hwnd))}")
        bot.force_clubgg_foreground()
        bot.safe_pyautogui_click(npt[0], npt[1], "password_next")
        log.info("[FULL] password Next clicked")

    # ---- STAGE 6: Complete Sign Up (country -> Argentina, T&Cs, Complete) ----
    # Chained immediately so the whole flow finishes FAST, before the signup token can
    # expire (the token dies ~10-15 min after OTP; the earlier Access-Denied failures
    # were from slow manual coordinate discovery, now all locked).
    # Mark the moment BEFORE Complete Sign Up: the GGPass auth/sign-up POST (account
    # creation) fires when "Complete" is clicked in run_complete_signup_stage below. The
    # hard gate later requires an auth/sign-up 201 at/after this mark -- no 201 means GGPass
    # never created the account (e.g. 422 REQUIRED_TNC_AGREEMENT when the T&Cs box isn't
    # actually checked), so we must NOT mark it registered.
    signup_mark = time.time()
    log.info("[FULL] briefly waiting for complete_signup after password Next...")
    _best_effort_wait_for((RegistrationScreen.COMPLETE_SIGNUP,), max_wait=15, tag="await_complete_signup")
    log.info("[FULL] === entering Complete Sign Up stage (country->Argentina, T&Cs, Complete) ===")
    comp = run_complete_signup_stage(animator_id=aid)
    log.info(f"[FULL] complete_signup stage result: {comp}")

    # ---- STAGE 7: Profile Settings (dashboard nickname + avatar -> Confirm) ----
    # Chained immediately so the whole flow finishes FAST -- the Profile Settings screen
    # kicks you off if you linger (that just happened after ~minutes of manual work).
    log.info("[FULL] briefly waiting for Profile Settings after Complete...")
    profile_mark = time.time()
    time.sleep(8.0)
    log.info("[FULL] === entering Profile Settings stage (nickname + avatar + Confirm) ===")
    prof = run_profile_settings_stage(animator_id=aid, submit=True)
    log.info(f"[FULL] profile_settings stage result: {prof}")

    # ---- Phase B: STATE 1 (nickname screen appeared + chosen name applied) vs STATE 2 (no
    # nickname screen -> account kept ClubGG's auto username). Use the AUTHORITATIVE MITM
    # signal (a p=16 nickname verdict), NOT the blind profile capture, which false-positives
    # "accepted" just by reaching home/promo. Report the truth so the dashboard never passes
    # the chosen name off as the real username.
    chosen_nick = (prof.get("nickname") if isinstance(prof, dict) else None) or animator.get("preferred_username")
    try:
        _nv = bot.read_nickname_verdict(since_ts=profile_mark)
    except Exception:
        _nv = None
    nickname_applied = bool(_nv and _nv.get("verdict") == "accepted")
    if nickname_applied:
        nickname_outcome = {"nickname_applied": True, "nickname_source": "nickname_screen",
                            "clubgg_username": (_nv.get("nickname") or chosen_nick)}
    else:
        _email_local = (animator.get("email") or "").split("@")[0]
        nickname_outcome = {
            "nickname_applied": False, "nickname_source": "auto",
            "nickname_message": (f"ClubGG no longer shows a nickname screen during sign-up and "
                                 f"automatically assigned a username based on the account email. "
                                 f"The chosen nickname '{chosen_nick}' was not applied."),
            "clubgg_username_guess": _email_local}
    log.info(f"[FULL][PHASE_B] nickname_applied={nickname_applied} "
             f"source={nickname_outcome['nickname_source']} chosen={chosen_nick!r}")

    # ---- HARD GATE: only mark "registered" if GGPass ACTUALLY created the account ----
    # auth/sign-up -> 201 is classified "created" by _classify_onepass. A failed sign-up
    # (e.g. 422 REQUIRED_TNC_AGREEMENT when the T&Cs/18+ box isn't actually checked) leaves
    # NO account, yet produces the SAME "no nickname screen" picture as a real State-2
    # success -- so vision alone marked non-existent accounts "registered" and they then
    # 401 at login (sdds/uiyug/kashif21900). Require the positive MITM signal first.
    # Contract: clubgg-registration-onepass-contract / clubgg-code-verify-feedback.
    try:
        _created = bot.read_registration_verification_state(since_ts=signup_mark, want={"created"})
    except Exception as _e:
        _created = {"state": "none", "error": str(_e)}
    signup_created = bool(isinstance(_created, dict) and _created.get("state") == "created")
    log.info(f"[FULL][SIGNUP_GATE] auth/sign-up created={signup_created} detail={_created}")

    if isinstance(prof, dict) and prof.get("submitted") and prof.get("accepted") is not False \
            and not signup_created:
        # GGPass never returned auth/sign-up 201 -> the account does NOT exist. Do NOT mark
        # registered (this is exactly the false-registered bug). Flag needs_attention with a
        # specific reason, then log out/close for the next animator.
        log.error("[FULL][SIGNUP_GATE] NOT marking registered: no auth/sign-up 201 captured "
                  "(GGPass did not create the account -- e.g. T&Cs not accepted / sign-up 4xx).")
        try:
            bot.mark_needs_attention(aid, "signup_not_created: GGPass returned no auth/sign-up 201 "
                                     "(account not created; check the T&Cs/18+ checkbox lands on the box)")
        except Exception as e:
            log.warning(f"[FULL][SIGNUP_GATE] mark_needs_attention failed: {e}")
        try:
            reset_cef_session()
            log.info("[FULL] account NOT created; ClubGG closed (session + prefs cleared)")
        except Exception as e:
            log.warning(f"[FULL] logout/close failed ({e}); killing ClubGG")
            bot.kill_clubgg()
        return {"success": False, "stage": "signup", "reason": "signup_not_created",
                "error": ("GGPass did not create the account (no auth/sign-up 201; most likely the "
                          "T&Cs/18+ checkbox was not checked -> 422). NOT marked registered."),
                "signup_created": False}
    elif isinstance(prof, dict) and prof.get("submitted") and prof.get("accepted") is not False:
        # (promo already dismissed inside run_profile_settings_stage, right after Confirm)
        # Pass the Phase B outcome + the custom-proxy country into the complete-registration body
        # so they land in bot_tasks.result atomically (the call that completes the task) and the
        # flag mirror runs -- no late complete-task race.
        _mark_registered_on_dashboard(animator, prof.get("nickname"), nickname_applied=nickname_applied,
                                      nickname_outcome=nickname_outcome,
                                      registration_country=_CUSTOM_DETECTED_COUNTRY)
        # ---- PAID phase: post-registration nickname + avatar + player-ID (opt-in) ----
        # The current build auto-assigns a nickname at State-2 home. When
        # POST_REGISTRATION_PERSONALIZE=1, change it to the dashboard preferred_username,
        # change the avatar to preferred_avatar_key (MITM-injected), and scrape+push the
        # public player ID -- all on the SAME open session, BEFORE the close/logout below.
        # OFF by default so the live worker's behavior is unchanged until this is validated.
        _pz = None
        if os.getenv("POST_REGISTRATION_PERSONALIZE", "0") == "1":
            try:
                _pz = run_post_registration_personalization(animator_id=aid)
                log.info(f"[FULL] personalization result: {_pz.get('steps')}")
            except Exception as e:
                log.warning(f"[FULL] personalization sequence failed (non-fatal): {e}")
        # Single worker: the finished account must not stay open (its auto-login
        # would hijack the next registration). Close ClubGG after a short hold so
        # the operator can still see the lobby; the next run starts from welcome
        # (reset_cef_session also strips the auto-login prefs).
        # OFF by default (0): the operator decides when the finished account closes.
        # Set POST_REGISTRATION_CLOSE_SECONDS=20 (or any >0) to auto-close after
        # marking registered; the next run resets the login prefs regardless.
        hold = float(os.getenv("POST_REGISTRATION_CLOSE_SECONDS", "0"))
        settle = float(os.getenv("POST_REGISTRATION_SETTLE_SECONDS", "5"))
        # Only log out when the whole sequence is truly DONE. If personalization HELD on the
        # nickname (taken name never resolved / timed out), the account is still parked on the
        # Change Nickname screen waiting for the operator's new name -- do NOT log it out.
        held_on_nickname = isinstance(_pz, dict) and bool(_pz.get("held_on_nickname"))
        if hold > 0 and held_on_nickname:
            log.info("[FULL] personalization HELD on nickname -> NOT starting logout countdown; "
                     "leaving the account open for the operator's new name")
        elif hold > 0:
            # Kelvin: confirm everything is settled + done for a few seconds BEFORE the logout
            # countdown begins, so the nickname/avatar/player-ID writes have all landed and the
            # account is genuinely finished -- then count down `hold` seconds and log out.
            log.info(f"[FULL] sequence settled; confirming done for {settle:.0f}s before the "
                     f"{hold:.0f}s logout countdown")
            time.sleep(settle)
            log.info(f"[FULL] confirmed done; logging this account out + closing ClubGG in {hold:.0f}s")
            time.sleep(hold)
            # FULL logout, not just kill: reset_cef_session() kills ClubGG AND clears the
            # Vuplex/CEF session cache + the auto-login PlayerPrefs, so opening ClubGG
            # manually afterwards shows the welcome screen (not the just-created account).
            # kill_clubgg() alone left the session -> a manual open reopened the account.
            try:
                reset_cef_session()
                log.info("[FULL] account logged out + ClubGG closed (session + prefs cleared)")
            except Exception as e:
                log.warning(f"[FULL] logout/close failed ({e}); killing ClubGG")
                bot.kill_clubgg()
            # Tell the dashboard the registered account is now LOGGED OUT, so its Runtime
            # column reflects reality (the bot logs every freshly-registered account out).
            # update_login_status sends worker_status=idle + session_active=false explicitly
            # (so the row reads idle, not bot-api's logout-only "offline" default).
            try:
                bot.update_login_status(aid, "logged_out")
                log.info("[DASH] login_status -> logged_out (post-registration logout)")
            except Exception as e:
                log.warning(f"[DASH] login_status logged_out failed: {e}")
        else:
            log.info("[FULL] registered; leaving ClubGG open (POST_REGISTRATION_CLOSE_SECONDS=0)")
    elif isinstance(prof, dict) and prof.get("accepted") is False:
        # Option 2: the nickname was NOT confirmed accepted (taken, or unreadable). The
        # dashboard is already flagged (nickname_unavailable / nickname_unconfirmed). Do
        # NOT mark registered. Log out + close so an unattended batch rolls on; the operator
        # resolves the flagged account on the website (new name / manual login).
        log.warning(f"[FULL] profile NOT confirmed (reason={prof.get('reason')}); NOT marked registered, "
                    "dashboard left flagged for the operator. Logging out + closing for the next animator.")
        try:
            reset_cef_session()
            log.info("[FULL] account logged out + ClubGG closed (unconfirmed)")
        except Exception as e:
            log.warning(f"[FULL] logout/close failed ({e}); killing ClubGG")
            bot.kill_clubgg()
    log.info("[FULL] SUMMARY: full continuous run reached the Profile Settings submit. "
             f"complete={comp.get('post_complete_states') if isinstance(comp, dict) else comp} "
             f"profile_result={prof.get('accepted') if isinstance(prof, dict) else prof}")
    log.info("[FULL] OPERATOR: what screen is ClubGG visibly showing after the Profile Settings Confirm? "
             "(the goal is to confirm the whole flow end-to-end and reach the screen AFTER profile setup)")
    log.info("[TEST] STOP - leaving ClubGG open")
    result = {"success": True, "complete": comp, "profile": prof, "nickname_outcome": nickname_outcome}
    # Custom proxy: report the country we actually registered under (the proxy's detected exit
    # country) so bot-api mirrors it onto the record (preferred_flag_code) -- record, card and
    # later task payloads then agree with the IP the account is on.
    if _CUSTOM_DETECTED_COUNTRY:
        result["registration_country"] = str(_CUSTOM_DETECTED_COUNTRY).lower()
    return result

