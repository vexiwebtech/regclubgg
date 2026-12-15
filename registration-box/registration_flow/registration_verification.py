"""Registration email-code verification loop (Change 2).

Reports whether the client's entered code was accepted / wrong / expired, and drives the
resend side task -- using the SAME contract as the login verification flow
(docs/login-verification-contract.md) but on the register_animator task, and WITHOUT
flipping the animator row to verification_required (registration keeps its own
registration_status; the dashboard reads result.verification off the task itself).

Detection reads the decrypted MITM onepass capture via
clubgg_bot.read_registration_verification_state() -- join.ggpass.com/v1/onepass/
verification-codes/verify (200 = accepted, 422 UNMATCHED_VERIFICATION_CODE = rejected,
422 EXPIRE* = expired, 429 = rate_limited) and .../send (200 w/ onepassVerificationCodeId
= code_sent). Captured fingerprints + paths: clubgg-registration-onepass-contract memory.

The actual ClubGG interactions (click first code box + type, click the in-app resend,
detect the screen advancing) are passed in as callbacks from interaction.py so all the
pixel/geometry logic stays there.
"""
import time
from datetime import datetime, timezone, timedelta

# Min gap between resends. bot-api enforces 60s and GGPass ~50s; 70s keeps us clear of both.
RESEND_COOLDOWN_SECONDS = 70
# After clicking resend, how long to wait for a code_sent confirmation before giving up.
RESEND_CONFIRM_WINDOW = 25
# A dashboard code older than this (seconds) is ignored as stale.
CODE_MAX_AGE_SECONDS = 600
# Tolerance for clock skew when matching the FIRST code against otp_requested_at.
FIRST_CODE_SKEW_SECONDS = 120


def publish(bot, task_id, state):
    """Report result.verification on the registration task (no animator status flip)."""
    if not task_id:
        return
    payload = {"verification": {**state, "updated_at": datetime.now(timezone.utc).isoformat()}}
    try:
        bot.update_bot_task_status(task_id, "waiting_for_code", result=payload)
    except Exception as e:
        try:
            bot.log.warning(f"[REGVERIFY] publish failed: {e}")
        except Exception:
            pass


def service_resend(bot, animator_id, parent_task_id, resend_fn, on_claim=None):
    """Claim a resend_login_code task parented to THIS register_animator task and trigger the
    resend via the API (resend_fn() -> {ok, code_sent, onepass_id, error}), NOT by clicking
    ClubGG's webview button (coordinate/timing/CEF-overlay issues; CDP unavailable). On a
    confirmed send (code_sent) complete the side task (email_sent=true) and clear the stale
    dashboard code; otherwise fail it. Returns {'ok': bool, 'error': ...} when a matching
    resend task was claimed+serviced, or None when there was none to claim. on_claim() is
    called right after claiming so the caller can publish resend_requested while /send is in
    flight."""
    if not parent_task_id:
        return None
    try:
        tasks = bot.pending_bot_tasks().get("tasks", []) or []
    except Exception:
        return None
    for task in tasks:
        payload = task.get("payload") or {}
        if (task.get("action") != "resend_login_code"
                or task.get("animator_id") != animator_id
                or payload.get("parent_task_id") != parent_task_id):
            continue
        if not bot.claim_bot_task(task["id"]).get("success"):
            continue
        try:
            bot.update_bot_task_status(task["id"], "running")
        except Exception:
            pass
        if on_claim:
            try:
                on_claim()
            except Exception:
                pass
        res = {}
        try:
            res = resend_fn() or {}
        except Exception as e:
            res = {"ok": False, "code_sent": False, "error": str(e)}
        if res.get("code_sent"):
            try:
                bot.complete_bot_task(task["id"], {
                    "verified": True, "verification_status": "confirmed",
                    "email_sent": True, "resend_confirmed": True,
                    "onepass_id": res.get("onepass_id")})
            except Exception:
                pass
            try:
                bot.clear_dashboard_code(animator_id)
            except Exception:
                pass
            return {"ok": True}
        try:
            bot.fail_bot_task(task["id"], f"Resend /send not confirmed ({res.get('error')})")
        except Exception:
            pass
        return {"ok": False, "error": res.get("error")}
    return None


def run_verification(bot, animator, task_id, otp_requested_at, enter_code_fn,
                     resend_fn, screen_advanced_fn, timeout=360):
    """Drive the code loop with full status reporting + resend.

    Callbacks (all provided by interaction.py):
      enter_code_fn(code, click_first_box) -> type the code into ClubGG (auto-submits).
      resend_fn()           -> fire the API-based resend; returns {ok, code_sent, error}.
      screen_advanced_fn()  -> True once ClubGG has moved past the code screen.

    Returns {'accepted': bool, 'reason': str, 'attempts': int}.
    Accepted is confirmed by EITHER the MITM verify-200 verdict OR the screen advancing
    (so a valid code never stalls just because a packet was missed). Only an explicit
    code_rejected / code_expired verdict triggers a re-entry; otherwise, after typing, the
    flow proceeds optimistically exactly as the pre-Change-2 flow did.
    """
    animator_id = animator.get("id")
    log = getattr(bot, "log", None)

    def _say(msg):
        if log:
            try:
                log.info(f"[REGVERIFY] {msg}")
            except Exception:
                pass

    deadline = time.time() + timeout
    # code_sent_at = the moment ClubGG last sent a code (the original when the code screen is
    # reached, reset on each confirmed resend). Stamped on EVERY publish so the dashboard's
    # 70s resend countdown survives state changes (not just reloads); carried unchanged
    # through checking_code/code_rejected/code_expired/resend_requested, reset on
    # awaiting_new_code.
    code_sent_at = datetime.now(timezone.utc).isoformat()
    # Monotonic twin of code_sent_at: the 70s resend cooldown is measured from the moment a
    # code was ACTUALLY sent (screen reached, or a confirmed resend) -- NOT from a rejection.
    # Entering a wrong code does not send a new code, so the cooldown must keep running and
    # the Resend button must stay locked until it elapses. can_resend is derived from this on
    # EVERY publish so a code_rejected/expired verdict can never cut the countdown short.
    code_sent_mono = time.time()

    def _can_resend_now():
        return (time.time() - code_sent_mono) >= RESEND_COOLDOWN_SECONDS

    def _dl_iso():
        # Current window deadline as ISO UTC. The dashboard counts down from this and never
        # computes the window itself; we re-stamp it whenever the window moves.
        return datetime.fromtimestamp(deadline, tz=timezone.utc).isoformat()

    def _resend_at_iso():
        # Absolute instant the Resend button unlocks = last send + cooldown. A single source
        # of truth the dashboard can count down to, immune to reloads and state changes.
        return datetime.fromtimestamp(code_sent_mono + RESEND_COOLDOWN_SECONDS,
                                      tz=timezone.utc).isoformat()

    def _pub(state):
        s = dict(state)
        s.setdefault("code_sent_at", code_sent_at)
        s.setdefault("resend_available_at", _resend_at_iso())
        publish(bot, task_id, s)

    def _mark_accepted():
        # Terminal: publish verification.status="accepted" AND move the task off
        # waiting_for_code to running. The dashboard treats "accepted" as terminal -- it drops
        # the code card, the resend countdown and the "bot stops waiting" deadline the moment it
        # lands. Without this the task sat in waiting_for_code with the stale checking_code object
        # (and its old deadline) all the way through password/profile, so the card kept showing
        # "checking code" and a dead countdown. Best-effort; never raises.
        if not task_id:
            return
        try:
            bot.update_bot_task_status(task_id, "running", result={"verification": {
                "status": "accepted",
                "updated_at": datetime.now(timezone.utc).isoformat()}})
        except Exception:
            pass

    _pub({"status": "awaiting_code", "can_resend": _can_resend_now(), "deadline_at": _dl_iso()})
    # floor: a code is "new" only if its timestamp is strictly after this. Seeded from
    # otp_requested_at (minus skew) so the first code is accepted, then set to each
    # entered code's timestamp so a retry needs a strictly newer code.
    floor_ts = None
    if otp_requested_at is not None:
        floor_ts = otp_requested_at - timedelta(seconds=FIRST_CODE_SKEW_SECONDS)
    attempts = 0
    submitted_at = None
    last_resend_at = 0.0
    last_resend_check = 0.0
    last_code_state = "awaiting_code"  # revert target if a resend never confirms

    while time.time() < deadline:
        # 1) terminal success: screen advanced or MITM verify-200 for the code we submitted
        try:
            if screen_advanced_fn():
                _say("screen advanced past the code step -> accepted")
                _mark_accepted()
                return {"accepted": True, "reason": "screen_advanced", "attempts": attempts}
        except Exception:
            pass
        if submitted_at:
            v = bot.read_registration_verification_state(
                submitted_at, want={"accepted", "code_rejected", "code_expired", "rate_limited"})
            st = v.get("state")
            if st == "accepted":
                _say("MITM verify 200 -> accepted")
                _mark_accepted()
                return {"accepted": True, "reason": "mitm_accepted", "attempts": attempts}
            if st in ("code_rejected", "code_expired", "rate_limited"):
                last_code_state = st
                # A rejection does NOT send a new code, so keep the cooldown running: resend
                # only becomes available once 70s have elapsed since the last real send. This
                # is what stops a "wrong code" from cutting the countdown and unlocking Resend.
                _pub({"status": st, "attempts": attempts,
                      "can_resend": _can_resend_now() and st != "rate_limited",
                      "can_enter_new_code": True})
                _say(f"verdict={st} (attempt {attempts}); awaiting a newer code")
                try:
                    bot.clear_dashboard_code(animator_id)
                except Exception:
                    pass
                submitted_at = None  # stop re-reading this verdict; wait for a fresh code

        # 2) resend side task (API-based): fire /verification-codes/send directly through the
        # account proxy, no webview button click (which fails on coordinate/timing and can't
        # be driven via CDP). Checked at most every 8s; a resend is only fired >= cooldown
        # after the last one (GGPass also enforces its own server-side cooldown).
        if task_id and (time.time() - last_resend_check) >= 8:
            last_resend_check = time.time()
            if (time.time() - last_resend_at) >= RESEND_COOLDOWN_SECONDS:
                rs = service_resend(
                    bot, animator_id, task_id, resend_fn,
                    on_claim=lambda: _pub({"status": "resend_requested", "can_resend": False}))
                if rs is not None:
                    last_resend_at = time.time()
                    if rs.get("ok"):
                        deadline = time.time() + timeout  # fresh code sent -> extend window
                        code_sent_at = datetime.now(timezone.utc).isoformat()  # resend sent a new code
                        code_sent_mono = time.time()  # restart the 70s cooldown from this send
                        _pub({"status": "awaiting_new_code", "can_resend": _can_resend_now(),
                              "deadline_at": _dl_iso()})
                        _say("API resend confirmed (code_sent) -> awaiting_new_code")
                    else:
                        _pub({"status": last_code_state,
                              "message": f"Resend failed: {rs.get('error')}; "
                                         "re-enter the code or try Resend again",
                              "attempts": attempts, "can_resend": True, "can_enter_new_code": True})
                        _say(f"API resend not confirmed ({rs.get('error')}) -> reverted to {last_code_state}")

        # 3) pick up a fresh/newer dashboard code and enter it
        try:
            code, ts = bot.get_current_dashboard_code(animator_id)
        except Exception:
            code, ts = None, None
        if code and ts is not None:
            ts_aware = ts if getattr(ts, "tzinfo", None) else ts.replace(tzinfo=timezone.utc)
            newer = (floor_ts is None) or (ts_aware > floor_ts)
            fresh = (datetime.now(timezone.utc) - ts_aware).total_seconds() <= CODE_MAX_AGE_SECONDS
            if newer and fresh:
                attempts += 1
                deadline = time.time() + timeout  # operator actively working -> extend window
                _say(f"entering code (attempt {attempts}, len={len(str(code).strip())})")
                _pub({"status": "checking_code", "attempts": attempts,
                      "can_resend": False, "deadline_at": _dl_iso()})
                # Mark the submit time BEFORE typing: the code auto-submits on the last
                # digit, so GGPass's verify verdict can land before enter_code_fn even
                # returns. Reading verdicts since this earlier mark avoids missing it.
                submitted_at = time.time()
                try:
                    # first attempt: box already focused, don't re-click; later: refocus
                    enter_code_fn(str(code).strip(), attempts > 1)
                except Exception as e:
                    _say(f"enter_code_fn error: {e}")
                floor_ts = ts_aware
                try:
                    bot.clear_dashboard_code(animator_id)
                except Exception:
                    pass
        time.sleep(3)

    # Final: keep result.verification at the LAST code state (no dedicated terminal value),
    # just set its message to the timeout text so the card can show why. The caller then
    # fails the task with the same text as error_message.
    mins = max(1, int(round(timeout / 60)))
    timeout_msg = f"Verification timed out after {mins} min without an accepted code"
    # Use code_expired (not the last code_rejected) so the dashboard copy doesn't read
    # "code rejected" + a timeout message while the row says verification_timeout.
    _pub({"status": "code_expired", "attempts": attempts, "message": timeout_msg})
    _say("verification window ended without acceptance")
    return {"accepted": False, "reason": "verification_timeout", "attempts": attempts,
            "error": timeout_msg}
