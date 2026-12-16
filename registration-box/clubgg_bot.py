"""
ClubGG Registration Bot â€” CDP (WebView2 Remote Debugging) Edition

Why this rewrite:
  ClubGG is a WebView2 (Chromium) app inside a Win32 shell. It blocks
  synthetic mouse / keyboard input from non-elevated, non-trusted processes
  (PyAutoGUI, Win32 PostMessage, PyWinAuto, UIAutomation â€” all fail).

  The ONLY clean software-only path is to talk to the Chromium engine
  directly via the DevTools Protocol (CDP). We do that by launching ClubGG
  with the env var WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS containing
  `--remote-debugging-port=9222`, then connecting Playwright to the
  exposed CDP endpoint and clicking real DOM elements.

  Fallback: if CDP can't be reached (older WebView2, app overrides args),
  we fall back to PyAutoGUI image clicks so registration can still attempt.

Trigger modes:
  - INSTANT: Supabase Realtime websocket (only NEW animators after start)
  - FALLBACK: HTTP polling every POLL_INTERVAL seconds

Setup:
    pip install -r requirements.txt
    playwright install chromium
"""

import os
import re
import sys
import time
import email
import json
import string
import random
import hashlib
import base64
import socket
import socketserver
import select
import imaplib
import logging
import shutil
import subprocess
import traceback
import threading
import queue
import tempfile
import atexit
import collections
import requests
from datetime import datetime, timezone
from urllib.parse import urlparse, unquote, quote
from dotenv import load_dotenv

load_dotenv()

# â”€â”€ Logging â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Force UTF-8 on the console streams so emoji/box-drawing chars in log strings
# render instead of turning into mojibake (the default Windows console code page
# is cp1252). The file handler is already UTF-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", mode="w", encoding="utf-8"),
    ],
)
log = logging.getLogger("clubgg-bot")

# The bot temporarily sets the Windows system proxy so ClubGG's CEF engine routes
# through the assigned proxy. Python's `requests` would otherwise pick up that
# same registry proxy (via getproxies()) and tunnel the bot's own dashboard/API
# calls through the residential proxy too. Neutralize auto-detection for this
# process: explicit-proxy calls (verify_proxy_egress passes proxies=) still work,
# and CEF reads the registry in C++ so it is unaffected by this patch.
try:
    import requests.utils as _requests_utils
    _requests_utils.getproxies = lambda: {}
except Exception as _e:
    log.debug(f"could not neutralize requests proxy auto-detection: {_e}")

# â”€â”€ Config â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
API_BASE = os.getenv("API_BASE_URL")
API_KEY = os.getenv("API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("API_KEY")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "5"))
BOT_HEARTBEAT_INTERVAL = float(os.getenv("BOT_HEARTBEAT_INTERVAL", "10"))
REALTIME_RECONNECT_DELAY = float(os.getenv("REALTIME_RECONNECT_DELAY", "2"))
REALTIME_HEARTBEAT_INTERVAL = float(os.getenv("REALTIME_HEARTBEAT_INTERVAL", "20"))
PENDING_TASKS_TIMEOUT = int(os.getenv("PENDING_TASKS_TIMEOUT", "8"))
CLUBGG_EXE_PATH = os.getenv("CLUBGG_EXE_PATH", r"C:\Program Files (x86)\ClubGG\launcher.exe")
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
DEFAULT_PASSWORD_PREFIX = os.getenv("DEFAULT_PASSWORD_PREFIX", "Hero")

# CDP (WebView2 remote debugging)
CDP_PORT = int(os.getenv("CDP_PORT", "9222"))
CDP_HOST = os.getenv("CDP_HOST", "127.0.0.1")
CDP_CONNECT_TIMEOUT = int(os.getenv("CDP_CONNECT_TIMEOUT", "45"))
# ClubGG is CEF (Vuplex), which never exposes the CDP port, so waiting for it is
# ~40s of dead time on every launch/retry. Skip it and go straight to the
# PyAutoGUI path (which waits for the app to be ready itself). Set to 0 only if
# CEF remote debugging is ever actually enabled.
SKIP_CDP_WAIT = os.getenv("SKIP_CDP_WAIT", "1") == "1"
# When skipping the CDP wait, still let ClubGG start and open its first proxied
# connections before the proxy preflight inspects traffic.
CLUBGG_STARTUP_SETTLE_SECONDS = int(os.getenv("CLUBGG_STARTUP_SETTLE_SECONDS", "15"))
DISABLE_PYAUTOGUI_FALLBACK = os.getenv("DISABLE_PYAUTOGUI_FALLBACK", "0") == "1"
REQUIRE_VISIBLE_DESKTOP_FOR_GUI_FALLBACK = os.getenv("REQUIRE_VISIBLE_DESKTOP_FOR_GUI_FALLBACK", "1") == "1"
PROCESS_EXISTING_PENDING = os.getenv("PROCESS_EXISTING_PENDING", "1") == "1"
AUTO_JOIN_AFTER_REGISTRATION = os.getenv("AUTO_JOIN_AFTER_REGISTRATION", "0") == "1"
AUTO_JOIN_AFTER_LOGIN = os.getenv("AUTO_JOIN_AFTER_LOGIN", "1") == "1"
AUTO_LOGOUT_AFTER_JOIN = os.getenv("AUTO_LOGOUT_AFTER_JOIN", "0") == "1"
POST_REGISTRATION_FOLLOWUP_WAIT_SECONDS = int(os.getenv("POST_REGISTRATION_FOLLOWUP_WAIT_SECONDS", "60"))
# ClubGG's email page uses invisible reCAPTCHA; the first Next often returns
# "Captcha verification failed. Please try again." and simply re-clicking Next
# passes. How many times to re-click Next on that message before giving up.
EMAIL_CAPTCHA_MAX_RETRIES = int(os.getenv("EMAIL_CAPTCHA_MAX_RETRIES", "5"))
RESET_WEBVIEW_PROFILE_ON_LOGOUT = os.getenv("RESET_WEBVIEW_PROFILE_ON_LOGOUT", "1") == "1"
ENABLE_IMAP_CODE_POLLING = os.getenv("ENABLE_IMAP_CODE_POLLING", "0") == "1"
USE_DASHBOARD_PROXY = os.getenv("USE_DASHBOARD_PROXY", "1") == "1"
USE_LOCAL_PROXY_FORWARDER = os.getenv("USE_LOCAL_PROXY_FORWARDER", "1") == "1"
# Route ClubGG through a TLS-decrypting MITM (mitmproxy) chained to the assigned proxy,
# so the bot can READ ClubGG's API verdicts (nickname accepted/taken, etc.) off the
# decrypted stream instead of guessing from (blind) pixels. Requires the mitmproxy CA
# installed in the Windows Root store (ops/install_mitm_ca). Replaces the plain
# forwarder when on. See registration_flow/mitm_result_addon.py.
USE_MITM = os.getenv("USE_MITM", "0") == "1"
# Phase 1: verify the proxy actually works and exits in the expected country
# before registering. VERIFY_PROXY_GEO only logs by default; PROXY_GEO_STRICT
# makes a failed/mismatched proxy abort the registration cleanly.
VERIFY_PROXY_GEO = os.getenv("VERIFY_PROXY_GEO", "1") == "1"
PROXY_GEO_STRICT = os.getenv("PROXY_GEO_STRICT", "0") == "1"
# A proxy auth failure leaves WebView2 on a blank page and makes the bot look
# like it is stuck on UI detection. Treat 407/auth rejection as a hard stop.
PROXY_AUTH_STRICT = os.getenv("PROXY_AUTH_STRICT", "1") == "1"
PROXY_GEO_TIMEOUT = int(os.getenv("PROXY_GEO_TIMEOUT", "15"))
ENFORCE_CLUBGG_PROXY_PREFLIGHT = os.getenv("ENFORCE_CLUBGG_PROXY_PREFLIGHT", "1") == "1"
# The provider the project is currently configured to use (e.g. "marsproxies").
# When set, a loaded proxy whose detected provider differs is treated as a stale
# record and the run is aborted instead of testing the wrong proxy.
ACTIVE_PROXY_PROVIDER = os.getenv("ACTIVE_PROXY_PROVIDER", "").strip().lower()
# ClubGG's UI is CEF (Vuplex), which ignores the WebView2 --proxy-server switch
# but DOES honor the Windows (WinINET) system proxy. So to actually route ClubGG
# through the assigned proxy we temporarily point the system proxy at our local
# auth-forwarder while ClubGG runs, then restore it. The bot's own Python HTTP is
# immunized separately so only ClubGG (CEF) uses it.
CLUBGG_USE_SYSTEM_PROXY = os.getenv("CLUBGG_USE_SYSTEM_PROXY", "1") == "1"
# The local endpoint (host:port) ClubGG was last pointed at for proxying. Used by
# the routing proof to confirm ClubGG actually connected through our forwarder.
LAST_WEBVIEW_PROXY_ENDPOINT = None
# When set, the "_session-<token>" in every resolved proxy URL is rewritten to this
# value, so the SAME country pool hands out a DIFFERENT residential IP. Used to
# rotate away from a reCAPTCHA-flagged IP without touching the dashboard. Cleared
# per run; set via rotate_proxy_session().
PROXY_SESSION_OVERRIDE = None


def rotate_proxy_session(tag="rot"):
    """Pick a fresh proxy session token so the next launch gets a new IP in the same
    country. Returns the token. Takes effect on the next get_proxy_server() call."""
    global PROXY_SESSION_OVERRIDE
    import uuid
    PROXY_SESSION_OVERRIDE = f"{tag}{uuid.uuid4().hex[:12]}"
    log.info(f"   proxy session rotated -> _session-{PROXY_SESSION_OVERRIDE} (new IP, same country)")
    return PROXY_SESSION_OVERRIDE


def _apply_proxy_session_override(proxy_server):
    """Rewrite the _session-<token> in a proxy URL to PROXY_SESSION_OVERRIDE (no-op
    when unset or when the URL carries no session token)."""
    if not proxy_server or not PROXY_SESSION_OVERRIDE:
        return proxy_server
    new, n = re.subn(r"(_session-)[A-Za-z0-9]+", r"\g<1>" + PROXY_SESSION_OVERRIDE, proxy_server, count=1)
    return new if n else proxy_server


# Do not treat the profile flag/country as the proxy routing country by default.
# Mars-style proxies need their own country-specific endpoint/credentials; unlike
# Bright Data usernames, the bot cannot rewrite a plain proxy URL into a country.
ALLOW_PROFILE_FLAG_AS_PROXY_COUNTRY = os.getenv("ALLOW_PROFILE_FLAG_AS_PROXY_COUNTRY", "0") == "1"
# Country/flag selection is part of the ClubGG profile identity and is separate
# from proxy routing. Keep it on by default; use SKIP_COMPLETE_SIGNUP_COUNTRY=1
# only for emergency calibration runs.
SELECT_COMPLETE_SIGNUP_COUNTRY = os.getenv("SKIP_COMPLETE_SIGNUP_COUNTRY", "0") != "1"
MANUAL_CODE_ENTRY = os.getenv("MANUAL_CODE_ENTRY", "0") == "1"
MANUAL_EMAIL_ENTRY_ON_FAILURE = os.getenv("MANUAL_EMAIL_ENTRY_ON_FAILURE", "1") == "1"
VERIFICATION_CODE_TIMEOUT_SECONDS = int(os.getenv("VERIFICATION_CODE_TIMEOUT_SECONDS", "60"))
PROFILE_SETUP_TIMEOUT_SECONDS = int(os.getenv("PROFILE_SETUP_TIMEOUT_SECONDS", "900"))
PROFILE_SETUP_POLL_SECONDS = float(os.getenv("PROFILE_SETUP_POLL_SECONDS", "10"))
CLICK_DONT_SHOW_AGAIN = os.getenv("CLICK_DONT_SHOW_AGAIN", "1") == "1"
CLICK_ME_AFTER_REGISTRATION = os.getenv("CLICK_ME_AFTER_REGISTRATION", "1") == "1"
CLICK_PROFILE_AFTER_ME = os.getenv("CLICK_PROFILE_AFTER_ME", "1") == "1"
SCRAPE_PLAYER_ID_AFTER_REGISTRATION = os.getenv("SCRAPE_PLAYER_ID_AFTER_REGISTRATION", "1") == "1"
PLAYER_ID_OCR_DEBUG = os.getenv("PLAYER_ID_OCR_DEBUG", "1") == "1"
PYAUTO_AFTER_JOIN_DELAY = float(os.getenv("PYAUTO_AFTER_JOIN_DELAY", "4"))
PYAUTO_AFTER_EMAIL_CLICK_DELAY = float(os.getenv("PYAUTO_AFTER_EMAIL_CLICK_DELAY", "1"))
PYAUTO_AFTER_EMAIL_PASTE_DELAY = float(os.getenv("PYAUTO_AFTER_EMAIL_PASTE_DELAY", "3"))
PYAUTO_AFTER_NEXT_DELAY = float(os.getenv("PYAUTO_AFTER_NEXT_DELAY", "3"))
PYAUTO_AFTER_MANUAL_CODE_DELAY = float(os.getenv("PYAUTO_AFTER_MANUAL_CODE_DELAY", "5"))
PYAUTO_AFTER_LOGIN_SIGNIN_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_SIGNIN_DELAY", "2"))
PYAUTO_AFTER_LOGIN_EMAIL_PASTE_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_EMAIL_PASTE_DELAY", "2"))
PYAUTO_AFTER_LOGIN_PASSWORD_PASTE_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_PASSWORD_PASTE_DELAY", "2"))
PYAUTO_AFTER_LOGIN_SUBMIT_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_SUBMIT_DELAY", "8"))
PYAUTO_AFTER_CLUB_STEP_DELAY = float(os.getenv("PYAUTO_AFTER_CLUB_STEP_DELAY", "2"))
PYAUTO_AFTER_CLUB_FINAL_DELAY = float(os.getenv("PYAUTO_AFTER_CLUB_FINAL_DELAY", "5"))
PLAYER_ID_SCRAPE_DELAY = float(os.getenv("PLAYER_ID_SCRAPE_DELAY", "3"))
POST_REGISTRATION_HOLD_SECONDS = int(os.getenv("POST_REGISTRATION_HOLD_SECONDS", "60"))
PYAUTO_TEXT_METHOD = os.getenv("PYAUTO_TEXT_METHOD", "paste").lower()
PYAUTO_PASSWORD_TEXT_METHOD = os.getenv("PYAUTO_PASSWORD_TEXT_METHOD", "type").lower()
PYAUTO_COUNTRY_TEXT_METHOD = os.getenv("PYAUTO_COUNTRY_TEXT_METHOD", "paste").lower()
PYAUTO_TYPE_INTERVAL = float(os.getenv("PYAUTO_TYPE_INTERVAL", "0.12"))
MINIMIZE_CONSOLE_FOR_PYAUTOGUI = os.getenv("MINIMIZE_CONSOLE_FOR_PYAUTOGUI", "0") == "1"
AI_SCREEN_BACKUP_ENABLED = os.getenv("AI_SCREEN_BACKUP_ENABLED", "0") == "1"
AI_SCREEN_BACKUP_MODEL = os.getenv("AI_SCREEN_BACKUP_MODEL", "gpt-4.1-mini")
AI_SCREEN_BACKUP_TIMEOUT = float(os.getenv("AI_SCREEN_BACKUP_TIMEOUT", "12"))
AI_SCREEN_BACKUP_MIN_INTERVAL = float(os.getenv("AI_SCREEN_BACKUP_MIN_INTERVAL", "10"))
AI_SCREEN_BACKUP_KEY = os.getenv("OPENAI_API_KEY", "")
# Use the multi-signal OpenCV/OCR model as the registration state authority.
# In strict mode, low-confidence model results become "unknown" instead of
# falling through to the older single-template classifier.
USE_SCREEN_MODEL_CLASSIFIER = os.getenv("USE_SCREEN_MODEL_CLASSIFIER", "1") == "1"
SCREEN_MODEL_STRICT = os.getenv("SCREEN_MODEL_STRICT", "1") == "1"
SCREEN_MODEL_MIN_CONFIDENCE = float(os.getenv("SCREEN_MODEL_MIN_CONFIDENCE", "0.65"))

ELEVATION_MARKER_ARG = "--clubgg-admin-relaunch"

HEADERS = {
    "Content-Type": "application/json",
    "apikey": API_KEY,
    "Connection": "close",
}

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCREENSHOTS_DIR = os.path.join(SCRIPT_DIR, "screenshots")
LOGIN_SCREENSHOTS_DIR = os.path.join(SCREENSHOTS_DIR, "login")
CLUB_SCREENSHOTS_DIR = os.path.join(SCREENSHOTS_DIR, "club")
DEBUG_SCREENS_DIR = os.path.join(SCRIPT_DIR, "debug_screens")
WORKER_MODE = os.getenv("WORKER_MODE", "all").strip().lower()
VALID_WORKER_MODES = {"all", "registration", "session"}

task_queue = queue.Queue()
stats = {
    "started": datetime.now().isoformat(),
    "registered": 0,
    "failed": 0,
    "total_attempts": 0,
    # Phase 0 instrumentation: which automation path actually runs in production
    "cdp_attempts": 0,
    "cdp_success": 0,
    "pyauto_attempts": 0,
    "pyauto_success": 0,
}
SCREEN_CLASSIFIER_LAST_STATE = None
SCREEN_CLASSIFIER_LAST_AI_AT = 0
SCREEN_CLASSIFIER_AI_CACHE = {}
REGISTRATION_STATUS_PENDING_EMAIL = "pending_email"
REGISTRATION_STATUS_PENDING_VERIFICATION = "pending_verification"
REGISTRATION_STATUS_PASSWORD_SETUP = "password_setup"  # code consumed; password/profile in progress
REGISTRATION_STATUS_USERNAME_REQUIRED = "username_required"
REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED = "profile_setup_required"
REGISTRATION_STATUS_NICKNAME_UNAVAILABLE = "nickname_unavailable"
# Option 2 (client-requested): when the bot CANNOT confirm the nickname was accepted
# within ~10s (ClubGG's screen is intermittently unreadable), it does NOT guess
# "registered". It flags THIS so the website shows a "couldn't confirm - choose a new
# nickname / keep it" prompt. Distinct from _UNAVAILABLE (which asserts taken).
REGISTRATION_STATUS_NICKNAME_UNCONFIRMED = "nickname_unconfirmed"
REGISTRATION_STATUS_PROFILE_SETUP_TIMEOUT = "profile_setup_timeout"
REGISTRATION_STATUS_VERIFICATION_TIMEOUT = "verification_timeout"
REGISTRATION_STATUS_REGISTERED = "registered"
# Operator-actionable failure (bot-api renders it as the red "Needs attention" badge +
# toast via registration_status=needs_attention + session_last_error). Used for the
# proxy/IP block paths (pre-flight fail, reCAPTCHA block on the email step,
# proxy_not_wired) so the operator can swap the IP. Reason -> `session_last_error`.
REGISTRATION_STATUS_NEEDS_ATTENTION = "needs_attention"

REGISTRATION_WORKER_STATUS_FALLBACKS = {
    REGISTRATION_STATUS_PENDING_EMAIL: "idle",
    REGISTRATION_STATUS_PENDING_VERIFICATION: "idle",
    REGISTRATION_STATUS_PASSWORD_SETUP: "idle",
    REGISTRATION_STATUS_USERNAME_REQUIRED: "username_required",
    REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED: "profile_setup_required",
    REGISTRATION_STATUS_NICKNAME_UNAVAILABLE: "username_required",
    REGISTRATION_STATUS_NICKNAME_UNCONFIRMED: "username_required",
    REGISTRATION_STATUS_PROFILE_SETUP_TIMEOUT: "idle",
    REGISTRATION_STATUS_VERIFICATION_TIMEOUT: "idle",
    REGISTRATION_STATUS_REGISTERED: "idle",
}
REGISTRATION_CURRENT_TASK_FALLBACKS = {
    REGISTRATION_STATUS_PENDING_EMAIL: None,
    REGISTRATION_STATUS_PENDING_VERIFICATION: None,
    REGISTRATION_STATUS_PASSWORD_SETUP: None,
    REGISTRATION_STATUS_USERNAME_REQUIRED: "username_required",
    REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED: "profile_setup_required",
    REGISTRATION_STATUS_NICKNAME_UNAVAILABLE: "username_required",
    REGISTRATION_STATUS_NICKNAME_UNCONFIRMED: "username_required",
    REGISTRATION_STATUS_PROFILE_SETUP_TIMEOUT: None,
    REGISTRATION_STATUS_VERIFICATION_TIMEOUT: None,
    REGISTRATION_STATUS_REGISTERED: None,
}

REGISTRATION_ACTION = "register_animator"
SESSION_ACTIONS = {"login_animator", "join_club", "enter_club", "logout_animator"}
PENDING_STATUSES = (REGISTRATION_STATUS_PENDING_EMAIL, REGISTRATION_STATUS_PENDING_VERIFICATION)
BOT_TASK_PENDING_STATUSES = ("queued",)
STATE_LOCK = threading.Lock()
BOT_STARTED_AT = None
LOCAL_PROXY_SERVERS = []

# Live traffic seen by the local proxy forwarder. This is the one chokepoint
# every proxied ClubGG connection must pass through, so a non-zero connection
# count is direct proof that ClubGG's engine (CEF, WebView2, whatever) actually
# routed through the assigned proxy -- independent of process-name guessing.
FORWARDER_STATS_LOCK = threading.Lock()
FORWARDER_STATS = {
    "connections": 0,      # total client connections accepted by the forwarder
    "connect_ok": 0,       # CONNECT tunnels the upstream proxy accepted (200)
    "connect_failed": 0,   # CONNECT attempts the upstream rejected (407/etc.)
    "targets": {},         # CONNECT destination host -> count (evidence of who)
}

# Timestamped per-connection log (ring buffer of (monotonic_ts, host)). This is a
# PIXEL-FREE signal: the forwarder is the one chokepoint every proxied ClubGG
# connection passes through, so the sequence/timing of CONNECT targets is visible
# even when the app's rendered output is throttled to black on a headless console.
# Used to detect screen transitions by traffic pattern (e.g. the burst of lobby
# API calls that only fires once a nickname is ACCEPTED and the home loads).
FORWARDER_EVENTS = collections.deque(maxlen=4000)  # (monotonic_ts, host)


def forwarder_mark():
    """Return a marker (monotonic timestamp) to measure traffic AFTER an action."""
    return time.monotonic()


def forwarder_events_since(mark, min_host_len=1):
    """Return the list of (ts, host) connections recorded since `mark`."""
    with FORWARDER_STATS_LOCK:
        return [(t, h) for (t, h) in FORWARDER_EVENTS
                if t >= mark and h and len(h) >= min_host_len]


def forwarder_activity_since(mark):
    """Summarize forwarder traffic since `mark`: total new connections, distinct
    hosts, and per-host counts. The caller compares this against a quiet baseline
    to tell 'advanced to a new screen (burst)' from 'stuck on the same form'."""
    ev = forwarder_events_since(mark)
    hosts = {}
    for _, h in ev:
        hosts[h] = hosts.get(h, 0) + 1
    return {
        "connections": len(ev),
        "distinct_hosts": len(hosts),
        "hosts": sorted(hosts.items(), key=lambda kv: kv[1], reverse=True),
    }


def reset_forwarder_stats():
    with FORWARDER_STATS_LOCK:
        FORWARDER_STATS["connections"] = 0
        FORWARDER_STATS["connect_ok"] = 0
        FORWARDER_STATS["connect_failed"] = 0
        FORWARDER_STATS["targets"] = {}


FORWARDER_TRAFFIC_FILE = os.getenv("FORWARDER_TRAFFIC_FILE", "").strip()


def _forwarder_note_connection(target_host=None):
    with FORWARDER_STATS_LOCK:
        FORWARDER_STATS["connections"] += 1
        if target_host:
            FORWARDER_STATS["targets"][target_host] = (
                FORWARDER_STATS["targets"].get(target_host, 0) + 1
            )
        # Append to the timestamped ring buffer for traffic-pattern detection.
        FORWARDER_EVENTS.append((time.monotonic(), target_host or ""))
    # Optional durable timeline: append every CONNECT (wall-clock + host) to a file
    # so a run's traffic signature survives the process. Correlate with the log's
    # HH:MM:SS. Off unless FORWARDER_TRAFFIC_FILE is set. Best-effort, never fatal.
    if FORWARDER_TRAFFIC_FILE:
        try:
            with open(FORWARDER_TRAFFIC_FILE, "a", encoding="utf-8") as _tf:
                _tf.write(f"{time.strftime('%H:%M:%S')}\t{time.time():.3f}\t{target_host or ''}\n")
        except Exception:
            pass


def _forwarder_note_connect_result(ok):
    with FORWARDER_STATS_LOCK:
        if ok:
            FORWARDER_STATS["connect_ok"] += 1
        else:
            FORWARDER_STATS["connect_failed"] += 1


def forwarder_traffic_summary():
    with FORWARDER_STATS_LOCK:
        targets = sorted(
            FORWARDER_STATS["targets"].items(), key=lambda kv: kv[1], reverse=True
        )
        return {
            "connections": FORWARDER_STATS["connections"],
            "connect_ok": FORWARDER_STATS["connect_ok"],
            "connect_failed": FORWARDER_STATS["connect_failed"],
            "top_targets": targets[:8],
        }

if WORKER_MODE not in VALID_WORKER_MODES:
    log.warning(f"Unknown WORKER_MODE '{WORKER_MODE}'; defaulting to 'all'")
    WORKER_MODE = "all"

# Optional PyAutoGUI fallback
try:
    import pyautogui
    pyautogui.PAUSE = 0.4
    # This worker runs unattended over RDP. The mouse can briefly hit a screen
    # corner during calibrated fallback clicks, which used to abort a good
    # registration attempt. Keep our own window/target checks instead.
    pyautogui.FAILSAFE = False
    PYAUTOGUI_OK = True
    # --- Step-2 operator pause / manual-priority gate (WAIT semantics) -------------------------------
    # Before any OS input, consult liveview\auto_control.json (written by the live-view server when the
    # operator presses Stop/Resume Auto or clicks manually). WAIT, not skip: dropping a click mid-flow
    # would leave a registration/join half-done, so we BLOCK instead.
    #   - auto_paused: block until Resume or the box's 15-min safety clears it.
    #   - manual input within 1.5s: wait out the remainder so the operator's action lands first.
    # Missing/unreadable file => pass through (fail-safe to normal operation). Inert until control is armed
    # (no file is written while LV_ENABLE_CONTROL=0). Only OS input is gated; Playwright/CDP page actions
    # aren't OS input and don't fight the operator's mouse, so they stay ungated. Mirrors the login box.
    _AUTO_CONTROL_PATH = r"C:\Users\Administrator\liveview\auto_control.json"
    _AUTO_YIELD_SECONDS = 1.5
    _ag_cache = {"ts": 0.0, "data": None}
    def _ag_read():
        now = time.time()
        if now - _ag_cache["ts"] < 0.2:   # cache the file read ~5x/sec so gating stays cheap
            return _ag_cache["data"]
        try:
            with open(_AUTO_CONTROL_PATH, "r") as _f:
                d = json.load(_f)
        except Exception:
            d = None
        _ag_cache["ts"] = now; _ag_cache["data"] = d
        return d
    def auto_gate():
        """Block while Stop Auto is active; wait out the 1.5s manual-priority window. Pass-through if no file."""
        while True:
            d = _ag_read()
            if not d:
                return
            if d.get("auto_paused"):
                time.sleep(0.2); continue   # paused -> wait for Resume / 15-min safety (box clears the flag)
            rem = _AUTO_YIELD_SECONDS - (time.time() - float(d.get("last_manual_input_ts", 0) or 0))
            if rem > 0:
                time.sleep(min(rem, 0.1)); continue   # operator just acted -> yield, let their input land first
            return
    def _ag_wrap(_fn):
        def _w(*a, **k):
            auto_gate()
            return _fn(*a, **k)
        return _w
    for _n in ("click", "doubleClick", "rightClick", "middleClick", "mouseDown", "mouseUp",
               "moveTo", "moveRel", "dragTo", "dragRel", "scroll",
               "write", "typewrite", "press", "hotkey", "keyDown", "keyUp"):
        try: setattr(pyautogui, _n, _ag_wrap(getattr(pyautogui, _n)))
        except Exception: pass
    log.info("[auto] pause/yield gate installed on pyautogui input (WAIT semantics)")
except Exception:
    PYAUTOGUI_OK = False
    log.warning("pyautogui unavailable â€” coordinate fallback disabled")

# Playwright (CDP)
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    PLAYWRIGHT_OK = True
except Exception:
    PLAYWRIGHT_OK = False
    log.error("playwright not installed. Run: pip install playwright && playwright install chromium")


# â”€â”€ Windows admin elevation â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def enable_windows_dpi_awareness():
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        log.info("âœ… Windows DPI awareness enabled")
    except Exception as e:
        log.warning(f"Could not enable DPI awareness: {e}")


def is_windows_admin():
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def ensure_windows_admin():
    if sys.platform != "win32":
        return
    relaunched = os.getenv("CLUBGG_BOT_ELEVATED") == "1" or ELEVATION_MARKER_ARG in sys.argv
    if ELEVATION_MARKER_ARG in sys.argv:
        sys.argv = [arg for arg in sys.argv if arg != ELEVATION_MARKER_ARG]
    if is_windows_admin():
        log.info("âœ… Bot running as Administrator")
        return
    if relaunched:
        log.error("âŒ Admin relaunch marker present, but Windows did not confirm Administrator rights")
        log.error("   Start the terminal as Administrator or accept the UAC prompt, then rerun the bot")
        sys.exit(1)
    log.warning("âš ï¸ Restarting as Administrator...")
    try:
        import ctypes
        script_path = os.path.abspath(sys.argv[0])
        python_exe = sys.executable
        passthrough = [a for a in sys.argv[1:] if a != ELEVATION_MARKER_ARG]
        cmd = subprocess.list2cmdline([python_exe, script_path, *passthrough, ELEVATION_MARKER_ARG])
        params = '/k cd /d "{}" && set "CLUBGG_BOT_ELEVATED=1" && {}'.format(SCRIPT_DIR, cmd)
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", params, SCRIPT_DIR, 1)
        if ret <= 32:
            log.error("âŒ Elevation cancelled. Run terminal as Administrator and retry.")
            sys.exit(1)
        log.info("ðŸ”„ Elevated bot launched in new admin terminal. Closing this window.")
        sys.exit(0)
    except Exception as e:
        log.error(f"âŒ Elevation error: {e}")
        sys.exit(1)


# â”€â”€ API helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def api_get(action, params=None, retries=3, timeout=30):
    query = {"action": action}
    if params:
        query.update(params)
    for attempt in range(retries):
        try:
            r = requests.get(API_BASE, params=query, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            log.warning(f"API GET {action} attempt {attempt+1}/{retries}: {e}")
            if attempt < retries - 1:
                time.sleep(min(2 ** attempt, 3))
    return {"success": False, "error": "Max retries exceeded"}


def api_post(action, data, retries=3, warn=True, timeout=30):
    url = f"{API_BASE}?action={action}"
    for attempt in range(retries):
        try:
            r = requests.post(url, json=data, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if warn:
                log.warning(f"API POST {action} attempt {attempt+1}/{retries}: {e}")
                response = getattr(e, "response", None)
                if response is not None:
                    try:
                        log.warning(f"API POST {action} response body: {response.text[:500]}")
                    except Exception:
                        pass
            if attempt < retries - 1:
                time.sleep(min(2 ** attempt, 3))
    return {"success": False, "error": "Max retries exceeded"}


def update_registration_status(animator_id, status):
    payload = {
        "animator_id": animator_id,
        "registration_status": status,
    }
    r = api_post("update-status", payload, retries=1)
    if r.get("success"):
        return r

    # Compatibility with older bot-api functions that used "status".
    fallback = api_post("update-status", {"animator_id": animator_id, "status": status}, retries=1)
    if fallback.get("success"):
        return fallback
    return r


def mark_needs_attention(animator_id, reason):
    """Flag an animator as operator-actionable on the dashboard: registration_status
    -> needs_attention + session_last_error=<reason> (bot-api renders the red badge +
    toast). `reason` should be specific (which IP, country, step) so the operator can
    swap the IP. `error` is sent too (accepted alias). Best-effort; never raises."""
    if not animator_id:
        return False
    payload = {
        "animator_id": animator_id,
        "registration_status": REGISTRATION_STATUS_NEEDS_ATTENTION,
        "session_last_error": reason,
        "error": reason,
    }
    try:
        r = api_post("update-status", payload, retries=2)
        ok = bool(r and r.get("success"))
        log.info(f"[DASH] needs_attention set ok={ok} reason={reason!r}")
        return ok
    except Exception as e:
        log.warning(f"[DASH] needs_attention post failed: {e}")
        return False


def dashboard_status_validation_failed(result):
    error = str((result or {}).get("error", "")).lower()
    return "invalid worker_status" in error or "invalid current_task" in error


def dashboard_status_compat_payload(fields):
    compat = dict(fields)
    worker_status = compat.get("worker_status")
    if worker_status in REGISTRATION_WORKER_STATUS_FALLBACKS:
        compat["worker_status"] = REGISTRATION_WORKER_STATUS_FALLBACKS[worker_status]

    current_task = compat.get("current_task")
    if current_task in REGISTRATION_CURRENT_TASK_FALLBACKS:
        fallback_task = REGISTRATION_CURRENT_TASK_FALLBACKS[current_task]
        if fallback_task:
            compat["current_task"] = fallback_task
        else:
            compat.pop("current_task", None)
    return compat


def update_animator_fields(animator_id, **fields):
    payload = {"animator_id": animator_id}
    payload.update({k: v for k, v in fields.items() if v is not None})
    result = api_post("update-status", payload, retries=2, timeout=10)
    if result.get("success") or not dashboard_status_validation_failed(result):
        return result

    compat = {"animator_id": animator_id}
    compat.update(dashboard_status_compat_payload({k: v for k, v in fields.items() if v is not None}))
    if compat == payload:
        return result

    log.warning("Dashboard rejected status enum; retrying update-status with compatibility values")
    compat_result = api_post("update-status", compat, retries=1, timeout=10)
    if compat_result.get("success"):
        return compat_result
    return result


def update_registration_complete_fields(animator_id, completed_at_utc):
    return update_animator_fields(
        animator_id,
        registration_status=REGISTRATION_STATUS_REGISTERED,
        worker_status=REGISTRATION_WORKER_STATUS_FALLBACKS[REGISTRATION_STATUS_REGISTERED],
        current_task=REGISTRATION_CURRENT_TASK_FALLBACKS[REGISTRATION_STATUS_REGISTERED],
        registered_at=completed_at_utc,
        last_seen_at=completed_at_utc,
        updated_at=completed_at_utc,
    )


def update_login_status(animator_id, status, task_id=None):
    worker_status = {
        "logging_in": "logging_in",
        "logged_in": "logged_in",
        "login_failed": "failed",
        "logged_out": "idle",
    }.get(status)
    session_active = True if status == "logged_in" else False if status in ("logging_in", "login_failed", "logged_out") else None
    payload = {
        "login_status": status,
        "worker_status": worker_status,
        "session_active": session_active,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if status == "logged_in":
        payload["last_login_at"] = datetime.now(timezone.utc).isoformat()
        payload["session_started_at"] = datetime.now(timezone.utc).isoformat()
        payload["last_seen_at"] = datetime.now(timezone.utc).isoformat()
    if task_id:
        payload["current_bot_task_id"] = task_id
        payload["current_task"] = "login_animator"
    return update_animator_fields(animator_id, **payload)


def mark_verification_timeout(animator, timeout_seconds=None):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    timeout_seconds = timeout_seconds or VERIFICATION_CODE_TIMEOUT_SECONDS
    update_registration_status(animator_id, REGISTRATION_STATUS_VERIFICATION_TIMEOUT)
    update_animator_fields(
        animator_id,
        worker_status="idle",
        session_active=False,
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )
    log.warning(f"{animator.get('name', animator_id)}: verification timed out after {timeout_seconds}s")


def mark_username_required(animator):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    status_result = update_registration_status(animator_id, REGISTRATION_STATUS_USERNAME_REQUIRED)
    fields_result = update_animator_fields(
        animator_id,
        registration_status=REGISTRATION_STATUS_USERNAME_REQUIRED,
        worker_status=REGISTRATION_STATUS_USERNAME_REQUIRED,
        session_active=False,
        current_task=REGISTRATION_STATUS_USERNAME_REQUIRED,
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )
    if not status_result.get("success") or not fields_result.get("success"):
        log.error(
            "   failed to update dashboard to username_required; "
            f"status_result={status_result}, fields_result={fields_result}"
        )
    log.warning("   preferred username was not accepted; username_required")


def mark_profile_setup_required(animator):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    status_result = update_registration_status(animator_id, REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED)
    fields_result = update_animator_fields(
        animator_id,
        registration_status=REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED,
        worker_status=REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED,
        session_active=True,
        current_task=REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED,
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )
    if not status_result.get("success") or not fields_result.get("success"):
        log.error(
            "   failed to update dashboard to profile_setup_required; "
            f"status_result={status_result}, fields_result={fields_result}"
        )
    log.info("   profile setup required; waiting for dashboard preferred profile values")


def mark_nickname_unavailable(animator, attempt=None, max_attempts=None, nickname=None, reason="taken"):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    status_result = update_registration_status(animator_id, REGISTRATION_STATUS_NICKNAME_UNAVAILABLE)
    fields = dict(
        registration_status=REGISTRATION_STATUS_NICKNAME_UNAVAILABLE,
        worker_status=REGISTRATION_STATUS_USERNAME_REQUIRED,
        session_active=True,
        current_task=REGISTRATION_STATUS_USERNAME_REQUIRED,
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )
    # Surface WHICH attempt was taken so a repeat conflict is distinguishable on the row
    # (the dashboard renders session_last_error and clears it to null when a new name is saved).
    if attempt is not None:
        name = str(nickname or "").strip()
        # reason distinguishes ClubGG's rejection so the operator sees the REAL cause, not a
        # blanket 'taken': 'taken' (already exists) vs 'prohibited' (blocked by ClubGG's name
        # policy) vs 'rejected' (other). Default 'taken' keeps every existing caller unchanged.
        _phrase = {"taken": "taken",
                   "prohibited": "not allowed by ClubGG",
                   "rejected": "rejected by ClubGG"}.get(reason, "taken")
        if max_attempts:
            fields["session_last_error"] = f"Nickname '{name}' {_phrase} (attempt {attempt}/{max_attempts})"
        else:
            fields["session_last_error"] = f"Nickname '{name}' {_phrase}"
    fields_result = update_animator_fields(animator_id, **fields)
    if not status_result.get("success") or not fields_result.get("success"):
        log.error(
            "   failed to update dashboard to nickname_unavailable; "
            f"status_result={status_result}, fields_result={fields_result}"
        )
    log.warning("   nickname unavailable; prompting for updated preferred_username")


def mark_nickname_unconfirmed(animator):
    """Option 2: the bot could not CONFIRM the nickname was accepted (ClubGG's screen
    was unreadable at that moment). Flag the website so the operator can choose a new
    nickname OR confirm it actually went through. Uses the dedicated 'nickname_unconfirmed'
    status; if the deployed dashboard doesn't know it yet, falls back to
    'nickname_unavailable' so the operator still gets a 'choose a new nickname' prompt."""
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    status_result = update_registration_status(animator_id, REGISTRATION_STATUS_NICKNAME_UNCONFIRMED)
    if not status_result.get("success"):
        # nickname_unconfirmed is live on the dashboard now; keep a defensive fallback.
        log.info("   'nickname_unconfirmed' rejected; falling back to 'nickname_unavailable' prompt")
        update_registration_status(animator_id, REGISTRATION_STATUS_NICKNAME_UNAVAILABLE)
    update_animator_fields(
        animator_id,
        worker_status=REGISTRATION_STATUS_USERNAME_REQUIRED,
        session_active=True,
        current_task=REGISTRATION_STATUS_USERNAME_REQUIRED,
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )
    log.warning("   nickname result UNCONFIRMED; prompting operator to verify or supply a new name")


def mark_profile_setup_timeout(animator):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    update_animator_fields(
        animator_id,
        registration_status=REGISTRATION_STATUS_PROFILE_SETUP_TIMEOUT,
        worker_status="idle",
        session_active=False,
        updated_at=utc_now_iso(),
        last_seen_at=utc_now_iso(),
    )
    log.warning("   profile setup wait timed out; closing registration session")


def mark_profile_setup_selection_failed(animator, error):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    update_animator_fields(
        animator_id,
        registration_status=REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED,
        worker_status="failed",
        session_active=False,
        current_task=REGISTRATION_STATUS_PROFILE_SETUP_REQUIRED,
        last_error=str(error),
        updated_at=utc_now_iso(),
        last_seen_at=utc_now_iso(),
    )
    log.error(f"   profile setup selection failed; dashboard left at profile_setup_required: {error}")


def is_pending_bot_task_status(status):
    return status in BOT_TASK_PENDING_STATUSES


def worker_handles_registration():
    return WORKER_MODE in ("all", "registration")


def worker_handles_sessions():
    return WORKER_MODE in ("all", "session")


def worker_handles_action(action):
    if action == REGISTRATION_ACTION:
        return worker_handles_registration()
    if action in SESSION_ACTIONS:
        return worker_handles_sessions()
    return WORKER_MODE == "all"


def describe_worker_scope():
    if WORKER_MODE == "registration":
        return "registration tasks only"
    if WORKER_MODE == "session":
        return "session tasks only"
    return "all task types"


def worker_heartbeat_payload():
    return {
        "worker_mode": WORKER_MODE,
        "worker_scope": describe_worker_scope(),
        "handles_registration": worker_handles_registration(),
        "handles_sessions": worker_handles_sessions(),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "started_at": BOT_STARTED_AT.isoformat() if BOT_STARTED_AT else None,
    }


def send_worker_heartbeat(timeout=10):
    return api_post("heartbeat", worker_heartbeat_payload(), timeout=timeout)


def worker_heartbeat_loop():
    while True:
        time.sleep(BOT_HEARTBEAT_INTERVAL)
        try:
            result = send_worker_heartbeat(timeout=10)
            if not result.get("success"):
                log.warning(f"Background heartbeat failed: {result.get('error', result)}")
        except Exception as e:
            log.warning(f"Background heartbeat error: {e}")


def make_known_key(kind, item_id):
    return f"{kind}:{item_id}"


def remember_known_key(key, known_ids):
    with STATE_LOCK:
        if key in known_ids:
            return False
        known_ids.add(key)
        return True


def enqueue_bot_task_record(task, known_ids):
    task_id = task.get("id")
    action = task.get("action")
    if not task_id or not is_pending_bot_task_status(task.get("status", "")):
        return False
    if action and not worker_handles_action(action):
        return False
    key = make_known_key("bot_task", task_id)
    if not remember_known_key(key, known_ids):
        return False
    task_queue.put({"kind": "bot_task", "id": task_id, "record": task})
    return True


def enqueue_animator_record(animator, known_ids):
    animator_id = animator.get("id")
    if not worker_handles_registration():
        return False
    if not animator_id or not is_pending_status(animator.get("registration_status", "")):
        return False
    key = make_known_key("animator", animator_id)
    if not remember_known_key(key, known_ids):
        return False
    task_queue.put({"kind": "animator", "id": animator_id, "record": animator})
    return True


def pending_bot_tasks():
    # The dashboard's pending-tasks matches on stored worker_type first; WITHOUT a
    # worker_type param the registration worker's register_animator (and resend_login_code)
    # tasks are not surfaced, so the worker fell through to the legacy pending-animator
    # sweep and ran the sign-up WITHOUT claiming the bot_task -> no task_id -> no
    # result.verification reached the dashboard. Pass the worker's type so the proper
    # claim + task_id path (process_bot_task_item -> handle_registration_bot_task) runs,
    # and so service_resend can find registration-parented resend tasks.
    params = None
    if WORKER_MODE == "registration":
        params = {"worker_type": "registration"}
    elif WORKER_MODE == "session":
        params = {"worker_type": "session"}
    return api_get("pending-tasks", params, retries=1, timeout=PENDING_TASKS_TIMEOUT)


def get_bot_task_detail(task_id):
    for action, params in (
        ("get-bot-task", {"id": task_id}),
        ("get-bot-task", {"task_id": task_id}),
        ("get-task", {"id": task_id}),
    ):
        result = api_get(action, params, retries=2, timeout=10)
        if result.get("success"):
            return result
    return {"success": False, "error": "Could not fetch bot task detail"}


def claim_bot_task(task_id):
    for action, data in (
        ("claim-task", {"task_id": task_id}),
        ("claim-task", {"id": task_id}),
        ("update-task", {"task_id": task_id, "status": "claimed"}),
        ("update-task", {"id": task_id, "status": "claimed"}),
    ):
        result = api_post(action, data, retries=2, timeout=10, warn=False)
        if result.get("success"):
            return result
    return {"success": False, "error": "Could not claim bot task"}


def update_bot_task_status(task_id, status, error_message=None, result=None):
    payload = {"status": status}
    if error_message:
        payload["error_message"] = error_message
    if result is not None:
        payload["result"] = result
    for action, data in (
        ("update-task", {"task_id": task_id, **payload}),
        ("update-task", {"id": task_id, **payload}),
    ):
        response = api_post(action, data, retries=2, timeout=10, warn=False)
        if response.get("success"):
            return response
    return {"success": False, "error": "Could not update bot task status"}


def complete_bot_task(task_id, result=None):
    for action, data in (
        ("complete-task", {"task_id": task_id, "result": result or {}}),
        ("complete-task", {"id": task_id, "result": result or {}}),
    ):
        response = api_post(action, data, retries=2, timeout=10, warn=False)
        if response.get("success"):
            return response
    return update_bot_task_status(task_id, "completed", result=result or {})


def fail_bot_task(task_id, error_message, result=None):
    # result (optional): the full stage result dict. Forwarded so the dashboard can key cards on
    # stable tokens in result.stage/state/final_state of a FAILED task (e.g. "email_already_registered"
    # -> the Change-email-&-retry card). error_message is still sent verbatim for display + the
    # bot-api cascade; adding result never changes that. Older callers pass no result (unchanged).
    base = {"error_message": error_message}
    if result is not None:
        base["result"] = result
    for action, data in (
        ("fail-task", {"task_id": task_id, **base}),
        ("fail-task", {"id": task_id, **base}),
    ):
        response = api_post(action, data, retries=2, timeout=10, warn=False)
        if response.get("success"):
            return response
    return update_bot_task_status(task_id, "failed", error_message=error_message, result=result)


def reconcile_orphaned_verification_tasks():
    """Fail any register_animator task left in waiting_for_code by a worker that died
    mid-flow (e.g. a restart for a code fix). The per-run verification watchdog lives in
    the worker process, so when the process is replaced an in-flight code session has no
    timeout and the dashboard shows "waiting for code" forever (animator stuck in
    pending_verification). This single-worker console box holds at most one live driver, so
    at startup -- before anything is claimed -- ANY waiting_for_code registration task is
    orphaned and safe to fail. Past-deadline tasks get the normal timeout message; the rest
    get an 'interrupted by restart' message. Guarded by RECONCILE_ORPHANED_VERIFY (default
    on)."""
    if os.getenv("RECONCILE_ORPHANED_VERIFY", "1") == "0":
        return
    if not worker_handles_registration():
        return
    try:
        result = pending_bot_tasks()
    except Exception as e:
        log.warning(f"[RECONCILE] could not read pending tasks: {e}")
        return
    tasks = result.get("tasks", []) if isinstance(result, dict) else []
    mins = max(1, int(round(int(os.getenv("OTP_WAIT_SECONDS", "360")) / 60)))
    timeout_msg = f"Verification timed out after {mins} min without an accepted code"
    interrupted_msg = ("Registration worker restarted; the in-flight verification session was "
                       "interrupted. Please re-enter the sign-up to try again.")
    now = datetime.now(timezone.utc)
    for task in tasks:
        if task.get("action") not in ("register_animator", "account_registration"):
            continue
        if task.get("status") != "waiting_for_code":
            continue
        tid = task.get("id") or task.get("task_id")
        if not tid:
            continue
        ver = ((task.get("result") or {}).get("verification")) or {}
        dl = ver.get("deadline_at")
        past = False
        if dl:
            try:
                past = now > datetime.fromisoformat(str(dl).replace("Z", "+00:00"))
            except Exception:
                past = True
        msg = timeout_msg if past else interrupted_msg
        # Status reported on the verification object: a real past-deadline timeout -> code_expired
        # (so the dashboard shows the timeout text). An INTERRUPTED session (restart) must NOT be
        # labelled code_rejected -- that tells the operator the code was WRONG. Use "interrupted"
        # (an unknown verification status -> the dashboard drops the code card and the row's
        # needs_attention + the failure error_message drive the UI).
        vstatus = "code_expired" if past else "interrupted"
        # Publish the final verification state first (finished tasks reject writes), then fail.
        try:
            update_bot_task_status(tid, "waiting_for_code", result={"verification": {
                **{k: ver[k] for k in ("attempts", "code_sent_at", "deadline_at") if k in ver},
                "status": vstatus, "message": msg,
                "updated_at": now.isoformat()}})
        except Exception:
            pass
        try:
            fail_bot_task(tid, msg)
            log.info(f"[RECONCILE] failed orphaned waiting_for_code task {tid} "
                     f"({'timeout' if past else 'interrupted'})")
        except Exception as e:
            log.warning(f"[RECONCILE] fail-task {tid} errored: {e}")


def extract_bot_task(result):
    for key in ("task", "bot_task", "data"):
        value = result.get(key)
        if isinstance(value, dict):
            return value
    if result.get("action"):
        return result
    return None


def extract_animator_from_task(task):
    if not isinstance(task, dict):
        return None
    if task.get("email") and task.get("id") and not task.get("action"):
        return task
    for key in ("animator", "animator_record"):
        value = task.get(key)
        if isinstance(value, dict) and value.get("id"):
            return value
    payload = task.get("payload")
    if isinstance(payload, dict):
        for key in ("animator", "animator_record"):
            value = payload.get(key)
            if isinstance(value, dict) and value.get("id"):
                return value
        if payload.get("email"):
            animator = payload.copy()
            animator.setdefault("id", task.get("animator_id"))
            return animator
    return None


def extract_join_club_target(task):
    if not isinstance(task, dict):
        return None

    payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
    club = {}
    for key in ("club", "club_record", "selected_club"):
        value = task.get(key)
        if isinstance(value, dict):
            club = value
            break
    if not club:
        for key in ("club", "club_record", "selected_club"):
            value = payload.get(key)
            if isinstance(value, dict):
                club = value
                break

    dashboard_club_id = (
        task.get("club_id")
        or payload.get("club_id")
        or club.get("id")
    )
    club_name = (
        task.get("club_name")
        or payload.get("club_name")
        or club.get("club_name")
        or club.get("name")
    )
    club_code = (
        task.get("club_code")
        or payload.get("club_code")
        or club.get("club_code")
        or club.get("code")
        or club.get("club_id")
    )
    invite_code = (
        task.get("invite_code")
        or payload.get("invite_code")
        or club.get("invite_code")
    )

    if not club_code and dashboard_club_id and str(dashboard_club_id).isdigit():
        club_code = str(dashboard_club_id)

    if club_code is not None:
        club_code = re.sub(r"\D", "", str(club_code))

    if not club_code:
        return None

    return {
        "dashboard_club_id": dashboard_club_id,
        "club_code": club_code,
        "club_name": club_name,
        "invite_code": invite_code,
    }


def flag_is_truthy(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
            "requested",
            "triggered",
            "join",
        }
    return False


def is_join_club_requested(task):
    if not isinstance(task, dict):
        return False

    payload = task.get("payload") if isinstance(task.get("payload"), dict) else {}
    action = str(task.get("action") or payload.get("action") or "").strip().lower()
    if action == "join_club":
        return True

    for key in (
        "join_club",
        "join_club_requested",
        "should_join_club",
        "trigger_join_club",
        "auto_join_club",
        "request_join_club",
    ):
        if flag_is_truthy(task.get(key)) or flag_is_truthy(payload.get(key)):
            return True

    for key in ("next_action", "requested_action"):
        value = str(task.get(key) or payload.get(key) or "").strip().lower()
        if value == "join_club":
            return True

    requested_actions = task.get("requested_actions")
    if requested_actions is None:
        requested_actions = payload.get("requested_actions")
    if isinstance(requested_actions, list):
        return any(str(item).strip().lower() == "join_club" for item in requested_actions)

    return False


def extract_task_animator_id(task):
    if not isinstance(task, dict):
        return None
    animator = extract_animator_from_task(task)
    return task.get("animator_id") or (animator or {}).get("id")


def animator_has_joined_club(animator):
    if not isinstance(animator, dict):
        return False
    status = str(animator.get("club_join_status") or "").strip().lower()
    if status == "joined":
        return True
    if animator.get("joined_at"):
        return True
    return False


def parse_timestamp(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def remember_animator(animator_id, known_ids):
    with STATE_LOCK:
        if animator_id in known_ids:
            return False
        known_ids.add(animator_id)
        return True


def is_pending_status(s):
    return s in PENDING_STATUSES


# â”€â”€ Realtime listener â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def realtime_listener(known_ids, started_at):
    import websockets.sync.client as ws_client
    ws_url = SUPABASE_URL.replace("https://", "wss://").replace("http://", "ws://")
    realtime_url = f"{ws_url}/realtime/v1/websocket?apikey={SUPABASE_KEY}&vsn=1.0.0"

    while True:
        try:
            log.info("ðŸ”Œ Connecting to Realtime websocket...")
            with ws_client.connect(realtime_url, additional_headers={"apikey": SUPABASE_KEY}) as ws:
                ws.send(json.dumps({
                    "topic": "realtime:public:animators",
                    "event": "phx_join",
                    "payload": {"config": {
                        "broadcast": {"self": False},
                        "presence": {"key": ""},
                        "postgres_changes": [
                            {"event": "*", "schema": "public", "table": "animators"},
                            {"event": "*", "schema": "public", "table": "bot_tasks"},
                        ],
                    }},
                    "ref": "1",
                }))
                log.info("âœ… Realtime connected â€” listening for new animators")

                def hb():
                    while True:
                        try:
                            ws.send(json.dumps({"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref": None}))
                        except Exception:
                            break
                        time.sleep(REALTIME_HEARTBEAT_INTERVAL)
                threading.Thread(target=hb, daemon=True).start()

                while True:
                    raw = ws.recv()
                    msg = json.loads(raw)
                    if msg.get("event") != "postgres_changes":
                        continue
                    payload = msg.get("payload", {})
                    record = payload.get("data", {}).get("record", {})
                    if payload.get("data", {}).get("type") not in ("INSERT", "UPDATE"):
                        continue
                    created_at = parse_timestamp(record.get("created_at"))
                    if created_at and created_at <= started_at:
                        continue
                    aid = record.get("id")
                    status = record.get("registration_status", "")
                    if is_pending_status(status) and aid and remember_animator(aid, known_ids):
                        log.info(f"âš¡ Realtime: queued pending animator {record.get('name', aid)}")
                        task_queue.put(aid)
        except Exception as e:
            log.warning(f"Realtime disconnected: {e}. Reconnecting in {REALTIME_RECONNECT_DELAY:.0f}s...")
            time.sleep(REALTIME_RECONNECT_DELAY)


# â”€â”€ IMAP code retrieval â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
CODE_PATTERNS = [
    r'verification\s*code\s*[:\-â€“]?\s*(\d{4,8})',
    r'your\s*code\s*[:\-â€“]?\s*(\d{4,8})',
    r'code\s*[:\-â€“]?\s*(\d{4,8})',
    r'\b(\d{4,6})\b',
]
PLAYER_ID_PATTERNS = (
    # The public ClubGG ID on the Me screen is NNNN-NNNN (e.g. 7018-4026, 7692-6085). Match
    # this hyphenated form FIRST and directly -- the ID label often OCRs as garbage ("@ rim"),
    # and the plain-numeric fallback can't see it because each half is only 4 digits.
    r'\b(\d{3,6}-\d{3,6})\b',
    # "player id / member id / user id : <value>" -- note NO bare "id" alternative: it used to
    # false-match "Proof of Identity" and return "ENTITY".
    r'(?:player\s*id|member\s*id|user\s*id)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-]{3,19})',
    r'\bID[:#\s]+([A-Z0-9][A-Z0-9\-]{3,19})\b',
)

DASHBOARD_CODE_FIELDS = (
    "code",
    "verification_code",
    "manual_code",
    "manual_verification_code",
    "ggpass_code",
    "clubgg_code",
    "clubgg_verification_code",
)

CODE_TIMESTAMP_FIELDS = (
    "verification_code_entered_at",
    "code_entered_at",
    "manual_code_entered_at",
    "updated_at",
)

ACCOUNT_PASSWORD_FIELDS = (
    "clubgg_password",
    "ggpass_password",
    "account_password",
    "registration_password",
    "animator_password",
    "app_password",
    "account_pass",
    "ggpass_pass",
    "clubgg_pass",
    "plain_password",
    "password",
)

PROXY_FIELDS = (
    "proxy",
    "proxy_url",
    "proxy_server",
    "proxy_address",
)

PROXY_COUNTRY_FIELDS = (
    "proxy_country_code",
    "proxy_country",
    "proxy_country_iso",
    "proxy_country_iso2",
    "proxy_country_name",
    "proxy_target_country",
    "proxy_target_country_code",
    "proxy_geo",
    "proxy_geo_country",
    "mars_country",
    "mars_country_code",
    "mars_proxy_country",
    "preferred_proxy_country",
    "preferred_proxy_country_code",
)

PROFILE_AS_PROXY_COUNTRY_FIELDS = (
    "country_code",
    "preferred_flag_code",
    "flag_code",
)

FINGERPRINT_FIELDS = (
    "device_fingerprint",
    "fingerprint",
    "browser_fingerprint",
    "technical_fingerprint",
    "device_id",
)

NICKNAME_FIELDS = (
    "preferred_username",
    "desired_username",
    "clubgg_username",
    "clubgg_nickname",
    "ggpass_nickname",
    "nickname",
    "username",
    "display_name",
)

PROFILE_FLAG_FIELDS = ("preferred_flag_code", "flag_code", "country_code")
PROFILE_AVATAR_FIELDS = ("preferred_avatar_key", "avatar_key", "profile_avatar_key")
NICKNAME_MAX_LENGTH = 15
NICKNAME_CONFLICT_ERROR = "Preferred username is unavailable; new username required"
PROFILE_SETUP_TIMEOUT_ERROR = "Profile setup timed out waiting for dashboard input"
PROFILE_SETUP_SELECTION_ERROR = "Profile setup could not select requested avatar or flag"
PROFILE_SETUP_SELECTION_FAILED_TASK = "profile_setup_selection_failed"

PROFILE_FLAG_SCREENSHOTS_DIR = os.path.join(SCREENSHOTS_DIR, "flags")
PROFILE_AVATAR_SCREENSHOTS_DIR = os.path.join(SCREENSHOTS_DIR, "avatars")
PROFILE_FLAG_OPEN_IMAGES = ["profile_flag.png", "profile_country.png", "btn_profile_flag.png"]
PROFILE_AVATAR_OPEN_IMAGES = ["profile_avatar.png", "btn_profile_avatar.png"]
PROFILE_FLAG_CONFIRM_IMAGES = ["btn_profile_flag_confirm.png", "btn_confirm.png", "btn_done.png"]
PROFILE_AVATAR_CONFIRM_IMAGES = ["btn_profile_avatar_confirm.png", "btn_confirm.png", "btn_done.png"]

COUNTRY_CODE_TO_NAME = {
    "ad": "Andorra",
    "ae": "United Arab Emirates",
    "al": "Albania",
    "ar": "Argentina",
    "at": "Austria",
    "us": "United States",
    "au": "Australia",
    "bd": "Bangladesh",
    "be": "Belgium",
    "bo": "Bolivia",
    "bz": "Belize",
    "ca": "Canada",
    "cm": "Cameroon",
    "cl": "Chile",
    "cr": "Costa Rica",
    "cy": "Cyprus",
    "de": "Germany",
    "dk": "Denmark",
    "do": "Dominican Republic",
    "ec": "Ecuador",
    "eg": "Egypt",
    "es": "Spain",
    "fi": "Finland",
    "fr": "France",
    "gh": "Ghana",
    "gi": "Gibraltar",
    "gg": "Guernsey",
    "gn": "Guinea",
    "gt": "Guatemala",
    "hk": "Hong Kong",
    "hn": "Honduras",
    "hr": "Croatia",
    "hu": "Hungary",
    "id": "Indonesia",
    "ie": "Ireland",
    "il": "Israel",
    "im": "Isle of Man",
    "in": "India",
    "is": "Iceland",
    "br": "Brazil",
    "it": "Italy",
    "je": "Jersey",
    "jm": "Jamaica",
    "jp": "Japan",
    "ke": "Kenya",
    "kr": "South Korea",
    "kw": "Kuwait",
    "lb": "Lebanon",
    "li": "Liechtenstein",
    "lk": "Sri Lanka",
    "lu": "Luxembourg",
    "ma": "Morocco",
    "mc": "Monaco",
    "me": "Montenegro",
    "mg": "Madagascar",
    "mk": "Macedonia",
    "mn": "Mongolia",
    "mt": "Malta",
    "mu": "Mauritius",
    "mv": "Maldives",
    "mx": "Mexico",
    "my": "Malaysia",
    "nl": "Netherlands",
    "ng": "Nigeria",
    "no": "Norway",
    "nz": "New Zealand",
    "pa": "Panama",
    "pe": "Peru",
    "ph": "Philippines",
    "pl": "Poland",
    "pt": "Portugal",
    "py": "Paraguay",
    "qa": "Qatar",
    "ro": "Romania",
    "ru": "Russia",
    "se": "Sweden",
    "sg": "Singapore",
    "si": "Slovenia",
    "sk": "Slovak Republic",
    "sn": "Senegal",
    "sv": "El Salvador",
    "th": "Thailand",
    "tr": "Turkey",
    "tt": "Trinidad and Tobago",
    "tw": "Taiwan",
    "tz": "Tanzania",
    "ua": "Ukraine",
    "ug": "Uganda",
    "uy": "Uruguay",
    "ve": "Venezuela",
    "vn": "Vietnam",
    "za": "South Africa",
}

FLAG_NAME_ALIASES = {
    code: (name,) for code, name in COUNTRY_CODE_TO_NAME.items()
}
FLAG_NAME_ALIASES.update(
    {
        "usa": ("United States", "US", "America"),
        "gb": ("United Kingdom", "UK", "Great Britain"),
        "uk": ("United Kingdom", "GB", "Great Britain"),
        "deu": ("Germany",),
    }
)

def country_lookup_key(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


COUNTRY_NAME_TO_CODE = {
    country_lookup_key(name): code
    for code, name in COUNTRY_CODE_TO_NAME.items()
}
COUNTRY_NAME_TO_CODE.update(
    {
        "usa": "us",
        "america": "us",
        "unitedstates": "us",
        "gb": "gb",
        "uk": "gb",
        "unitedkingdom": "gb",
        "greatbritain": "gb",
        "deu": "de",
        "korea": "kr",
        "southkorea": "kr",
        "slovakia": "sk",
    }
)


class NicknameConflictError(RuntimeError):
    pass


class NicknameScreenNotReachedError(RuntimeError):
    pass


class UnknownRegistrationScreenError(RuntimeError):
    pass


class ProfileSetupTimeoutError(RuntimeError):
    pass


class ProfileSetupSelectionError(RuntimeError):
    pass


def normalize_code(value):
    if value is None:
        return None
    match = re.search(r"\b(\d{4,8})\b", str(value))
    return match.group(1) if match else None


def extract_dashboard_code(payload):
    if not isinstance(payload, dict):
        return None

    for field in DASHBOARD_CODE_FIELDS:
        code = normalize_code(payload.get(field))
        if code:
            return code

    for nested_key in ("task", "animator", "data", "record"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            code = extract_dashboard_code(nested)
            if code:
                return code

    return None


def extract_dashboard_code_timestamp(payload):
    if not isinstance(payload, dict):
        return None

    for field in CODE_TIMESTAMP_FIELDS:
        ts = parse_timestamp(payload.get(field))
        if ts:
            return ts

    for nested_key in ("task", "animator", "data", "record"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            ts = extract_dashboard_code_timestamp(nested)
            if ts:
                return ts

    return None


def get_account_password(animator):
    for field in ACCOUNT_PASSWORD_FIELDS:
        value = animator.get(field)
        if value:
            return str(value)

    for nested_key in ("basic", "account", "credentials", "ggpass", "clubgg", "registration"):
        nested = parse_jsonish(animator.get(nested_key))
        if not nested:
            continue
        for field in ACCOUNT_PASSWORD_FIELDS:
            value = nested.get(field)
            if value:
                return str(value)
    return None


def log_missing_password_context(animator):
    keys = sorted(k for k in animator.keys() if "password" not in k.lower() and "pass" not in k.lower())
    password_like_keys = sorted(k for k in animator.keys() if "password" in k.lower() or "pass" in k.lower())
    nested_keys = []
    for nested_key in ("basic", "account", "credentials", "ggpass", "clubgg", "registration"):
        nested = parse_jsonish(animator.get(nested_key))
        if nested:
            nested_keys.extend(f"{nested_key}.{k}" for k in nested.keys())
    if password_like_keys:
        log.warning(f"Password-like fields returned but empty/unusable: {password_like_keys}")
    if nested_keys:
        log.warning(f"Nested fields returned: {sorted(nested_keys)}")
    log.warning(f"Animator fields returned by dashboard: {keys}")


def normalize_nickname(value):
    raw = re.sub(r"[^A-Za-z0-9]", "", str(value or ""))
    if not raw:
        raw = "Player"
    if not raw[0].isalpha():
        raw = f"P{raw}"
    return raw[:NICKNAME_MAX_LENGTH]


def get_dashboard_nickname(animator):
    for field in NICKNAME_FIELDS:
        value = animator.get(field)
        if value:
            nickname = normalize_nickname(value)
            log.info(f"   using preferred username: {nickname} ({field})")
            return nickname

        for nested_key in ("basic", "account", "credentials", "ggpass", "clubgg", "registration"):
            nested = parse_jsonish(animator.get(nested_key))
            if not nested:
                continue
            value = nested.get(field)
            if value:
                nickname = normalize_nickname(value)
                log.info(f"   using preferred username: {nickname} ({nested_key}.{field})")
                return nickname
    return None


def get_dashboard_field_value(animator, fields):
    for field in fields:
        value = animator.get(field)
        if value is not None and str(value).strip():
            return str(value).strip(), field

        for nested_key in ("payload", "animator", "basic", "account", "credentials", "ggpass", "clubgg", "registration", "technical"):
            nested = parse_jsonish(animator.get(nested_key))
            if not nested:
                continue
            value = nested.get(field)
            if value is not None and str(value).strip():
                return str(value).strip(), f"{nested_key}.{field}"
            nested_payload = parse_jsonish(nested.get("payload"))
            if nested_payload:
                value = nested_payload.get(field)
                if value is not None and str(value).strip():
                    return str(value).strip(), f"{nested_key}.payload.{field}"
    return None, None


def get_profile_setup_values(animator):
    username, username_field = get_dashboard_field_value(animator, ("preferred_username",))
    flag_code, flag_field = get_dashboard_field_value(animator, PROFILE_FLAG_FIELDS)
    avatar_key, avatar_field = get_dashboard_field_value(animator, PROFILE_AVATAR_FIELDS)
    return {
        "preferred_username": username,
        "preferred_username_field": username_field,
        "preferred_flag_code": flag_code,
        "preferred_flag_code_field": flag_field,
        "preferred_avatar_key": avatar_key,
        "preferred_avatar_key_field": avatar_field,
    }


def fetch_latest_animator(animator):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return animator
    detail = api_get("get-task", {"id": animator_id}, retries=2, timeout=10)
    if detail.get("success") and isinstance(detail.get("task"), dict):
        return detail["task"]
    for action in ("pending-tasks", "pending"):
        result = api_get(action, retries=1, timeout=PENDING_TASKS_TIMEOUT)
        tasks = result.get("tasks") or []
        if not isinstance(tasks, list):
            continue
        for task in tasks:
            nested_animator = parse_jsonish(task.get("animator"))
            candidate_ids = {
                str(task.get("id") or ""),
                str(task.get("animator_id") or ""),
                str(nested_animator.get("id") or ""),
            }
            candidate_emails = {
                str(task.get("email") or "").lower(),
                str(nested_animator.get("email") or "").lower(),
            }
            if str(animator_id) in candidate_ids or str(animator.get("email") or "").lower() in candidate_emails:
                merged = dict(task)
                if nested_animator:
                    merged.update({k: v for k, v in nested_animator.items() if v not in (None, "")})
                    merged["animator"] = nested_animator
                payload = parse_jsonish(task.get("payload"))
                if payload:
                    merged.update({k: v for k, v in payload.items() if v not in (None, "")})
                    merged["payload"] = payload
                return merged
    log.warning(f"Could not refresh animator {animator_id}; using last known dashboard data")
    return animator


def wait_for_profile_setup_values(animator, rejected_username=None, deadline=None):
    deadline = deadline or (time.time() + PROFILE_SETUP_TIMEOUT_SECONDS)
    rejected_normalized = str(rejected_username or "").strip().lower()
    logged_wait = False
    logged_missing = set()
    last_still_waiting_log = 0

    while time.time() < deadline:
        latest = fetch_latest_animator(animator)
        if rejected_username:
            if registration_later_tail_step_visible() or promo_modal_visible(timeout=0.4):
                log.info("   profile moved past nickname while waiting for new preferred_username")
                return latest, {
                    "profile_already_accepted": True,
                    "preferred_username": rejected_username,
                    "preferred_username_field": "screen_state",
                    "preferred_flag_code": None,
                    "preferred_avatar_key": None,
                }
            if nickname_error_state_visible() or registration_nickname_screen_visible():
                pass
        values = get_profile_setup_values(latest)
        username = values.get("preferred_username")
        flag_code = values.get("preferred_flag_code")
        avatar_key = values.get("preferred_avatar_key")
        username_normalized = str(username or "").strip().lower()

        missing_fields = []
        if not username:
            missing_fields.append("preferred_username")
        elif username_normalized == rejected_normalized:
            missing_fields.append("new preferred_username")
        # preferred_flag_code is OPTIONAL: on a CUSTOM proxy the dashboard now creates the row
        # with flag=null (country follows the proxy; it never clicks a country in the CEF build),
        # so requiring it here would hang this wait forever on a custom-proxy nickname-taken retry.
        # Only the username (and avatar, when present) must resolve.
        if not avatar_key:
            missing_fields.append("preferred_avatar_key")

        if username and username_normalized != rejected_normalized and avatar_key:
            log.info(f"   using preferred username from dashboard: {username} ({values.get('preferred_username_field')})")
            log.info(f"   using preferred flag: {flag_code or '(null -> follows proxy)'} ({values.get('preferred_flag_code_field')})")
            log.info(f"   using preferred avatar: {avatar_key} ({values.get('preferred_avatar_key_field')})")
            return latest, values

        missing_key = tuple(missing_fields)
        if missing_key not in logged_missing:
            log.info(f"   waiting for dashboard profile fields: {', '.join(missing_fields)}")
            logged_missing.add(missing_key)
        if not logged_wait:
            if rejected_username:
                log.info("   waiting for a new preferred_username for the same animator")
            else:
                log.info("   waiting for dashboard preferred_username before profile setup")
            logged_wait = True
        if rejected_username and username_normalized == rejected_normalized:
            now = time.time()
            if now - last_still_waiting_log >= 30:
                log.info("   still waiting for new preferred_username from dashboard")
                last_still_waiting_log = now
        time.sleep(PROFILE_SETUP_POLL_SECONDS)

    return None, None


def normalize_profile_choice(value):
    return re.sub(r"[^A-Za-z0-9_-]+", "", str(value or "").strip())


def profile_choice_terms(value, aliases=None):
    raw = str(value or "").strip()
    normalized = normalize_profile_choice(raw)
    terms = []
    for term in (raw, normalized, normalized.upper(), normalized.lower()):
        if term and term not in terms:
            terms.append(term)
    alias_map = aliases or {}
    for alias in alias_map.get(normalized.lower(), ()):
        if alias and alias not in terms:
            terms.append(alias)
    return terms


def profile_screenshot_name(value):
    return f"{normalize_profile_choice(value).lower()}.png"


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def cdp_profile_setup_step_active(page):
    try:
        nickname_input = page.locator('input[placeholder*="nickname" i], input[aria-label*="nickname" i], input[name*="nickname" i]').first
        if nickname_input.count() > 0 and nickname_input.is_visible():
            return True
        body_text = page.locator("body").inner_text(timeout=1000).lower()
        return any(label in body_text for label in ("nickname", "username", "avatar", "flag", "country"))
    except Exception:
        return False


def cdp_click_first_visible(page, locators, label, timeout_ms=1000):
    for locator_expr in locators:
        try:
            locator = page.locator(locator_expr).first
            if locator.count() > 0 and locator.is_visible(timeout=timeout_ms):
                locator.click()
                log.info(f"   selected {label} via {locator_expr}")
                page.wait_for_timeout(800)
                return True
        except Exception:
            continue
    return False


def cdp_profile_selection_fallback(kind, value):
    """Use screenshot fallback from the visible ClubGG window when CDP has no usable selector."""
    if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
        return False
    target_dir = PROFILE_FLAG_SCREENSHOTS_DIR if kind == "flag" else PROFILE_AVATAR_SCREENSHOTS_DIR
    target_image = profile_screenshot_name(value)
    if os.path.isfile(os.path.join(target_dir, target_image)):
        try:
            click_required(target_image, f"{kind} {value}", timeout=4, confidence=0.65, base_dir=target_dir)
            log.info(f"   selected {kind} with already-open picker screenshot fallback: {value}")
            return True
        except Exception:
            pass
    if kind == "flag":
        return select_flag_via_pyautogui(value)
    if kind == "avatar":
        return select_avatar_via_pyautogui(value)
    return False


def cdp_text_locator(term):
    safe_term = str(term).replace('"', '\\"')
    return f'text="{safe_term}"'


def cdp_profile_choice_locators(terms, kind, include_text=True):
    attrs = {
        "flag": ("data-flag", "data-country", "data-country-code", "aria-label", "title", "alt"),
        "avatar": ("data-avatar", "data-avatar-key", "data-key", "aria-label", "title", "alt"),
    }.get(kind, ("aria-label", "title", "alt"))
    locators = []
    for term in terms:
        safe = str(term).replace('"', '\\"')
        for attr in attrs:
            if attr == "alt":
                locators.append(f'img[alt*="{safe}" i]')
            else:
                locators.append(f'[{attr}*="{safe}" i]')
        locators.extend([
            f'button:has-text("{safe}")',
            f'[role="button"]:has-text("{safe}")',
            f'[role="option"]:has-text("{safe}")',
            f'[role="menuitem"]:has-text("{safe}")',
        ])
        if include_text:
            locators.append(cdp_text_locator(term))
    return locators


def open_profile_area_cdp(page):
    if not cdp_profile_setup_step_active(page):
        return False
    log.info("   profile setup screen is active")
    return True


def select_flag_via_cdp(page, flag_code):
    terms = profile_choice_terms(flag_code, FLAG_NAME_ALIASES)
    if not terms:
        raise ProfileSetupSelectionError("Missing preferred_flag_code")
    if not open_profile_area_cdp(page):
        raise ProfileSetupSelectionError("Profile setup screen is not active before flag selection")

    openers = [
        'button:has-text("Flag")',
        '[role="button"]:has-text("Flag")',
        'button:has-text("Country")',
        '[role="button"]:has-text("Country")',
        '[aria-label*="flag" i]',
        '[aria-label*="country" i]',
        '[title*="flag" i]',
        '[title*="country" i]',
    ]
    direct = cdp_profile_choice_locators(terms, "flag", include_text=False)
    if cdp_click_first_visible(page, direct, f"flag {flag_code}"):
        return True
    cdp_click_first_visible(page, openers, "flag picker")
    if cdp_click_first_visible(page, cdp_profile_choice_locators(terms, "flag"), f"flag {flag_code}"):
        return True
    log.warning(f"   CDP could not select flag '{flag_code}' via DOM; trying screenshot fallback")
    if cdp_profile_selection_fallback("flag", flag_code):
        return True
    raise ProfileSetupSelectionError(
        f"Could not confidently select flag '{flag_code}'. "
        f"Capture screenshots/flags/{profile_screenshot_name(flag_code)} if CDP selectors do not expose it."
    )


def select_avatar_via_cdp(page, avatar_key):
    terms = profile_choice_terms(avatar_key)
    if not terms:
        raise ProfileSetupSelectionError("Missing preferred_avatar_key")
    if not open_profile_area_cdp(page):
        raise ProfileSetupSelectionError("Profile setup screen is not active before avatar selection")

    openers = [
        'button:has-text("Avatar")',
        '[role="button"]:has-text("Avatar")',
        '[aria-label*="avatar" i]',
        '[title*="avatar" i]',
        'img[alt*="avatar" i]',
    ]
    direct = cdp_profile_choice_locators(terms, "avatar", include_text=False)
    if cdp_click_first_visible(page, direct, f"avatar {avatar_key}"):
        return True
    cdp_click_first_visible(page, openers, "avatar picker")
    if cdp_click_first_visible(page, cdp_profile_choice_locators(terms, "avatar"), f"avatar {avatar_key}"):
        return True
    log.warning(f"   CDP could not select avatar '{avatar_key}' via DOM; trying screenshot fallback")
    if cdp_profile_selection_fallback("avatar", avatar_key):
        return True
    raise ProfileSetupSelectionError(
        f"Could not confidently select avatar '{avatar_key}'. "
        f"Capture screenshots/avatars/{profile_screenshot_name(avatar_key)} if CDP selectors do not expose it."
    )


def apply_profile_setup_via_cdp(page, profile_values):
    flag_code = profile_values.get("preferred_flag_code")
    avatar_key = profile_values.get("preferred_avatar_key")
    select_flag_via_cdp(page, flag_code)
    select_avatar_via_cdp(page, avatar_key)
    log.info(f"   profile setup selections applied: flag={flag_code}, avatar={avatar_key}")


def _nickname_words(value):
    return re.findall(r"[A-Za-z0-9]+", str(value or ""))


def _name_nickname_base(name):
    words = [w for w in _nickname_words(name) if any(c.isalpha() for c in w)]
    if not words:
        return None

    first = words[0].capitalize()
    last = words[-1].capitalize() if len(words) > 1 else ""
    if last:
        return normalize_nickname(f"{first}{last}")
    return normalize_nickname(first)


def _email_nickname_base(email_addr):
    local_part = str(email_addr or "").split("@", 1)[0]
    words = _nickname_words(local_part)
    if not words:
        return None
    if len(words) >= 2:
        return normalize_nickname(f"{words[0].capitalize()}{words[1].capitalize()}")
    return normalize_nickname(words[0].capitalize())


def _append_nickname_suffix(base, suffix):
    max_base = max(1, NICKNAME_MAX_LENGTH - len(suffix))
    return normalize_nickname(f"{base[:max_base]}{suffix}")


def _first_initial_last_base(name):
    words = [w for w in _nickname_words(name) if any(c.isalpha() for c in w)]
    if len(words) < 2:
        return None
    return normalize_nickname(f"{words[0][0].upper()}{words[-1].capitalize()}")


def _shortened_nickname_variants(base):
    compact = normalize_nickname(base)
    variants = []
    for length in (12, 10, 8):
        if len(compact) > length:
            variants.append(normalize_nickname(compact[:length]))
    if len(compact) > 10:
        variants.append(_append_nickname_suffix(compact, "1"))
        variants.append(_append_nickname_suffix(compact, "12"))
    return variants


def nickname_candidates_for_animator(animator):
    preferred = get_dashboard_nickname(animator)
    if not preferred:
        log.info("   no preferred username provided; falling back to animator name/email")
    name_base = _name_nickname_base(animator.get("name"))
    email_base = _email_nickname_base(animator.get("email"))

    candidates = []

    def add(candidate):
        candidate = normalize_nickname(candidate)
        if candidate not in candidates:
            candidates.append(candidate)

    primary_base = preferred or name_base or email_base or "Player"
    add(primary_base)
    return candidates


def generate_unique_nickname(animator):
    return nickname_candidates_for_animator(animator)[0]


def get_proxy_server(animator):
    for field in PROXY_FIELDS:
        value = animator.get(field)
        if value:
            return _apply_proxy_session_override(
                apply_proxy_country_to_server(str(value).strip(), animator))

    host = animator.get("proxy_host") or animator.get("proxy_ip")
    port = animator.get("proxy_port")
    if not host or not port:
        return None

    scheme = animator.get("proxy_scheme") or animator.get("proxy_type") or "http"
    auth = ""
    user = animator.get("proxy_username") or animator.get("proxy_user")
    password = animator.get("proxy_password") or animator.get("proxy_pass")
    if user and password:
        auth = f"{user}:{password}@"
    elif user:
        auth = f"{user}@"
    return apply_proxy_country_to_server(f"{scheme}://{auth}{host}:{port}", animator)


def normalize_country_code(value):
    normalized = country_lookup_key(value)
    if not normalized:
        return None
    if normalized in COUNTRY_CODE_TO_NAME:
        return normalized
    if normalized in COUNTRY_NAME_TO_CODE:
        return COUNTRY_NAME_TO_CODE[normalized]
    return None


def get_proxy_country_code(animator):
    for field in PROXY_COUNTRY_FIELDS:
        value = animator.get(field)
        code = normalize_country_code(value)
        if code:
            return code, field

    for nested_key in ("payload", "profile", "technical", "technical_profile", "proxy"):
        nested = parse_jsonish(animator.get(nested_key))
        if not nested:
            continue
        for field in PROXY_COUNTRY_FIELDS:
            value = nested.get(field)
            code = normalize_country_code(value)
            if code:
                return code, f"{nested_key}.{field}"

    for field in PROXY_FIELDS:
        value = animator.get(field)
        if not value:
            continue
        match = re.search(r"(?i)(?:country|geo)[-_=:]([a-z]{2})\b", str(value))
        if match:
            code = normalize_country_code(match.group(1))
            if code:
                return code, f"{field}.country_token"

    if ALLOW_PROFILE_FLAG_AS_PROXY_COUNTRY:
        for field in PROFILE_AS_PROXY_COUNTRY_FIELDS:
            value = animator.get(field)
            code = normalize_country_code(value)
            if code:
                return code, field

        for nested_key in ("payload", "profile", "technical", "technical_profile", "proxy"):
            nested = parse_jsonish(animator.get(nested_key))
            if not nested:
                continue
            for field in PROFILE_AS_PROXY_COUNTRY_FIELDS:
                value = nested.get(field)
                code = normalize_country_code(value)
                if code:
                    return code, f"{nested_key}.{field}"
    return None, None


def country_token_in(text):
    """Return the two-letter country code embedded in a `country-xx` token
    (Bright Data username `-country-us-` or MarsProxies password
    `country-fr_session-...`), or None. Matches at start or after -/_."""
    if not text:
        return None
    # 2-letter code followed by a non-letter (delimiter or end). A plain \b fails
    # for MarsProxies passwords like `country-fr_session-...` because `_` is a
    # word char, so there is no boundary between `fr` and `_`.
    match = re.search(r"(?i)(?:^|[-_])country[-_]([a-z]{2})(?![a-z])", str(text))
    return match.group(1).lower() if match else None


def session_token_in(text):
    """Return the MarsProxies session token value, or None."""
    if not text:
        return None
    match = re.search(r"(?i)(?:^|[-_])session[-_]([a-z0-9]+)", str(text))
    return match.group(1) if match else None


def lifetime_token_in(text):
    """Return the MarsProxies lifetime token (e.g. '60m'), or None."""
    if not text:
        return None
    match = re.search(r"(?i)(?:^|[-_])lifetime[-_]([0-9]+[a-z]*)", str(text))
    return match.group(1).lower() if match else None


def detect_proxy_provider(host, username):
    host_l = str(host or "").lower()
    user_l = str(username or "").lower()
    if "brd." in host_l or "superproxy.io" in host_l or "luminati" in host_l or user_l.startswith("brd-"):
        return "brightdata"
    if "marsproxies" in host_l:
        return "marsproxies"
    if "oxylabs" in host_l:
        return "oxylabs"
    if "smartproxy" in host_l or "smart-proxy" in host_l:
        return "smartproxy"
    return "generic"


def apply_proxy_country_to_server(proxy_server, animator):
    code, field = get_proxy_country_code(animator or {})
    if not code or not proxy_server:
        return proxy_server
    cfg = parse_proxy_config(proxy_server)
    provider = detect_proxy_provider(cfg["host"], cfg["username"]) if cfg else "generic"
    # MarsProxies encodes country in the password token (country-fr_session-...),
    # which the dashboard already sets per task. Rewriting is a Bright Data-only
    # concern (country lives in the username there). Never rewrite MarsProxies.
    if provider == "marsproxies":
        pw_country = country_token_in(cfg["password"]) if cfg else None
        if pw_country and pw_country != code:
            log.warning(
                f"   Proxy country from dashboard ({code} via {field}) differs from "
                f"MarsProxies password country ({pw_country}); using proxy as configured "
                "(country is set in the MarsProxies password, not rewritten by the worker)"
            )
        else:
            log.info(f"   MarsProxies proxy country is set in the password ({pw_country or 'unknown'}); no rewrite")
        return proxy_server
    existing = country_token_in(proxy_server)
    updated = re.sub(
        r"(?i)([-_]country[-_])[a-z]{2}\b",
        lambda match: f"{match.group(1)}{code}",
        proxy_server,
        count=1,
    )
    if existing:
        # The URL already carries a country token; we recognized it.
        if updated != proxy_server:
            log.info(f"   Proxy country rewritten to {code} ({field}); was {existing}")
        else:
            log.info(f"   Proxy country already {code} in proxy URL ({field}); no rewrite needed")
        return updated
    # No country token present to rewrite.
    if "marsproxies.com" in proxy_server.lower():
        log.info(
            f"   Proxy country requested ({code} from {field}); "
            "MarsProxies URL has no rewrite token, using dashboard proxy as-is"
        )
    else:
        log.warning(
            f"   Proxy country requested ({code} from {field}) but this proxy URL "
            "has no country token the worker can rewrite"
        )
    return proxy_server


def proxy_provider_of(proxy_server):
    """Detected provider name for a proxy URL, or 'unknown' if unparseable."""
    cfg = parse_proxy_config(proxy_server)
    if not cfg:
        return "unknown"
    return detect_proxy_provider(cfg["host"], cfg["username"])


def describe_proxy_source(animator, load_source, proxy_url):
    """Log where the selected proxy came from (never credentials)."""
    provider = proxy_provider_of(proxy_url) if proxy_url else "unknown"
    cfg = parse_proxy_config(proxy_url) if proxy_url else None
    host = cfg["host"] if cfg else None
    proxy_id = None
    relation = animator.get("proxy") if isinstance(animator, dict) else None
    if isinstance(relation, dict):
        proxy_id = relation.get("id") or relation.get("proxy_id")
        if load_source in (None, "task_payload", "animator_record"):
            load_source = "proxy_relation"
    if not proxy_id and isinstance(animator, dict):
        proxy_id = animator.get("proxy_id")
    animator_id = animator.get("id") if isinstance(animator, dict) else None
    log.info(f"[PROXY_SOURCE] source={load_source or 'unknown'}")
    log.info(f"[PROXY_SOURCE] animator_id={animator_id}")
    log.info(f"[PROXY_SOURCE] proxy_id={proxy_id}")
    log.info(f"[PROXY_SOURCE] provider={provider}")
    log.info(f"[PROXY_SOURCE] host={host}")
    if load_source == "legacy_fallback":
        # Explain why the preferred sources were skipped (never auto-delete data).
        has_task_proxy = any(isinstance(animator, dict) and animator.get(f) for f in PROXY_FIELDS)
        log.info(
            "[PROXY_SOURCE] reason_current_task_missing="
            f"{'no bot-api task payload carried a proxy for this animator' if not has_task_proxy else 'task proxy present but not selected'}"
        )
        log.info(
            "[PROXY_SOURCE] reason_proxy_relation_missing="
            f"{'no nested proxy relation on the animator record' if not isinstance(relation, dict) else 'relation present'}"
        )
    return {"source": load_source, "provider": provider, "host": host, "proxy_id": proxy_id}


def check_proxy_consistency(animator, proxy_url, load_source):
    """Warn on stale/mismatched proxy wiring (never logs credentials)."""
    detected = proxy_provider_of(proxy_url) if proxy_url else "unknown"
    # Provider the dashboard record claims to use, if it carries one.
    declared = None
    if isinstance(animator, dict):
        for field in ("proxy_provider", "provider", "proxy_vendor"):
            value = animator.get(field)
            if value:
                declared = str(value).strip().lower()
                break
    if declared and detected != "unknown" and declared != detected:
        log.warning(
            f"[PROXY_CONSISTENCY] record declares provider={declared} but linked proxy is {detected}"
        )
    if ACTIVE_PROXY_PROVIDER and detected != "unknown" and detected != ACTIVE_PROXY_PROVIDER:
        log.warning(
            f"[PROXY_CONSISTENCY] loaded provider={detected} differs from ACTIVE_PROXY_PROVIDER={ACTIVE_PROXY_PROVIDER}"
        )
    if load_source == "legacy_fallback":
        log.warning(
            "[PROXY_CONSISTENCY] proxy came from legacy fallback; a current task/animator proxy should take precedence"
        )
    return detected


def log_proxy_parse_diagnostics(proxy_server):
    """Log the structurally-parsed proxy fields (never the raw credentials)."""
    cfg = parse_proxy_config(proxy_server)
    if not cfg:
        log.warning("[PROXY_PARSE] unparseable_proxy=True")
        return None
    provider = detect_proxy_provider(cfg["host"], cfg["username"])
    # Country can live in the username (Bright Data) or the password (MarsProxies).
    country_user = country_token_in(cfg["username"])
    country_pass = country_token_in(cfg["password"])
    log.info(
        "[PROXY_PARSE] "
        f"proxy_scheme={cfg['scheme']} proxy_host={cfg['host']} proxy_port={cfg['port']} "
        f"username_present={bool(cfg['username'])} password_present={bool(cfg['password'])} "
        f"detected_provider={provider} "
        f"country_from_username={country_user} "
        f"country_from_password={country_pass}"
    )
    if provider == "marsproxies":
        # Extra MarsProxies-specific token breakdown (country/session/lifetime
        # are carried in the password). Values other than country are not secret
        # on their own, but we only surface presence/short tokens.
        log.info(
            "[PROXY_PARSE] "
            f"session_present={bool(session_token_in(cfg['password']))} "
            f"lifetime={lifetime_token_in(cfg['password'])}"
        )
    return cfg


def parse_jsonish(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def get_device_fingerprint(animator):
    for field in FINGERPRINT_FIELDS:
        value = animator.get(field)
        if value:
            return str(value)

    for nested_key in ("technical", "technical_profile", "fingerprint_data", "device"):
        nested = parse_jsonish(animator.get(nested_key))
        if not nested:
            continue
        for field in FINGERPRINT_FIELDS:
            value = nested.get(field)
            if value:
                return str(value)
        value = nested.get("id") or nested.get("uuid")
        if value:
            return str(value)

    return None


def get_webview_profile_dir(animator):
    fingerprint = get_device_fingerprint(animator or {})
    if not fingerprint:
        return os.path.join(SCRIPT_DIR, "webview2_data")
    digest = hashlib.sha256(fingerprint.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return os.path.join(SCRIPT_DIR, "webview2_profiles", digest)


def clear_webview_profile(animator):
    profile_dir = get_webview_profile_dir(animator or {})
    if not RESET_WEBVIEW_PROFILE_ON_LOGOUT:
        return {"success": True, "profile_dir": profile_dir, "cleared": False, "message": "Profile reset disabled"}
    if not os.path.isdir(profile_dir):
        return {"success": True, "profile_dir": profile_dir, "cleared": False, "message": "Profile directory already absent"}

    shared_default = os.path.normcase(os.path.normpath(profile_dir)) == os.path.normcase(
        os.path.normpath(os.path.join(SCRIPT_DIR, "webview2_data"))
    )
    if shared_default:
        log.warning("Clearing shared WebView2 profile directory because no animator fingerprint was provided")

    try:
        shutil.rmtree(profile_dir)
        log.info(f"   Cleared WebView2 profile: {os.path.basename(profile_dir)}")
        return {"success": True, "profile_dir": profile_dir, "cleared": True}
    except Exception as e:
        log.warning(f"Could not clear WebView2 profile {profile_dir}: {e}")
        return {"success": False, "profile_dir": profile_dir, "cleared": False, "error": str(e)}


def proxy_browser_arg(proxy_server):
    if not proxy_server:
        return ""
    proxy = str(proxy_server).strip()
    if not proxy:
        return ""
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    return f" --proxy-server={proxy}"


def mask_proxy(proxy_server):
    proxy = str(proxy_server or "")
    return re.sub(r"(://[^:/@\s]+:)[^@\s]+@", r"\1***@", proxy)


def redact_sensitive_text(value):
    text = str(value or "")
    text = re.sub(r"(://[^:/@\s]+:)[^@\s]+@", r"\1***@", text)
    text = re.sub(r"(?i)(proxy-authorization:\s*basic\s+)[A-Za-z0-9+/=]+", r"\1***", text)
    text = re.sub(r"(?i)(password=|passwd=|pwd=)[^&\s]+", r"\1***", text)
    return text


def _proxy_dict(scheme, host, port, username, password):
    """Validate components and return a normalized proxy config (or None)."""
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if not host or not (1 <= port <= 65535):
        return None
    return {
        "scheme": (scheme or "http").strip().lower(),
        "host": str(host).strip(),
        "port": port,
        "username": username or "",
        "password": password or "",
    }


def parse_proxy_config(proxy_server):
    """Parse a proxy string in any common format into a normalized dict.

    Supported formats:
      host:port
      host:port:user:pass
      user:pass@host:port
      user:pass:host:port
      scheme://host:port
      scheme://user:pass@host:port
      [ipv6]:port (with or without scheme)

    Returns dict(scheme, host, port, username, password) or None if unparseable.
    """
    proxy = str(proxy_server or "").strip()
    if not proxy:
        return None

    # Bare colon-delimited credential forms (no scheme, no @, not IPv6-bracketed).
    if "://" not in proxy and "@" not in proxy and "[" not in proxy and proxy.count(":") >= 3:
        parts = proxy.split(":")
        if len(parts) == 4:
            # host:port:user:pass  (numeric 2nd field)
            if parts[1].isdigit():
                return _proxy_dict("http", parts[0], parts[1], parts[2], parts[3])
            # user:pass:host:port  (numeric last field)
            if parts[-1].isdigit():
                return _proxy_dict("http", parts[2], parts[-1], parts[0], parts[1])
        # host:port:user:pass where the password itself contains colons
        if parts[1].isdigit():
            return _proxy_dict("http", parts[0], parts[1], parts[2], ":".join(parts[3:]))

    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    if not parsed.hostname or not parsed.port:
        return None
    return _proxy_dict(
        parsed.scheme or "http",
        parsed.hostname,
        parsed.port,
        unquote(parsed.username or ""),
        unquote(parsed.password or ""),
    )


def proxy_requests_dict(proxy_server):
    """Build a `requests`-style proxies dict (with auth) for direct egress checks."""
    cfg = parse_proxy_config(proxy_server)
    if not cfg:
        return None
    auth = ""
    if cfg["username"]:
        auth = f"{quote(cfg['username'], safe='')}:{quote(cfg['password'], safe='')}@"
    # `requests` only speaks http/https/socks proxies; map https-scheme proxies to http CONNECT.
    scheme = cfg["scheme"]
    if scheme in ("https", ""):
        scheme = "http"
    url = f"{scheme}://{auth}{cfg['host']}:{cfg['port']}"
    return {"http": url, "https": url}


# IP/geo endpoints tried in order. Provider-native HTTPS endpoints come first:
# Bright Data residential zones return 407 for arbitrary third-party hosts
# (ip-api.com, ipinfo.io) but always allow their own geo endpoints, so a real
# credential test must use those to avoid a false "auth failed". HTTPS endpoints
# force a CONNECT tunnel (auth on CONNECT); the plain-HTTP one is a last resort.
PROXY_TEST_ENDPOINTS = (
    "https://geo.brdtest.com/mygeo.json",
    "https://lumtest.com/myip.json",
    "https://ipinfo.io/json",
    "https://api.ipify.org?format=json",
    "http://ip-api.com/json",
)


def _extract_ip_country(data):
    if not isinstance(data, dict):
        return None, ""
    ip = data.get("ip") or data.get("query")
    country = data.get("countryCode") or data.get("country")
    if not country and isinstance(data.get("geo"), dict):
        country = data["geo"].get("country_code") or data["geo"].get("country")
    return ip, str(country or "").strip().lower()


def verify_proxy_egress(proxy_server, expected_country=None, timeout=None, label="upstream_direct"):
    """Route a request through the proxy and report the real exit IP/country.

    Returns dict with at least {ok: bool}. When ok, includes ip/country and
    (if expected_country given) country_match. On failure includes status and
    auth_error (True when the proxy demanded authentication / HTTP 407). Never
    raises. Emits structured [PROXY_AUTH] logs; never logs credentials.
    """
    timeout = timeout or PROXY_GEO_TIMEOUT
    proxies = proxy_requests_dict(proxy_server)
    if not proxies:
        log.info(f"[PROXY_AUTH] {label} status=none error_type=unparseable_proxy")
        return {"ok": False, "error": "unparseable_proxy", "auth_error": False}
    last_error = None
    last_status = None
    auth_header = None
    saw_auth_407 = False
    for endpoint in PROXY_TEST_ENDPOINTS:
        try:
            resp = requests.get(endpoint, proxies=proxies, timeout=timeout)
            last_status = resp.status_code
            if resp.status_code == 407:
                saw_auth_407 = True
                auth_header = auth_header or resp.headers.get("Proxy-Authenticate")
                last_error = f"{endpoint} -> HTTP 407"
                continue
            if resp.status_code != 200:
                last_error = f"{endpoint} -> HTTP {resp.status_code}"
                continue
            ip, country = _extract_ip_country(resp.json())
            result = {"ok": True, "ip": ip, "country": country, "source": endpoint, "status": 200}
            if expected_country:
                expected = str(expected_country).strip().lower()
                result["expected_country"] = expected
                result["country_match"] = bool(country) and country == expected
            log.info(
                f"[PROXY_AUTH] {label} status=200 endpoint={endpoint} "
                f"exit_ip={ip or 'unknown'} exit_country={country or 'unknown'}"
            )
            return result
        except Exception as e:
            last_error = f"{endpoint} -> {type(e).__name__}: {e}"
            continue
    # Every endpoint failed. Classify: a 407 anywhere means the proxy rejected
    # authentication; otherwise it is a connectivity/endpoint problem.
    error_type = "proxy_authentication_required" if saw_auth_407 else "connection_or_endpoint_error"
    log.info(f"[PROXY_AUTH] {label} status={last_status if last_status is not None else 'none'}")
    log.info(f"[PROXY_AUTH] error_type={error_type}")
    log.info(f"[PROXY_AUTH] proxy_authenticate_header={redact_sensitive_text(auth_header) if auth_header else 'none'}")
    return {
        "ok": False,
        "error": last_error or "all_endpoints_failed",
        "status": last_status,
        "auth_error": saw_auth_407,
    }


def is_proxy_auth_error(error):
    error_text = str(error or "").lower()
    return "407" in error_text or "proxy auth" in error_text or "authentication" in error_text


class LocalAuthProxyHandler(socketserver.StreamRequestHandler):
    def handle(self):
        upstream = None
        try:
            first_line = self.rfile.readline(65536)
            if not first_line:
                return

            headers = []
            while True:
                line = self.rfile.readline(65536)
                if not line or line in (b"\r\n", b"\n"):
                    break
                headers.append(line)

            # Record that ClubGG opened a connection through the forwarder, and
            # (for CONNECT) which host it is tunnelling to -- direct evidence of
            # proxied traffic.
            target_host = None
            if first_line.upper().startswith(b"CONNECT "):
                try:
                    target = first_line.split(b" ", 2)[1].decode("ascii", "ignore")
                    target_host = target.rsplit(":", 1)[0] or None
                except Exception:
                    target_host = None
            _forwarder_note_connection(target_host)

            upstream = socket.create_connection(
                (self.server.upstream_host, self.server.upstream_port),
                timeout=30,
            )

            outbound = [first_line.rstrip(b"\r\n")]
            for line in headers:
                name = line.split(b":", 1)[0].strip().lower()
                if name in (b"proxy-authorization", b"proxy-connection"):
                    continue
                outbound.append(line.rstrip(b"\r\n"))
            outbound.append(f"Proxy-Authorization: Basic {self.server.proxy_auth}".encode("ascii"))
            outbound.append(b"Proxy-Connection: keep-alive")
            upstream.sendall(b"\r\n".join(outbound) + b"\r\n\r\n")

            if first_line.upper().startswith(b"CONNECT "):
                response = self._recv_headers(upstream)
                if response:
                    self.connection.sendall(response)
                status_line = response[:64]
                if b" 200 " not in status_line:
                    _forwarder_note_connect_result(False)
                    if b" 407 " in status_line:
                        log.warning(
                            "   Local proxy forwarder: upstream returned 407 "
                            "(proxy auth rejected) - check proxy username/password"
                        )
                    else:
                        log.warning(
                            f"   Local proxy forwarder: upstream CONNECT failed: {status_line!r}"
                        )
                    return
                _forwarder_note_connect_result(True)

            self._tunnel(self.connection, upstream)
        except Exception as e:
            log.debug(f"Local proxy forwarder connection closed: {e}")
        finally:
            try:
                if upstream:
                    upstream.close()
            except Exception:
                pass

    @staticmethod
    def _recv_headers(sock):
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        return data

    @staticmethod
    def _tunnel(client, upstream):
        sockets = [client, upstream]
        while True:
            readable, _, _ = select.select(sockets, [], [], 60)
            if not readable:
                return
            for sock in readable:
                other = upstream if sock is client else client
                data = sock.recv(16384)
                if not data:
                    return
                other.sendall(data)


class ThreadingLocalProxy(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_local_proxy_forwarder(proxy_server):
    config = parse_proxy_config(proxy_server)
    if not config or not config.get("username") or not config.get("password"):
        return proxy_server

    auth_raw = f"{config['username']}:{config['password']}".encode("utf-8")
    server = ThreadingLocalProxy(("127.0.0.1", 0), LocalAuthProxyHandler)
    server.upstream_host = config["host"]
    server.upstream_port = config["port"]
    server.proxy_auth = base64.b64encode(auth_raw).decode("ascii")

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    LOCAL_PROXY_SERVERS.append(server)

    local_proxy = f"http://127.0.0.1:{server.server_address[1]}"
    log.info(f"   Authenticated proxy bridged through local proxy: {local_proxy}")
    return local_proxy


# ── TLS-decrypting MITM forwarder (reads ClubGG API verdicts off the wire) ─────
MITM_PROCS = []
MITM_RESULT_FILE = os.getenv(
    "MITM_RESULT_FILE", os.path.join(SCRIPT_DIR, ".mitm_results.jsonl"))
MITM_ADDON = os.path.join(SCRIPT_DIR, "registration_flow", "mitm_result_addon.py")
# Control file for the POST-registration web avatar change (Me -> avatar pencil -> GGPass
# web app -> Apply). The addon re-reads this on every request so the bot can arm the
# dashboard avatarId right before clicking Apply WITHOUT restarting mitmdump (env is fixed
# at subprocess start). arm_avatar_inject()/clear_avatar_inject() write/clear it.
MITM_AVATAR_ID_FILE = os.getenv(
    "MITM_AVATAR_ID_FILE", os.path.join(SCRIPT_DIR, ".mitm_avatar_id"))

# Avatar catalog (70 selectable avatars). The dashboard's preferred_avatar_key is resolved
# to a catalog avatar_no that the MITM injects into the profile submit, so ANY avatar can
# be chosen regardless of its on-screen position (no scrolling/tab-switching needed).
AVATAR_CATALOG_FILE = os.path.join(SCRIPT_DIR, "registration_flow", "avatar_catalog.json")
_AVATAR_CATALOG = None
# Set per run (from the animator) before the MITM starts; start_mitm_forwarder passes it
# to the addon via MITM_AVATAR_NO / MITM_AVATAR_TY.
PENDING_AVATAR_NO = ""
PENDING_AVATAR_TY = "1"


def _load_avatar_catalog():
    global _AVATAR_CATALOG
    if _AVATAR_CATALOG is None:
        try:
            with open(AVATAR_CATALOG_FILE, "r", encoding="utf-8") as f:
                _AVATAR_CATALOG = (json.load(f) or {}).get("avatars", []) or []
        except Exception as e:
            log.warning(f"   avatar catalog unavailable ({e}); avatar injection disabled")
            _AVATAR_CATALOG = []
    return _AVATAR_CATALOG


def resolve_avatar_no(avatar_key):
    """Resolve a dashboard avatar_key to a catalog (avatar_no, avatar_ty).

    Accepts a raw catalog avatar_no (e.g. "38502" or 38502) or an avatar name
    (e.g. "Einstein", case-insensitive). Legacy positional keys ("avatar_01"..) are
    deliberately NOT resolved: the dashboard resets those to a real avatar_no because its
    old picker's picture order did not match this catalog, so mapping them positionally
    would assign the wrong face. Returns (avatar_no, avatar_ty) as strings, or (None, None)
    if it can't be resolved (caller then leaves the on-screen selection untouched)."""
    cat = _load_avatar_catalog()
    if not cat or avatar_key in (None, ""):
        return (None, None)
    key = str(avatar_key).strip()
    by_no = {str(a.get("avatar_no")): a for a in cat}
    # 1) raw avatar_no
    if key in by_no:
        a = by_no[key]
        return (str(a["avatar_no"]), str(a.get("avatar_ty", 1)))
    # 2) name match
    for a in cat:
        if str(a.get("name", "")).strip().lower() == key.lower():
            return (str(a["avatar_no"]), str(a.get("avatar_ty", 1)))
    # Legacy positional "avatar_NN" (and any other unrecognized value) -> unresolved, to
    # stay consistent with the dashboard, which treats those as invalid and resets them.
    return (None, None)


def set_pending_avatar(avatar_key):
    """Resolve the animator's avatar_key and stage it for the next MITM start."""
    global PENDING_AVATAR_NO, PENDING_AVATAR_TY
    no, ty = resolve_avatar_no(avatar_key)
    PENDING_AVATAR_NO = no or ""
    PENDING_AVATAR_TY = ty or "1"
    if no:
        match = next((a for a in _load_avatar_catalog() if str(a.get("avatar_no")) == no), {})
        log.info(f"   avatar: dashboard key {avatar_key!r} -> avatar_no={no} "
                 f"({match.get('name')} / {match.get('category')}) to inject via MITM")
    elif avatar_key:
        log.warning(f"   avatar: could not resolve key {avatar_key!r} to a catalog avatar; "
                    f"MITM will not override avatar_no (on-screen selection stands)")
    return PENDING_AVATAR_NO


def _free_tcp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def start_mitm_forwarder(proxy_server):
    """Start mitmproxy chained to the assigned proxy (upstream mode + auth), decrypting
    ClubGG's TLS so mitm_result_addon can read API verdicts (nickname accepted/taken)
    into MITM_RESULT_FILE. Returns the local endpoint the system proxy points at, or
    falls back to the plain forwarder if mitmproxy can't be started."""
    config = parse_proxy_config(proxy_server)
    if not config or not config.get("host"):
        return proxy_server
    mitmdump = os.path.join(SCRIPT_DIR, ".venv", "Scripts", "mitmdump.exe")
    if not os.path.isfile(mitmdump):
        mitmdump = "mitmdump"  # fall back to PATH
    port = int(os.getenv("MITM_PORT", "0")) or _free_tcp_port()
    args = [
        mitmdump,
        "--mode", f"upstream:http://{config['host']}:{config['port']}",
        "--ssl-insecure",
        "-s", MITM_ADDON,
        "--listen-host", "127.0.0.1",
        "--listen-port", str(port),
        "-q",
    ]
    if config.get("username"):
        args += ["--upstream-auth", f"{config['username']}:{config.get('password') or ''}"]
    env = os.environ.copy()
    env["MITM_RESULT_FILE"] = MITM_RESULT_FILE
    # Post-registration web avatar change reads its target from this control file each
    # request, so the bot can arm/clear the avatarId without restarting mitmdump. Start it
    # empty so a stale avatarId can never leak into a later run's Apply.
    env["MITM_AVATAR_ID_FILE"] = MITM_AVATAR_ID_FILE
    try:
        clear_avatar_inject()
    except Exception:
        pass
    # Avatar injection: when an avatar was staged for this run, tell the addon to rewrite
    # avatar_no/avatar_ty on the profile submit so any catalog avatar is selectable.
    if PENDING_AVATAR_NO:
        env["MITM_AVATAR_NO"] = PENDING_AVATAR_NO
        env["MITM_AVATAR_TY"] = PENDING_AVATAR_TY or "1"
        log.info(f"   MITM: avatar override armed (avatar_ty={env['MITM_AVATAR_TY']} "
                 f"avatar_no={env['MITM_AVATAR_NO']})")
    # Fresh result file per run so stale verdicts are never read.
    try:
        open(MITM_RESULT_FILE, "w", encoding="utf-8").close()
    except Exception:
        pass
    try:
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env)
    except Exception as e:
        log.warning(f"   MITM: could not start mitmdump ({e}); falling back to plain forwarder")
        return start_local_proxy_forwarder(proxy_server)
    MITM_PROCS.append(proc)
    # Wait for the listener to come up (TLS intercept ready).
    ready = False
    for _ in range(48):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                ready = True
                break
        except Exception:
            time.sleep(0.25)
    local_proxy = f"http://127.0.0.1:{port}"
    log.info(f"   MITM proxy (TLS-decrypting) chained to upstream; local endpoint "
             f"{local_proxy} ready={ready} result_file={MITM_RESULT_FILE}")
    return local_proxy


def stop_mitm_forwarders():
    for p in list(MITM_PROCS):
        try:
            p.terminate()
        except Exception:
            pass
    MITM_PROCS.clear()


def read_nickname_verdict(nickname=None, since_ts=0.0):
    """Return the most recent nickname verdict dict (keys: verdict in
    accepted/taken/error, nickname, result, code) from MITM_RESULT_FILE recorded at or
    after since_ts, optionally filtered to `nickname`. None if no verdict yet."""
    try:
        with open(MITM_RESULT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return None
    best = None
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("type") != "nickname":
            continue
        if float(o.get("ts", 0)) < since_ts:
            continue
        if nickname and o.get("nickname") != nickname:
            continue
        best = o
    return best


def arm_avatar_inject(avatar_id):
    """Arm the MITM to rewrite avatarId on the next GGPass web avatar PUT to `avatar_id`
    (a catalog avatar_no). Written to MITM_AVATAR_ID_FILE, which the addon re-reads per
    request -- no mitmdump restart needed. Returns True if armed."""
    try:
        aid = str(avatar_id or "").strip()
        if not aid.isdigit():
            log.warning(f"   avatar inject NOT armed: {avatar_id!r} is not a numeric avatar_no")
            return False
        with open(MITM_AVATAR_ID_FILE, "w", encoding="utf-8") as f:
            f.write(aid)
        log.info(f"   MITM: web avatar inject armed -> avatarId={aid}")
        return True
    except Exception as e:
        log.warning(f"   arm_avatar_inject failed: {e}")
        return False


def clear_avatar_inject():
    """Disarm the web avatar inject (truncate the control file) so a later Apply is untouched."""
    try:
        with open(MITM_AVATAR_ID_FILE, "w", encoding="utf-8") as f:
            f.write("")
    except Exception:
        pass


def read_avatar_change_verdict(since_ts=0.0, avatar_id=None):
    """Return the most recent web avatar-change verdict dict (keys: verdict in
    accepted/error, avatar_id, status) recorded by the MITM addon at/after since_ts,
    optionally filtered to `avatar_id`. None if the avatar PUT hasn't been seen yet.
    See mitm_result_addon._capture_avatar_change (PUT /v1/onepass/avatars -> 204)."""
    try:
        with open(MITM_RESULT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return None
    want = str(avatar_id) if avatar_id is not None else None
    best = None
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("type") != "avatar_change":
            continue
        if float(o.get("ts", 0)) < since_ts:
            continue
        if want is not None and str(o.get("avatar_id")) != want:
            continue
        best = o
    return best


def read_code_verdict(since_ts=0.0):
    """Return the most recent email verification-code verdict dict recorded by the
    MITM addon at/after since_ts: keys verdict (accepted/wrong/expired/unknown),
    code_field, result, code, status, path. None if the code submit hasn't been
    seen yet. Used to tell the dashboard whether the client's entered code was
    correct, wrong, or needs a resend. See mitm_result_addon._capture_code_verify."""
    try:
        with open(MITM_RESULT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return None
    best = None
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("type") != "code_verify":
            continue
        if float(o.get("ts", 0)) < since_ts:
            continue
        best = o
    return best


# Registration email-code verification (join.ggpass.com onepass). Fingerprint of the
# rejected-code server error, shared with login's EMAIL_CODE_REJECTED (login_verification.py);
# captured 2026-11-24.
REG_VERIFY_REJECTED_FP = "abbb8e050426520c"


def _classify_onepass(o):
    """Map a captured onepass_call record (mitm_result_addon._capture_onepass) to a
    registration verification state, or None if it carries no verdict."""
    path = str(o.get("path") or "")
    status = o.get("status")
    resp = str(o.get("resp") or "")
    fp = o.get("server_error_fingerprint") or ""
    up = resp.upper()
    if "/verification-codes/verify" in path:
        if status == 200:
            return "accepted"
        if status == 429:
            return "rate_limited"
        if isinstance(status, int) and status >= 400:
            if "EXPIRE" in up:
                return "code_expired"
            # fingerprint match, known code string, or any other 4xx on verify = wrong code
            return "code_rejected"
        return None
    if "/verification-codes/send" in path:
        if status == 200 and "onepassverificationcodeid" in resp.lower():
            return "code_sent"
        return None
    if "/auth/sign-up" in path:
        if status == 201 or o.get("has_access_token"):
            return "created"
        return None
    return None


def read_registration_verification_state(since_ts=0.0, want=None):
    """Return the latest registration email-code verification state captured by the MITM
    addon at/after since_ts: a dict {state, captured_at, http_status, path, fingerprint}
    where state is one of accepted/code_rejected/code_expired/rate_limited/code_sent/created,
    or {'state':'none'} if nothing matching yet. `want` optionally restricts to a set of
    states. Drives the Change-2 code accepted/wrong/expired/resend reporting
    (registration_verification.run_verification). Contract: clubgg-registration-onepass-contract."""
    try:
        with open(MITM_RESULT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return {"state": "none"}
    best = None
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("type") != "onepass_call":
            continue
        ts = float(o.get("ts", 0) or 0)
        if ts < since_ts:
            continue
        st = _classify_onepass(o)
        if not st or (want and st not in want):
            continue
        if best is None or ts >= best["captured_at"]:
            best = {"state": st, "captured_at": ts, "http_status": o.get("status"),
                    "path": o.get("path"), "fingerprint": o.get("server_error_fingerprint")}
    return best or {"state": "none"}


def read_onepass_session(since_ts=0.0):
    """Latest captured onepass session context (actiontoken + fields) for the API-based
    resend; None if not captured yet. See mitm_result_addon._capture_session_ctx."""
    try:
        with open(MITM_RESULT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return None
    best = None
    for ln in lines:
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("type") != "onepass_session":
            continue
        if float(o.get("ts", 0) or 0) < since_ts:
            continue
        if o.get("actiontoken"):
            best = o
    return best


def fire_resend_code(animator, since_ts=0.0):
    """API-based email-code resend: POST join.ggpass.com/v1/onepass/verification-codes/send
    with the session's captured actiontoken, routed through the ACCOUNT's proxy -- instead
    of clicking ClubGG's webview resend button (which fails on coordinate/timing and can't
    be reached via CDP). Returns {ok, code_sent, onepass_id, status, error}; code_sent=True
    ONLY when GGPass returns 200 with onepassVerificationCodeId (a real send). Contract:
    clubgg-registration-onepass-contract."""
    ctx = read_onepass_session(since_ts)
    if not ctx or not ctx.get("actiontoken"):
        return {"ok": False, "code_sent": False, "error": "no_actiontoken_captured"}
    email = (animator.get("email") if isinstance(animator, dict) else None) or ctx.get("email")
    body = {
        "actiontoken": ctx["actiontoken"],
        "brandid": ctx.get("brandid") or "CLUBGG",
        "email": email,
        "multifactormethodtype": "EMAIL",
        "siteid": ctx.get("siteid") or "CLUBGG",
        "verificationcodetype": ctx.get("verificationcodetype") or "SIGN_UP",
    }
    proxies = proxy_requests_dict(get_proxy_server(animator or {}))
    url = "https://join.ggpass.com/v1/onepass/verification-codes/send"
    # Replicate the webview's request headers (origin/referer/user-agent/cookies) so GGPass
    # accepts the call; without them it returns 403. requests sets Host/Content-Length/
    # Content-Type itself (the last via json=/data=), so drop those from the captured set.
    headers = {k: v for k, v in (ctx.get("req_headers") or {}).items()
               if k.lower() not in ("content-length", "content-type", "host")}
    headers.setdefault("Accept", "application/json")
    use_json = bool(ctx.get("is_json")) or "json" in (ctx.get("content_type") or "").lower()
    try:
        if use_json:
            r = requests.post(url, json=body, headers=headers, proxies=proxies, timeout=20)
        else:
            r = requests.post(url, data=body, headers=headers, proxies=proxies, timeout=20)
        try:
            j = r.json()
        except Exception:
            j = {}
        ok = (r.status_code == 200)
        onepass_id = j.get("onepassVerificationCodeId") if isinstance(j, dict) else None
        code_sent = bool(ok and onepass_id)
        err = None if code_sent else (str(j.get("code")) if isinstance(j, dict) and j.get("code")
                                      else f"status={r.status_code}")
        log.info(f"[RESEND_API] /send status={r.status_code} code_sent={code_sent} "
                 f"onepass_id={onepass_id} err={err}")
        return {"ok": ok, "code_sent": code_sent, "onepass_id": onepass_id,
                "status": r.status_code, "error": err}
    except Exception as e:
        log.warning(f"[RESEND_API] /send request failed: {e}")
        return {"ok": False, "code_sent": False, "error": str(e)}


def read_registered_country():
    """Return the exit country (2-letter, e.g. 'US') ClubGG derived from the proxy IP
    this run, read from the MITM result file (type 'country'), or None. This is the
    account's actual registered country -- send it to the dashboard so a mismatch with
    the chosen flag is visible."""
    try:
        with open(MITM_RESULT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return None
    for ln in reversed(lines):
        try:
            o = json.loads(ln)
        except Exception:
            continue
        if o.get("type") == "country" and o.get("country"):
            return str(o["country"]).upper()
    return None


def verify_local_forwarder(proxy_server, expected_country=None):
    """Start the local auth forwarder and run the same egress check through it,
    proving the forwarder injects Proxy-Authorization correctly. Returns
    (result_dict, local_proxy_url)."""
    local_proxy = start_local_proxy_forwarder(proxy_server)
    if not local_proxy or local_proxy == proxy_server:
        return {"ok": False, "error": "forwarder_not_started", "auth_error": False}, local_proxy
    result = verify_proxy_egress(local_proxy, expected_country=expected_country, label="local_forwarder")
    return result, local_proxy


# ── Windows system proxy control (so CEF/Vuplex routes through the proxy) ──────
_INTERNET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
SYSTEM_PROXY_BACKUP = None


def _wininet_notify_settings_changed():
    try:
        import ctypes
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, 39, 0, 0)  # INTERNET_OPTION_SETTINGS_CHANGED
        wininet.InternetSetOptionW(0, 37, 0, 0)  # INTERNET_OPTION_REFRESH
    except Exception as e:
        log.debug(f"wininet notify failed: {e}")


def _read_system_proxy():
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS_KEY, 0, winreg.KEY_READ) as key:
        def read(name):
            try:
                return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                return None
        return {"ProxyEnable": read("ProxyEnable"), "ProxyServer": read("ProxyServer")}


def enable_system_proxy_for_clubgg(local_endpoint):
    """Point the Windows (WinINET) system proxy at the local auth forwarder so
    ClubGG's CEF engine -- which ignores the WebView2 switch but honors the
    system proxy -- routes through the assigned proxy. Backs up prior settings
    for restore. Returns the host:port set, or None."""
    global SYSTEM_PROXY_BACKUP
    if sys.platform != "win32" or not local_endpoint:
        return None
    server = str(local_endpoint).split("://", 1)[-1].strip("/")  # host:port
    try:
        import winreg
        if SYSTEM_PROXY_BACKUP is None:
            SYSTEM_PROXY_BACKUP = _read_system_proxy()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS_KEY, 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
        _wininet_notify_settings_changed()
        log.info(f"   System proxy set for ClubGG/CEF -> {server} (WinINET; restored when ClubGG closes)")
        return server
    except Exception as e:
        log.warning(f"   Could not set system proxy for ClubGG: {e}")
        return None


def restore_system_proxy():
    """Restore the Windows system proxy to its pre-run state. Safe to call when
    nothing was changed."""
    global SYSTEM_PROXY_BACKUP
    if sys.platform != "win32" or SYSTEM_PROXY_BACKUP is None:
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS_KEY, 0, winreg.KEY_WRITE) as key:
            enable = SYSTEM_PROXY_BACKUP.get("ProxyEnable")
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(enable) if enable is not None else 0)
            server = SYSTEM_PROXY_BACKUP.get("ProxyServer")
            if server is not None:
                winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, str(server))
            else:
                # There was no ProxyServer originally; remove the one we set so we
                # leave the registry exactly as we found it.
                try:
                    winreg.DeleteValue(key, "ProxyServer")
                except FileNotFoundError:
                    pass
        _wininet_notify_settings_changed()
        log.info("   System proxy restored to pre-run state")
    except Exception as e:
        log.warning(f"   Could not restore system proxy: {e}")
    finally:
        SYSTEM_PROXY_BACKUP = None


# Safety net: never leave the machine proxied if the bot exits unexpectedly.
atexit.register(restore_system_proxy)
atexit.register(stop_mitm_forwarders)


def prepare_proxy_for_webview(proxy_server):
    global LAST_WEBVIEW_PROXY_ENDPOINT
    if not proxy_server:
        LAST_WEBVIEW_PROXY_ENDPOINT = None
        return None
    if USE_MITM:
        endpoint = start_mitm_forwarder(proxy_server)
    elif USE_LOCAL_PROXY_FORWARDER:
        endpoint = start_local_proxy_forwarder(proxy_server)
    else:
        endpoint = proxy_server
    # Remember the endpoint ClubGG was actually pointed at, so the routing check
    # knows which host:port a proxied connection should land on.
    LAST_WEBVIEW_PROXY_ENDPOINT = endpoint
    return endpoint


def get_imap_server(addr):
    domain = addr.split("@")[1].lower()
    servers = {
        "outlook": "outlook.office365.com",
        "hotmail": "outlook.office365.com",
        "live": "outlook.office365.com",
        "gmail": "imap.gmail.com",
        "google": "imap.gmail.com",
        "yahoo": "imap.mail.yahoo.com",
        "web.de": "imap.web.de",
        "gmx": "imap.gmx.net",
    }
    for k, v in servers.items():
        if k in domain:
            return v
    return "imap.gmail.com"


def wait_for_verification_code(addr, pw, timeout=180):
    server = get_imap_server(addr)
    log.info(f"ðŸ“§ Waiting for code from {server} ({addr})...")
    start = time.time()
    while time.time() - start < timeout:
        try:
            mail = imaplib.IMAP4_SSL(server, IMAP_PORT)
            mail.login(addr, pw)
            mail.select("INBOX")
            _, ids = mail.search(None, '(UNSEEN OR (FROM "ggpass") (FROM "clubgg") (SUBJECT "verification"))')
            if ids[0]:
                for mid in reversed(ids[0].split()):
                    _, data = mail.fetch(mid, "(RFC822)")
                    msg = email.message_from_bytes(data[0][1])
                    body = ""
                    if msg.is_multipart():
                        for part in msg.walk():
                            if part.get_content_type() == "text/plain":
                                body = part.get_payload(decode=True).decode("utf-8", errors="ignore")
                                break
                    else:
                        body = msg.get_payload(decode=True).decode("utf-8", errors="ignore")
                    for pat in CODE_PATTERNS:
                        m = re.search(pat, body, re.IGNORECASE)
                        if m:
                            code = m.group(1)
                            mail.store(mid, "+FLAGS", "\\Seen")
                            mail.logout()
                            log.info(f"âœ… Code found: {code}")
                            return code
            mail.logout()
        except Exception as e:
            log.warning(f"IMAP error: {e}")
        elapsed = int(time.time() - start)
        log.info(f"  No code yet ({elapsed}s/{timeout}s)")
        time.sleep(5)
    return None


def get_current_dashboard_code(animator_id):
    for action, params in (
        ("get-code", {"animator_id": animator_id}),
        ("get-task", {"id": animator_id}),
    ):
        try:
            r = api_get(action, params, retries=2, timeout=8)
            if r.get("success"):
                code = extract_dashboard_code(r)
                if code:
                    return code, extract_dashboard_code_timestamp(r)
        except Exception:
            pass
    return None, None


def clear_dashboard_code(animator_id):
    for action, data in (
        ("clear-code", {"animator_id": animator_id}),
        ("submit-code", {"animator_id": animator_id, "code": None}),
    ):
        r = api_post(action, data, retries=2, warn=False, timeout=8)
        if r.get("success"):
            log.info("   Cleared old dashboard verification code")
            return True
    return False


def dashboard_code_is_fresh(code, stale_code=None, code_ts=None, wait_started_at=None):
    if code_ts and wait_started_at:
        if code_ts.tzinfo is None:
            code_ts = code_ts.replace(tzinfo=timezone.utc)
        return code_ts >= wait_started_at
    if stale_code and code == stale_code:
        return False
    return True


def wait_for_code_from_dashboard(animator_id, timeout=180, stale_code=None, wait_started_at=None):
    log.info("ðŸ§‘â€ðŸ’» Waiting for verification code from dashboard...")
    start = time.time()
    while time.time() - start < timeout:
        for action, params in (
            ("get-code", {"animator_id": animator_id}),
            ("get-task", {"id": animator_id}),
        ):
            try:
                r = api_get(action, params, retries=2, timeout=8)
                if r.get("success"):
                    code = extract_dashboard_code(r)
                    if code:
                        code_ts = extract_dashboard_code_timestamp(r)
                        if not dashboard_code_is_fresh(code, stale_code, code_ts, wait_started_at):
                            log.info("  Ignoring old dashboard code; waiting for a fresh entry")
                            continue
                        log.info(f"âœ… Code from dashboard: {code}")
                        return code
            except Exception:
                pass
        latest = fetch_latest_animator({"id": animator_id})
        code = extract_dashboard_code(latest or {})
        if code:
            code_ts = extract_dashboard_code_timestamp(latest or {})
            if dashboard_code_is_fresh(code, stale_code, code_ts, wait_started_at):
                log.info(f"âœ… Code from dashboard: {code}")
                return code
        elapsed = int(time.time() - start)
        log.info(f"  No dashboard code yet ({elapsed}s/{timeout}s)")
        time.sleep(3)
    return None


def wait_for_code_any_source(animator_id, addr, pw, timeout=180):
    stale_code, _ = get_current_dashboard_code(animator_id)
    if stale_code:
        log.info("   Existing dashboard code found; clearing/ignoring it before waiting")
    clear_dashboard_code(animator_id)
    wait_started_at = datetime.now(timezone.utc)

    if not ENABLE_IMAP_CODE_POLLING or not addr or not pw:
        return wait_for_code_from_dashboard(animator_id, timeout, stale_code, wait_started_at)

    result = {"code": None}

    def imap_check():
        c = wait_for_verification_code(addr, pw, timeout)
        if c and not result["code"]:
            result["code"] = c

    def dash_check():
        c = wait_for_code_from_dashboard(animator_id, timeout, stale_code, wait_started_at)
        if c and not result["code"]:
            result["code"] = c

    threading.Thread(target=imap_check, daemon=True).start()
    threading.Thread(target=dash_check, daemon=True).start()
    start = time.time()
    while time.time() - start < timeout:
        if result["code"]:
            return result["code"]
        time.sleep(2)
    return result["code"]


def generate_password():
    suffix = ''.join(random.choices(string.digits, k=4))
    letters = ''.join(random.choices(string.ascii_lowercase, k=2))
    return f"{DEFAULT_PASSWORD_PREFIX}{letters}{suffix}"


# â”€â”€ ClubGG launch with CDP enabled â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def kill_clubgg():
    if sys.platform == "win32":
        os.system("taskkill /f /im ClubGG.exe /im launcher.exe /im msedgewebview2.exe >nul 2>nul")
        # Vuplex CEF browser helpers have image name "Vuplex WebView.vuplex" (NO .exe) and are not
        # matched above. taskkill ignores a wildcard /im when combined with other /im names, so kill
        # them in a separate call; the PowerShell fallback is an exact process-name match.
        os.system('taskkill /f /im "Vuplex WebView*" >nul 2>nul')
        os.system('powershell -NoProfile -Command "Get-Process \'Vuplex WebView.vuplex\' -ErrorAction SilentlyContinue | Stop-Process -Force" >nul 2>nul')
    else:
        os.system("pkill -f ClubGG 2>/dev/null")
    # Stop any decrypting MITM started for this run (it egresses via the proxy).
    stop_mitm_forwarders()
    # ClubGG is gone; return the system proxy to its pre-run state so the machine
    # is not left proxied while idle.
    restore_system_proxy()
    time.sleep(2)


def capture_cdp_failure_screenshot():
    path = os.path.join(SCRIPT_DIR, "debug_cdp_failure.png")
    if not PYAUTOGUI_OK:
        log.warning("   CDP debug screenshot skipped: PyAutoGUI unavailable")
        return None
    try:
        focus_clubgg_window()
    except Exception:
        pass
    try:
        img = pyautogui.screenshot()
        img.save(path)
        log.info(f"   CDP failure screenshot saved: {path}")
        return path
    except Exception as e:
        log.warning(f"   CDP debug screenshot failed: {e}")
        return None


def desktop_automation_ready():
    if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
        return False
    try:
        img = pyautogui.screenshot()
        width, height = img.size
        ready = width > 100 and height > 100
        if ready:
            log.info(f"   GUI automation desktop check passed ({width}x{height})")
        else:
            log.warning(f"   GUI automation desktop check failed: screenshot size {width}x{height}")
        return ready
    except Exception as e:
        log.warning(f"   GUI automation desktop check failed: {e}")
        return False


def cdp_unavailable_result():
    return {
        "success": False,
        "error_code": "cdp_unavailable",
        "error": "CDP endpoint did not appear; GUI fallback may require an active visible desktop",
    }


def relevant_clubgg_processes():
    if sys.platform != "win32":
        return []
    script = r"""
$names = @('launcher.exe','ClubGG.exe','msedgewebview2.exe')
Get-CimInstance Win32_Process |
  Where-Object {
    $_.Name -notin @('powershell.exe','pwsh.exe','cmd.exe','python.exe','pythonw.exe') -and (
      $names -contains $_.Name -or
      ($_.ExecutablePath -and $_.ExecutablePath -like '*\ClubGG\*') -or
      ($_.CommandLine -and $_.CommandLine -like '*\ClubGG\launcher.exe*') -or
      ($_.CommandLine -and $_.CommandLine -like '*\ClubGG.exe*')
    )
  } |
  Select-Object Name, ProcessId, ParentProcessId, CommandLine, CreationDate, ExecutablePath |
  ConvertTo-Json -Depth 3
"""
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if completed.returncode != 0:
            log.warning(f"[PROCESS] snapshot_failed={redact_sensitive_text(completed.stderr.strip())}")
            return []
        raw = completed.stdout.strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        return data if isinstance(data, list) else []
    except Exception as e:
        log.warning(f"[PROCESS] snapshot_error={e}")
        return []


def log_relevant_processes(processes=None):
    processes = processes if processes is not None else relevant_clubgg_processes()
    for proc in processes:
        name = proc.get("Name")
        pid = proc.get("ProcessId")
        ppid = proc.get("ParentProcessId")
        created = proc.get("CreationDate")
        exe = redact_sensitive_text(proc.get("ExecutablePath"))
        cmd = redact_sensitive_text(proc.get("CommandLine"))
        log.info(f"[PROCESS] name={name} pid={pid} parent={ppid} created={created} exe={exe} cmd={cmd}")
    return processes


def process_name_lower(proc):
    return str(proc.get("Name") or "").lower()


def webview2_processes(processes):
    return [p for p in processes if process_name_lower(p) == "msedgewebview2.exe"]


def clubgg_shell_processes(processes):
    return [
        p for p in processes
        if process_name_lower(p) in ("launcher.exe", "clubgg.exe")
        or "clubgg" in str(p.get("ExecutablePath") or "").lower()
    ]


def webview2_proxy_argument_present(processes):
    for proc in webview2_processes(processes):
        cmd = str(proc.get("CommandLine") or "").lower()
        if "--proxy-server=" in cmd:
            return True
    return False


def webview2_remote_debug_ports(processes):
    ports = {CDP_PORT}
    for proc in webview2_processes(processes):
        cmd = str(proc.get("CommandLine") or "")
        for match in re.findall(r"--remote-debugging-port=(\d+)", cmd, flags=re.I):
            try:
                ports.add(int(match))
            except Exception:
                pass
    return sorted(ports)


def fetch_cdp_json(port, path, timeout=2):
    url = f"http://{CDP_HOST}:{port}{path}"
    try:
        response = requests.get(url, timeout=timeout)
        if response.status_code == 200:
            return url, response.json()
    except Exception:
        pass
    return url, None


def clubgg_install_dir():
    return os.path.dirname(CLUBGG_EXE_PATH)


def scan_engine_modules_on_disk():
    """Look in the ClubGG install tree for engine-identifying binaries. This is
    filesystem-only (always readable) and definitively identifies the engine
    regardless of process bitness/introspection limits."""
    root = clubgg_install_dir()
    found = {"libcef": False, "chrome_elf": False, "vuplex": False, "webview2": False}
    try:
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                fl = f.lower()
                if fl == "libcef.dll":
                    found["libcef"] = True
                elif fl == "chrome_elf.dll":
                    found["chrome_elf"] = True
                elif "vuplex" in fl:
                    found["vuplex"] = True
                elif fl == "msedgewebview2.exe" or fl == "embeddedbrowserwebview.dll":
                    found["webview2"] = True
    except Exception as e:
        log.debug(f"scan_engine_modules_on_disk error: {e}")
    return found


def cef_helper_processes(processes):
    """CEF spawns typed subprocesses (--type=renderer/gpu/utility). Detect them
    regardless of executable name."""
    helpers = []
    for p in processes:
        cmd = str(p.get("CommandLine") or "").lower()
        name = process_name_lower(p)
        if "--type=" in cmd or "cefsubprocess" in name or ("cef" in name and name != "libcef.dll"):
            helpers.append(p)
    return helpers


def detect_browser_engine(processes):
    """Identify ClubGG's actual browser engine from on-disk binaries + process
    tree. Logs [ENGINE] evidence. Returns dict(detected, evidence)."""
    disk = scan_engine_modules_on_disk()
    disk_evidence = [k for k, v in disk.items() if v]
    helpers = cef_helper_processes(processes)
    wv = webview2_processes(processes)
    if disk["libcef"] or disk["vuplex"] or helpers:
        engine = "cef"
    elif disk["webview2"] or wv:
        engine = "webview2"
    else:
        engine = "unknown"
    evidence = list(disk_evidence)
    if helpers:
        evidence.append(f"{len(helpers)} cef-helper-process(es)")
    if wv:
        evidence.append("msedgewebview2.exe present")
    log.info(f"[ENGINE] detected={engine}")
    log.info(f"[ENGINE] evidence={', '.join(evidence) or 'none'}")
    for p in clubgg_shell_processes(processes) + helpers:
        log.info(
            f"[ENGINE] process_name={p.get('Name')} pid={p.get('ProcessId')} "
            f"parent_pid={p.get('ParentProcessId')}"
        )
    return {"detected": engine, "evidence": evidence, "disk": disk, "helpers": helpers}


def inspect_cef_command_lines(processes):
    """Report whether the REAL ClubGG/CEF processes carry the Chromium switches
    (as opposed to them merely being set in the launcher's environment)."""
    remote = proxy = user_data = False
    for p in clubgg_shell_processes(processes) + cef_helper_processes(processes):
        cmd = str(p.get("CommandLine") or "").lower()
        if "--remote-debugging-port=" in cmd:
            remote = True
        if "--proxy-server=" in cmd:
            proxy = True
        if "--user-data-dir=" in cmd:
            user_data = True
    log.info(f"[CEF] remote_debugging_argument_present={remote}")
    log.info(f"[CEF] proxy_argument_present={proxy}")
    log.info(f"[CEF] user_data_argument_present={user_data}")
    return {"remote": remote, "proxy": proxy, "user_data": user_data}


def clubgg_outbound_connections(processes):
    """Enumerate established outbound TCP connections owned by the ClubGG process
    tree. Returns a list of safe metadata dicts. Windows-only."""
    if sys.platform != "win32":
        return []
    pids = [p.get("ProcessId") for p in processes if p.get("ProcessId")]
    if not pids:
        return []
    pid_list = ",".join(str(int(p)) for p in pids)
    name_by_pid = {int(p.get("ProcessId")): p.get("Name") for p in processes if p.get("ProcessId")}
    script = (
        f"$pids=@({pid_list}); "
        "Get-NetTCPConnection -State Established -ErrorAction SilentlyContinue | "
        "Where-Object { $pids -contains $_.OwningProcess -and $_.RemoteAddress -notin @('127.0.0.1','::1') } | "
        "Select-Object OwningProcess,RemoteAddress,RemotePort,CreationTime | ConvertTo-Json -Depth 3"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=15,
        )
        raw = (completed.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        conns = []
        for c in data:
            pid = c.get("OwningProcess")
            conns.append({
                "process": name_by_pid.get(int(pid)) if pid else None,
                "pid": pid,
                "remote_host": c.get("RemoteAddress"),
                "remote_port": c.get("RemotePort"),
                "creation_time": str(c.get("CreationTime")),
            })
        return conns
    except Exception as e:
        log.debug(f"clubgg_outbound_connections error: {e}")
        return []


def cdp_port_listening(port=None):
    """Check whether the CDP port has a TCP listener (independent of whether
    /json/version responds), and report the owning PID. Windows-only."""
    port = port or CDP_PORT
    if sys.platform != "win32":
        return {"listening": False, "pid": None}
    script = (
        f"Get-NetTCPConnection -State Listen -LocalPort {port} -ErrorAction SilentlyContinue | "
        "Select-Object -First 1 -ExpandProperty OwningProcess"
    )
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        raw = (completed.stdout or "").strip()
        if raw.isdigit():
            return {"listening": True, "pid": int(raw)}
    except Exception as e:
        log.debug(f"cdp_port_listening error: {e}")
    return {"listening": False, "pid": None}


def discover_cdp_endpoint(processes=None):
    processes = processes if processes is not None else relevant_clubgg_processes()
    for port in webview2_remote_debug_ports(processes):
        version_url, version = fetch_cdp_json(port, "/json/version")
        if not version:
            continue
        list_url, targets = fetch_cdp_json(port, "/json/list")
        endpoint = f"http://{CDP_HOST}:{port}"
        log.info(f"[CDP] endpoint={endpoint} version_url={version_url} browser={version.get('Browser')}")
        if isinstance(targets, list):
            for target in targets:
                log.info(
                    "[CDP] target "
                    f"type={target.get('type')} title={redact_sensitive_text(target.get('title'))} "
                    f"url={redact_sensitive_text(target.get('url'))}"
                )
        else:
            log.info(f"[CDP] targets_url={list_url} targets=[]")
        return {"found": True, "endpoint": endpoint, "version": version, "targets": targets}
    log.info(f"[CDP] endpoint=http://{CDP_HOST}:{CDP_PORT} found=False")
    return {"found": False, "endpoint": None, "version": None, "targets": None}


def proxy_direct_test(animator):
    proxy_server = get_proxy_server(animator or {})
    expected_country, country_field = get_proxy_country_code(animator or {})
    if not proxy_server:
        result = {"ok": False, "error": "missing_proxy", "expected_country": expected_country}
    else:
        result = verify_proxy_egress(proxy_server, expected_country=expected_country)
    log.info(
        "[PROXY] direct_test "
        f"country={result.get('country')} expected={result.get('expected_country')} "
        f"match={result.get('country_match')} healthy={result.get('ok')} "
        f"exit_ip={result.get('ip')} source_field={country_field}"
    )
    if not result.get("ok"):
        log.info(f"[PROXY] direct_test_error={redact_sensitive_text(result.get('error'))}")
    return result


def evaluate_clubgg_proxy_preflight(animator, direct_geo=None, cdp_ready=None, log_processes=True):
    direct_geo = direct_geo or proxy_direct_test(animator)
    time.sleep(1.5)
    processes = relevant_clubgg_processes()
    if log_processes:
        log_relevant_processes(processes)
    cdp = discover_cdp_endpoint(processes)
    traffic = forwarder_traffic_summary()
    # ClubGG can take a few seconds after process start before its engine opens
    # its first connection. If a forwarder is in use but no traffic has arrived
    # yet, wait briefly so we don't wrongly conclude "not proxied".
    if LAST_WEBVIEW_PROXY_ENDPOINT is not None and traffic["connections"] == 0:
        for _ in range(10):
            time.sleep(1.5)
            traffic = forwarder_traffic_summary()
            if traffic["connections"] > 0:
                break
    # ClubGG's auth UI runs on CEF (libcef/Vuplex), not Microsoft WebView2, so
    # msedgewebview2.exe never exists and the CDP port is never exposed. The
    # authoritative proof of routing is therefore not a process name or a CDP
    # port -- it is whether ClubGG actually pushed traffic through the local
    # forwarder that carries the authenticated proxy.
    proxy_in_use = LAST_WEBVIEW_PROXY_ENDPOINT is not None
    traffic_observed = traffic["connections"] > 0
    checks = {
        "PROXY_DIRECT_TEST_PASSED": bool(direct_geo.get("ok") and direct_geo.get("country_match") is not False),
        "CLUBGG_PROCESS_FOUND": bool(clubgg_shell_processes(processes)),
        # Authoritative routing signal (engine-agnostic). If no local forwarder
        # is in use (plain proxy or no proxy), this check is not applicable and
        # is reported True so it does not block.
        "CLUBGG_TRAFFIC_THROUGH_PROXY": bool(traffic_observed or not proxy_in_use),
        # Informational only (kept for the spec's field names). These are
        # WebView2-specific and are expected to be False on this CEF build; they
        # no longer gate registration.
        "WEBVIEW2_PROCESS_FOUND": bool(webview2_processes(processes)),
        "PROXY_ARGUMENT_PRESENT": bool(webview2_proxy_argument_present(processes)),
        "CDP_ENDPOINT_FOUND": bool(cdp.get("found") if cdp_ready is None else (cdp_ready and cdp.get("found"))),
    }
    for key, value in checks.items():
        log.info(f"[PREFLIGHT] {key}={value}")
    log.info(
        f"[PROXY] forwarder connections={traffic['connections']} "
        f"connect_ok={traffic['connect_ok']} connect_failed={traffic['connect_failed']} "
        f"targets={traffic['top_targets']}"
    )
    # Real TCP-level CDP listener check (not just /json/version), plus who owns it.
    port_state = cdp_port_listening()
    log.info(f"[CDP] port_listening={port_state['listening']}")
    log.info(f"[CDP] owning_pid={port_state['pid']}")
    # Confirm from the actual process list whether any real WebView2 process
    # inherited the browser arguments. On this CEF build there is no
    # msedgewebview2.exe at all, which is exactly why the CDP port never opens.
    wv_procs = webview2_processes(processes)
    if not wv_procs:
        log.info(
            "[WEBVIEW2] no msedgewebview2.exe present -> ClubGG uses CEF (libcef/Vuplex), "
            "not Microsoft WebView2; WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS are ignored by this engine"
        )
        log.info("[PREFLIGHT] note=clubgg_webview2_ignored_browser_arguments (informational)")
    else:
        for proc in wv_procs:
            cmd = str(proc.get("CommandLine") or "").lower()
            log.info(
                "[WEBVIEW2] "
                f"pid={proc.get('ProcessId')} parent_pid={proc.get('ParentProcessId')} "
                f"remote_debugging_argument_present={'--remote-debugging-port=' in cmd} "
                f"proxy_argument_present={'--proxy-server=' in cmd} "
                f"user_data_folder_argument_present={'--user-data-dir=' in cmd or 'user_data' in cmd}"
            )
    # Gate only on signals that are real on this engine: the proxy itself works,
    # ClubGG is running, and (when a forwarder is used) ClubGG's traffic went
    # through it. The WebView2/CDP checks are logged but not gated.
    reason = None
    if not checks["PROXY_DIRECT_TEST_PASSED"]:
        reason = "proxy_direct_test_failed"
    elif not checks["CLUBGG_PROCESS_FOUND"]:
        reason = "clubgg_process_not_found"
    elif not checks["CLUBGG_TRAFFIC_THROUGH_PROXY"]:
        reason = "clubgg_traffic_not_through_proxy"
    passed = reason is None
    log.info(f"[WEBVIEW2] proxy_argument_present={checks['PROXY_ARGUMENT_PRESENT']} (informational; CEF engine)")
    log.info(f"[PREFLIGHT] passed={passed} reason={reason or 'ok'}")
    return {
        "passed": passed,
        "reason": reason,
        "checks": checks,
        "direct_geo": direct_geo,
        "processes": processes,
        "cdp": cdp,
        "traffic": traffic,
    }


def fresh_diagnostic_profile_dir():
    base = os.path.join(SCRIPT_DIR, "webview2_profiles")
    os.makedirs(base, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return tempfile.mkdtemp(prefix=f"diagnostic_{stamp}_", dir=base)


def launch_clubgg_with_cdp(animator=None, profile_dir_override=None, set_system_proxy=True):
    """
    Launch ClubGG with WebView2 remote debugging enabled.
    This is the secret sauce: WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS is read
    by the WebView2 runtime and passed to the embedded Chromium engine.

    set_system_proxy=False launches WITHOUT enabling the Windows system proxy
    (the local forwarder is still prepared and LAST_WEBVIEW_PROXY_ENDPOINT is set,
    so a caller can enable it later). This lets ClubGG's Unity update-check at
    startup run DIRECT -- routing it through a residential proxy hangs startup on
    the splash. The caller should enable the system proxy once ClubGG reaches
    welcome, before the GGPass registration webview loads.
    """
    if not os.path.isfile(CLUBGG_EXE_PATH):
        log.error(f"âŒ ClubGG not found at: {CLUBGG_EXE_PATH}")
        return False

    log.info(f"ðŸš€ Launching ClubGG with CDP on port {CDP_PORT}...")
    log.info(f"   ClubGG executable: {CLUBGG_EXE_PATH}")
    raw_proxy = get_proxy_server(animator or {})
    proxy_server = raw_proxy if USE_DASHBOARD_PROXY else None
    if raw_proxy and not USE_DASHBOARD_PROXY:
        log.warning("   Dashboard proxy present but disabled by USE_DASHBOARD_PROXY=0")
    profile_dir = profile_dir_override or get_webview_profile_dir(animator or {})
    if get_device_fingerprint(animator or {}):
        log.info(f"   Using dashboard device fingerprint profile: {os.path.basename(profile_dir)}")
    # Stage the dashboard-assigned avatar so start_mitm_forwarder (below) can tell the addon
    # to inject it into the profile submit. Must run before prepare_proxy_for_webview().
    try:
        _av_key, _ = get_dashboard_field_value(animator or {}, PROFILE_AVATAR_FIELDS)
        set_pending_avatar(_av_key)
    except Exception as e:
        log.warning(f"   avatar staging skipped ({e})")
    # Clear any old ClubGG + stale forwarder/MITM and restore the system proxy BEFORE we
    # start a fresh forwarder/MITM for THIS launch. kill_clubgg() stops MITM procs and
    # restores the proxy, so starting the MITM after it (not before) avoids self-killing
    # the endpoint we are about to point the system proxy at.
    kill_clubgg()
    if proxy_server:
        log.info(f"   Using dashboard proxy: {mask_proxy(proxy_server)}")
        if "@" in proxy_server:
            log.info("   Proxy has username/password; using local auth forwarder for WebView2")
        # Fresh traffic counters so the routing proof reflects only this launch.
        reset_forwarder_stats()
        proxy_server = prepare_proxy_for_webview(proxy_server)

    # ClubGG is CEF (Vuplex): it ignores the WebView2 --proxy-server switch but
    # honors the Windows system proxy. Point the system proxy at our local auth
    # forwarder AFTER kill_clubgg() (which restores it) so CEF actually routes
    # through the assigned proxy. Restored when ClubGG is killed / on exit.
    # NOTE: the system proxy also catches ClubGG's Unity update-check at startup,
    # which HANGS through a residential proxy. set_system_proxy=False defers it so
    # the caller can enable it after startup (before the GGPass webview loads).
    if proxy_server and CLUBGG_USE_SYSTEM_PROXY and LAST_WEBVIEW_PROXY_ENDPOINT and set_system_proxy:
        enable_system_proxy_for_clubgg(LAST_WEBVIEW_PROXY_ENDPOINT)
    elif proxy_server and not set_system_proxy:
        log.info("   System proxy DEFERRED (update check runs direct; caller enables it at welcome)")

    env = os.environ.copy()
    # Enable Chromium remote debugging inside WebView2
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
        f"--remote-debugging-port={CDP_PORT} "
        f"--remote-allow-origins=* "
        f"--disable-features=msSmartScreenProtection"
        f"{proxy_browser_arg(proxy_server)}"
    )
    log.info(f"   WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS set: {bool(env.get('WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'))}")
    log.info(f"   launched ClubGG with WebView2 arguments: {env['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS']}")
    # Optional: dedicated user-data-folder so debug session is isolated
    os.makedirs(profile_dir, exist_ok=True)
    env["WEBVIEW2_USER_DATA_FOLDER"] = profile_dir
    log.info(f"   WEBVIEW2_USER_DATA_FOLDER: {profile_dir}")

    try:
        if sys.platform == "win32" and not is_windows_admin():
            # Need elevation â€” use ShellExecute. (env vars don't pass cleanly via ShellExecute,
            # so we set them at the system level for this process group via a wrapper .bat)
            wrapper = os.path.join(SCRIPT_DIR, "_launch_clubgg.bat")
            with open(wrapper, "w", encoding="utf-8") as f:
                f.write("@echo off\r\n")
                f.write(f'set "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS={env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"]}"\r\n')
                f.write(f'set "WEBVIEW2_USER_DATA_FOLDER={env["WEBVIEW2_USER_DATA_FOLDER"]}"\r\n')
                f.write(f'start "" "{CLUBGG_EXE_PATH}"\r\n')
            import ctypes
            ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", wrapper, None, None, 1)
            if ret <= 32:
                log.error("âŒ ClubGG launch elevation cancelled")
                return False
        else:
            proc = subprocess.Popen([CLUBGG_EXE_PATH], env=env, cwd=os.path.dirname(CLUBGG_EXE_PATH))
            log.info(f"   ClubGG launch command: {CLUBGG_EXE_PATH}")
            log.info(f"   ClubGG process start requested; launcher pid={proc.pid}")
        log.info("âœ… ClubGG process started â€” waiting for CDP endpoint...")
        return True
    except Exception as e:
        log.error(f"âŒ Launch failed: {e}")
        return False


def wait_for_cdp_endpoint(timeout=None):
    """Poll http://127.0.0.1:9222/json/version until WebView2 responds."""
    timeout = timeout or CDP_CONNECT_TIMEOUT
    log.info(f"â³ Waiting up to {timeout}s for CDP endpoint at http://{CDP_HOST}:{CDP_PORT}/json/version")
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = requests.get(f"http://{CDP_HOST}:{CDP_PORT}/json/version", timeout=2)
            if r.status_code == 200:
                data = r.json()
                log.info(f"âœ… CDP ready: {data.get('Browser', 'WebView2')}")
                return True
        except Exception:
            pass
        time.sleep(1)
    log.error(f"âŒ CDP endpoint did not appear within {timeout}s")
    log.error("   Likely cause: this WebView2 build ignores --remote-debugging-port,")
    log.error("   or another security policy is blocking it. Falling back to PyAutoGUI.")
    return False


# â”€â”€ CDP-based registration (PRIMARY) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def register_via_cdp(animator):
    """
    Drive ClubGG by attaching to its WebView2 Chromium engine via CDP.
    Clicks DOM elements directly â€” bypasses synthetic-input blocking.
    """
    if not PLAYWRIGHT_OK:
        return {"success": False, "error": "playwright not installed"}

    email_addr = animator["email"]
    email_pass = animator.get("email_password")
    nickname = None
    password = get_account_password(animator)
    if not password:
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    log.info("=" * 50)
    log.info(f"ðŸŽ¯ CDP registration: {animator['name']} ({email_addr})")
    log.info("   Using dashboard password: ***")
    log.info("=" * 50)

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://{CDP_HOST}:{CDP_PORT}")
            contexts = browser.contexts
            if not contexts:
                return {"success": False, "error": "No CDP context â€” ClubGG may not have loaded"}

            # ClubGG opens its UI as a page inside the default context
            page = None
            for ctx in contexts:
                pages = ctx.pages
                if pages:
                    page = pages[0]
                    break
            if not page:
                # Wait a moment and retry
                time.sleep(3)
                for ctx in contexts:
                    if ctx.pages:
                        page = ctx.pages[0]
                        break
            if not page:
                return {"success": False, "error": "No CDP page found"}

            log.info(f"ðŸ“„ Connected to page: {page.url}")
            page.set_default_timeout(15000)

            def click_text(text):
                """Try multiple ways to click an element matching the text."""
                selectors = [
                    f'button:has-text("{text}")',
                    f'a:has-text("{text}")',
                    f'[role="button"]:has-text("{text}")',
                    f'div:has-text("{text}")',
                    f'text="{text}"',
                ]
                for sel in selectors:
                    try:
                        el = page.locator(sel).first
                        if el.count() > 0 and el.is_visible():
                            el.click()
                            log.info(f"   âœ… Clicked '{text}' via {sel}")
                            return True
                    except Exception:
                        continue
                log.warning(f"   âš ï¸ Could not click '{text}' via DOM")
                return False

            def fill_input(placeholder_or_label, value, sensitive=False):
                """Fill an input by placeholder, label, or aria-label."""
                selectors = [
                    f'input[placeholder*="{placeholder_or_label}" i]',
                    f'input[aria-label*="{placeholder_or_label}" i]',
                    f'input[name*="{placeholder_or_label}" i]',
                ]
                for sel in selectors:
                    try:
                        el = page.locator(sel).first
                        if el.count() > 0 and el.is_visible():
                            el.fill(value)
                            shown = "***" if sensitive else value
                            log.info(f"   âœ… Filled '{placeholder_or_label}' = {shown}")
                            return True
                    except Exception:
                        continue
                # Last-resort: focus first visible empty input and type
                try:
                    inputs = page.locator("input:visible").all()
                    for inp in inputs:
                        if not inp.input_value():
                            inp.fill(value)
                            log.info(f"   âœ… Filled first empty input with '{placeholder_or_label}'")
                            return True
                except Exception:
                    pass
                log.warning(f"   âš ï¸ Could not fill '{placeholder_or_label}'")
                return False

            def cdp_code_screen_visible():
                try:
                    digit_inputs = page.locator('input[maxlength="1"]:visible').all()
                    if len(digit_inputs) >= 4:
                        return True
                    code_input = page.locator('input[placeholder*="code" i], input[aria-label*="code" i], input[name*="code" i], input[placeholder*="verification" i], input[aria-label*="verification" i], input[name*="verification" i]').first
                    verify_button = page.locator('button:has-text("Verify"), [role="button"]:has-text("Verify"), text="Verify"').first
                    return (
                        (code_input.count() > 0 and code_input.is_visible())
                        or (verify_button.count() > 0 and verify_button.is_visible())
                    )
                except Exception:
                    return False

            def wait_for_cdp_code_screen(timeout=12):
                start = time.time()
                while time.time() - start < timeout:
                    if cdp_code_screen_visible():
                        return True
                    page.wait_for_timeout(500)
                return False

            # â”€â”€ Step 1: Join â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            def cdp_registration_tail_visible():
                try:
                    nickname_input = page.locator('input[placeholder*="nickname" i], input[aria-label*="nickname" i], input[name*="nickname" i]').first
                    skip_button = page.locator('button:has-text("Skip"), [role="button"]:has-text("Skip"), text="Skip"').first
                    checkbox = page.locator('input[type="checkbox"]:visible').first
                    done_button = page.locator('button:has-text("Confirm"), [role="button"]:has-text("Confirm"), text="Confirm", button:has-text("Complete"), [role="button"]:has-text("Complete"), text="Complete"').first
                    return (
                        (nickname_input.count() > 0 and nickname_input.is_visible())
                        or (skip_button.count() > 0 and skip_button.is_visible())
                        or (checkbox.count() > 0 and checkbox.is_visible())
                        or (done_button.count() > 0 and done_button.is_visible())
                    )
                except Exception:
                    return False

            def finish_cdp_registration_tail():
                nonlocal nickname

                def nickname_input_locator():
                    return page.locator('input[placeholder*="nickname" i], input[aria-label*="nickname" i], input[name*="nickname" i]').first

                def nickname_field_visible():
                    try:
                        nickname_input = nickname_input_locator()
                        return nickname_input.count() > 0 and nickname_input.is_visible()
                    except Exception:
                        return False

                def nickname_rejection_visible():
                    if nickname_duplicate_warning_visible():
                        return True
                    patterns = ("taken", "unavailable", "already", "invalid", "duplicate", "exists")
                    try:
                        body_text = page.locator("body").inner_text(timeout=1000).lower()
                        return any(pattern in body_text for pattern in patterns) and any(
                            label in body_text for label in ("nickname", "username")
                        )
                    except Exception:
                        return False

                def nickname_step_active():
                    return nickname_field_visible() or nickname_rejection_visible()

                def cdp_later_tail_step_visible():
                    try:
                        skip_button = page.locator('button:has-text("Skip"), [role="button"]:has-text("Skip"), text="Skip"').first
                        checkbox = page.locator('input[type="checkbox"]:visible').first
                        done_button = page.locator('button:has-text("Confirm"), [role="button"]:has-text("Confirm"), text="Confirm", button:has-text("Complete"), [role="button"]:has-text("Complete"), text="Complete", button:has-text("Agree"), [role="button"]:has-text("Agree"), text="Agree", button:has-text("Done"), [role="button"]:has-text("Done"), text="Done"').first
                        return (
                            (skip_button.count() > 0 and skip_button.is_visible())
                            or (checkbox.count() > 0 and checkbox.is_visible())
                            or (done_button.count() > 0 and done_button.is_visible())
                        )
                    except Exception:
                        return False

                def wait_for_cdp_nickname_result(timeout=6):
                    page.wait_for_timeout(1500)
                    start = time.time()
                    while time.time() - start < timeout:
                        if nickname_duplicate_warning_visible():
                            return "duplicate"
                        if nickname_rejection_visible():
                            return "rejected"
                        if nickname_field_visible():
                            return "rejected"
                        if cdp_later_tail_step_visible():
                            return "accepted"
                        page.wait_for_timeout(400)
                    if nickname_duplicate_warning_visible() or nickname_field_visible() or nickname_rejection_visible():
                        return "rejected"
                    return "unknown"

                try:
                    if nickname_step_active():
                        log.info("   CDP registration tail: nickname step detected")
                        mark_profile_setup_required(animator)
                        profile_setup_deadline = time.time() + PROFILE_SETUP_TIMEOUT_SECONDS
                        rejected_username = None
                        while time.time() < profile_setup_deadline:
                            if not nickname_step_active():
                                raise NicknameScreenNotReachedError("Nickname screen disappeared while waiting for updated username")
                            latest_animator, profile_values = wait_for_profile_setup_values(
                                animator,
                                rejected_username=rejected_username,
                                deadline=profile_setup_deadline,
                            )
                            if not profile_values:
                                break
                            candidate = profile_values["preferred_username"]
                            if rejected_username:
                                log.info(f"   new preferred_username received: {candidate}")
                                log.info("   retrying nickname with updated preferred_username")
                            apply_profile_setup_via_cdp(page, profile_values)
                            nickname_input = nickname_input_locator()
                            if not (nickname_input.count() > 0 and nickname_input.is_visible()):
                                raise NicknameScreenNotReachedError("Nickname input disappeared while retrying username")
                            log.info(f"   trying preferred username: {candidate}")
                            nickname_input.fill(candidate)
                            page.wait_for_timeout(500)
                            click_text("Next")
                            result = wait_for_cdp_nickname_result()
                            if result == "accepted":
                                nickname = candidate
                                log.info(f"   nickname accepted: {candidate}")
                                break
                            rejected_username = candidate
                            if result == "duplicate":
                                log.warning("   preferred username rejected; waiting for updated preferred_username")
                            else:
                                log.warning("   preferred username was not accepted; waiting for updated preferred_username")
                            mark_nickname_unavailable(latest_animator or animator)
                            if nickname_step_active():
                                log.info("   still waiting for new preferred_username from dashboard")
                                continue
                            raise NicknameScreenNotReachedError("Nickname screen disappeared after username rejection")
                        if not nickname:
                            raise ProfileSetupTimeoutError(PROFILE_SETUP_TIMEOUT_ERROR)
                except Exception:
                    raise

                if nickname_step_active():
                    raise NicknameConflictError(NICKNAME_CONFLICT_ERROR)

                try:
                    skip_button = page.locator('button:has-text("Skip"), [role="button"]:has-text("Skip"), text="Skip"').first
                    if skip_button.count() > 0 and skip_button.is_visible():
                        log.info("   CDP registration tail: skip step detected")
                        skip_button.click()
                        page.wait_for_timeout(2000)
                except Exception:
                    pass

                try:
                    checkbox = page.locator('input[type="checkbox"]:visible').first
                    if checkbox.count() > 0 and checkbox.is_visible():
                        log.info("   CDP registration tail: final terms step detected")
                        try:
                            checkbox.check()
                        except Exception:
                            checkbox.click()
                        page.wait_for_timeout(500)
                except Exception:
                    pass

                try:
                    done_button = page.locator('button:has-text("Confirm"), [role="button"]:has-text("Confirm"), text="Confirm", button:has-text("Complete"), [role="button"]:has-text("Complete"), text="Complete", button:has-text("Agree"), [role="button"]:has-text("Agree"), text="Agree", button:has-text("Done"), [role="button"]:has-text("Done"), text="Done"').first
                    if done_button.count() > 0 and done_button.is_visible():
                        log.info("   CDP registration tail: final confirm/complete step detected")
                        done_button.click()
                        page.wait_for_timeout(3000)
                except Exception:
                    pass

                click_post_profile_skip_if_visible()
                click_dont_show_again_if_visible()

            log.info("Step 1/9: Click 'Join'")
            if not (click_text("Join") or click_text("Sign Up") or click_text("Sign up")):
                return {"success": False, "error": "Join button not found in DOM"}
            page.wait_for_timeout(2000)

            # â”€â”€ Step 2: Email â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            log.info(f"Step 2/9: Enter email")
            fill_input("email", email_addr) or fill_input("Email", email_addr)
            page.wait_for_timeout(500)

            # â”€â”€ Step 3: Next â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            log.info("Step 3/9: Click 'Next'")
            click_text("Next")
            log.info("   email submit completed; checking for verification code screen")
            if not wait_for_cdp_code_screen(timeout=12):
                log.warning("   verification code screen not reached; not updating dashboard to pending_verification")
                return {
                    "success": False,
                    "error_code": "registration_not_at_code_screen",
                    "error": "Registration did not reach verification code screen",
                }

            # â”€â”€ Step 4: Wait for code â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            log.info("Step 4/9: Wait for verification code")
            log.info("   verification code screen confirmed; updating dashboard to pending_verification")
            update_registration_status(animator["id"], REGISTRATION_STATUS_PENDING_VERIFICATION)
            code = wait_for_code_any_source(animator["id"], email_addr, email_pass, timeout=VERIFICATION_CODE_TIMEOUT_SECONDS)
            if not code:
                mark_verification_timeout(animator, VERIFICATION_CODE_TIMEOUT_SECONDS)
                return {
                    "success": False,
                    "error": f"No verification code received within {VERIFICATION_CODE_TIMEOUT_SECONDS}s",
                    "error_code": REGISTRATION_STATUS_VERIFICATION_TIMEOUT,
                }

            # â”€â”€ Step 5: Code â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            log.info(f"Step 5/9: Enter code {code}")
            # Code may be split into individual digit inputs
            digit_inputs = page.locator('input[maxlength="1"]:visible').all()
            if digit_inputs and len(digit_inputs) >= len(code):
                for i, d in enumerate(code):
                    digit_inputs[i].fill(d)
            else:
                fill_input("code", code) or fill_input("verification", code)
            page.wait_for_timeout(1000)
            click_text("Verify") or click_text("Next")
            page.wait_for_timeout(3000)

            # â”€â”€ Step 6: Use password â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            log.info("Step 6/9: Click 'Use password'")
            click_text("Use password") or click_text("Password")
            page.wait_for_timeout(1500)

            # â”€â”€ Step 7: Password â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
            log.info("Step 7/9: Set password")
            pw_inputs = page.locator('input[type="password"]:visible').all()
            if len(pw_inputs) >= 2:
                pw_inputs[0].fill(password)
                pw_inputs[1].fill(password)
            elif len(pw_inputs) == 1:
                pw_inputs[0].fill(password)
            else:
                fill_input("password", password, sensitive=True)
            page.wait_for_timeout(500)
            click_text("Next")
            page.wait_for_timeout(3000)

            # Alternate complete-sign-up page
            try:
                complete_button = page.locator('button:has-text("Complete"), [role="button"]:has-text("Complete"), text="Complete"').first
                nickname_input = page.locator('input[placeholder*="nickname" i], input[aria-label*="nickname" i], input[name*="nickname" i]').first
                checkbox = page.locator('input[type="checkbox"]:visible').first

                complete_visible = complete_button.count() > 0 and complete_button.is_visible()
                nickname_visible = nickname_input.count() > 0 and nickname_input.is_visible()
                checkbox_visible = checkbox.count() > 0 and checkbox.is_visible()

                if complete_visible and checkbox_visible and not nickname_visible:
                    log.info("   CDP detected alternate Complete Sign Up page")
                    try:
                        checkbox.check()
                    except Exception:
                        try:
                            checkbox.click()
                        except Exception:
                            pass
                    page.wait_for_timeout(500)
                    complete_button.click()
                    page.wait_for_timeout(4000)
                    if cdp_registration_tail_visible():
                        finish_cdp_registration_tail()
            except Exception:
                pass

            # Finish any remaining nickname/survey/terms screens.
            finish_cdp_registration_tail()
            if not nickname:
                raise ProfileSetupTimeoutError("Profile setup did not complete with an accepted username")
            player_id = None
            if click_me_button_if_visible():
                player_id = scrape_player_id_from_me_screen()

            log.info(f"Ã°Å¸Å½â€° CDP registration complete for {animator['name']}")
            return {
                "success": True,
                "clubgg_username": nickname,
                "clubgg_password": password,
                "clubgg_player_id": player_id,
            }
    except ProfileSetupTimeoutError as e:
        mark_profile_setup_timeout(animator)
        kill_clubgg()
        return {"success": False, "error_code": REGISTRATION_STATUS_PROFILE_SETUP_TIMEOUT, "error": str(e)}
    except ProfileSetupSelectionError as e:
        mark_profile_setup_selection_failed(animator, e)
        kill_clubgg()
        return {"success": False, "error_code": PROFILE_SETUP_SELECTION_FAILED_TASK, "error": str(e)}
    except UnknownRegistrationScreenError as e:
        kill_clubgg()
        return {"success": False, "error_code": "unknown_registration_screen", "error": str(e)}
    except NicknameScreenNotReachedError as e:
        log.warning(f"   nickname screen not visible; not entering profile setup wait: {e}")
        return {
            "success": False,
            "error_code": "nickname_screen_not_reached",
            "error": "Registration did not reach nickname/profile screen",
        }
    except NicknameConflictError as e:
        mark_username_required(animator)
        return {"success": False, "error_code": "nickname_conflict", "error": str(e)}
    except Exception as e:
        log.error(f"CDP registration error: {e}")
        log.error(traceback.format_exc())
        return {"success": False, "error": str(e)}


# â”€â”€ PyAutoGUI fallback (kept for emergencies) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def resolve_screenshot_path(image_name, base_dir=None):
    base_dir = base_dir or SCREENSHOTS_DIR
    return os.path.join(base_dir, image_name)


def safe_pyautogui_click(x, y, label="target"):
    if not PYAUTOGUI_OK:
        return False
    try:
        screen_w, screen_h = pyautogui.size()
        safe_x = int(min(max(int(x), 5), max(screen_w - 6, 5)))
        safe_y = int(min(max(int(y), 5), max(screen_h - 6, 5)))
        pyautogui.moveTo(safe_x, safe_y, duration=0.05)
        pyautogui.click(safe_x, safe_y)
        return True
    except Exception as e:
        log.warning(f"   PyAutoGUI click failed for {label}: {e}")
        try:
            screen_w, screen_h = pyautogui.size()
            pyautogui.moveTo(screen_w // 2, screen_h // 2, duration=0.05)
        except Exception:
            pass
        return False


def find_and_click_image(image_name, timeout=10, confidence=0.7, base_dir=None):
    if not PYAUTOGUI_OK:
        return None
    full_path = resolve_screenshot_path(image_name, base_dir=base_dir)
    if not os.path.isfile(full_path):
        return None
    focus_clubgg_window()
    region = get_clubgg_region()
    if not region:
        return None
    start = time.time()
    while time.time() - start < timeout:
        for level in (confidence, confidence - 0.1, confidence - 0.2):
            try:
                loc = pyautogui.locateOnScreen(full_path, confidence=max(0.55, level), region=region)
                if loc:
                    c = pyautogui.center(loc)
                    focus_clubgg_window()
                    if not safe_pyautogui_click(c.x, c.y, image_name):
                        return None
                    time.sleep(0.4)
                    return loc
            except Exception:
                pass
        time.sleep(0.6)
    return None


def locate_image(image_name, timeout=10, confidence=0.7, base_dir=None):
    if not PYAUTOGUI_OK:
        return None
    full_path = resolve_screenshot_path(image_name, base_dir=base_dir)
    if not os.path.isfile(full_path):
        return None
    focus_clubgg_window()
    region = get_clubgg_region()
    if not region:
        return None
    start = time.time()
    while time.time() - start < timeout:
        for level in (confidence, confidence - 0.1, confidence - 0.2):
            try:
                loc = pyautogui.locateOnScreen(full_path, confidence=max(0.55, level), region=region)
                if loc:
                    return loc
            except Exception:
                pass
        time.sleep(0.6)
    return None


def _window_process_name(win):
    hwnd = getattr(win, "_hWnd", None) or getattr(win, "hWnd", None)
    if not hwnd:
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        handle = ctypes.windll.kernel32.OpenProcess(0x1000 | 0x0400, False, pid.value)
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return ""
    return ""


def get_clubgg_windows():
    try:
        import pygetwindow as gw
        wins = [
            w for w in gw.getWindowsWithTitle("ClubGG")
            if w.width > 300 and w.height > 400
        ]
        if not wins:
            return []
        real_app = [
            w for w in wins
            if str(w.title).strip().lower() == "clubgg"
        ]
        blocked_processes = ("powershell", "pwsh", "cmd", "windowsterminal", "conhost", "code", "cursor")
        candidates = [
            w for w in real_app
            if not any(term in _window_process_name(w) for term in blocked_processes)
        ]
        if not candidates:
            titles = ", ".join(str(w.title) for w in wins[:4])
            log.warning(f"ClubGG app window not found; ignoring non-app windows: {titles}")
            return []
        return sorted(candidates, key=lambda w: w.width * w.height, reverse=True)
    except Exception:
        return []


def get_clubgg_region():
    try:
        windows = get_clubgg_windows()
        if not windows:
            return None
        win = windows[0]
        return (max(0, int(win.left)), max(0, int(win.top)), int(win.width), int(win.height))
    except Exception:
        return None


def get_clubgg_window_handle():
    try:
        windows = get_clubgg_windows()
        if not windows:
            return None
        win = windows[0]
        return getattr(win, "_hWnd", None) or getattr(win, "hWnd", None)
    except Exception:
        return None


def minimize_console_windows_for_pyautogui():
    if not PYAUTOGUI_OK:
        return
    if not MINIMIZE_CONSOLE_FOR_PYAUTOGUI:
        return
    try:
        import pygetwindow as gw
        console_terms = ("powershell", "administrator:", "cmd.exe", "command prompt", "windows terminal", "pwsh")
        for win in gw.getAllWindows():
            title = str(win.title or "").strip()
            lowered = title.lower()
            if not title or lowered == "clubgg":
                continue
            if any(term in lowered for term in console_terms):
                try:
                    if not win.isMinimized:
                        win.minimize()
                        time.sleep(0.1)
                except Exception:
                    pass
    except Exception as e:
        log.warning(f"   could not minimize console windows before PyAutoGUI actions: {e}")


def focus_clubgg_window():
    if not PYAUTOGUI_OK:
        return
    try:
        candidates = get_clubgg_windows()
        if not candidates:
            return
        for win in candidates:
            if win.isMinimized:
                win.restore()
            win.activate()
            time.sleep(0.3)
            return
    except Exception:
        pass


def _u32():
    import ctypes
    return ctypes.windll.user32


def get_foreground_window_info():
    """Return (hwnd, title) of the current foreground window (0, '') on failure."""
    try:
        import ctypes
        user32 = _u32()
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return 0, ""
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        return hwnd, buf.value
    except Exception:
        return 0, ""


def get_window_diagnostics(hwnd):
    """Live Win32 facts about a window: title, rect (l,t,w,h), visible, minimized,
    is_foreground. Reads the OS directly (not the stale pygetwindow snapshot)."""
    info = {"hwnd": None, "title": "", "rect": None, "visible": None,
            "minimized": None, "is_foreground": None}
    try:
        import ctypes
        from ctypes import wintypes
        if not hwnd:
            return info
        hwnd = int(hwnd)
        info["hwnd"] = hwnd
        user32 = _u32()
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        info["title"] = buf.value
        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            info["rect"] = (int(rect.left), int(rect.top),
                            int(rect.right - rect.left), int(rect.bottom - rect.top))
        info["visible"] = bool(user32.IsWindowVisible(hwnd))
        info["minimized"] = bool(user32.IsIconic(hwnd))
        info["is_foreground"] = (int(user32.GetForegroundWindow() or 0) == hwnd)
    except Exception:
        pass
    return info


def force_window_foreground(hwnd):
    """Forcefully bring a window to the true foreground, working around the Windows
    SetForegroundWindow foreground-lock via AttachThreadInput. Returns True only if
    the window is verified to actually be the foreground window afterward."""
    try:
        import ctypes
        from ctypes import wintypes
        if not hwnd:
            return False
        hwnd = int(hwnd)
        user32 = _u32()
        kernel32 = ctypes.windll.kernel32
        SW_RESTORE = 9
        SW_SHOW = 5
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)
        fg = int(user32.GetForegroundWindow() or 0)
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        attached_fg = attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid:
                attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)
        finally:
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
        time.sleep(0.25)
        return int(user32.GetForegroundWindow() or 0) == hwnd
    except Exception:
        return False


def force_clubgg_foreground():
    """Bring the ClubGG app window to the true foreground. Returns (ok, hwnd)."""
    hwnd = get_clubgg_window_handle()
    if not hwnd:
        return False, None
    ok = False
    for _ in range(3):
        ok = force_window_foreground(hwnd)
        if ok:
            break
        time.sleep(0.2)
    return ok, int(hwnd)


def move_clubgg_to_primary_display():
    """Move the ClubGG window onto the PRIMARY display if it opened on a secondary one.
    On the headless console the PRIMARY is the virtual-display (VDD), which is the only
    GPU-backed, CAPTURABLE display; the old Basic adapter does not render Unity to a
    capturable surface. ClubGG may remember an old window position on the blind display,
    so we force it onto the primary. No-op if already on primary or no window."""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        try:
            u.SetProcessDPIAware()
        except Exception:
            pass
        hwnd = get_clubgg_window_handle() or find_clubgg_hwnd_including_minimized()
        if not hwnd:
            return False
        hwnd = int(hwnd)
        pw, ph = u.GetSystemMetrics(0), u.GetSystemMetrics(1)  # PRIMARY display size
        r = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        # Already on the primary display (its origin is 0,0..pw,ph)?
        if 0 <= r.left < pw and 0 <= r.top < ph:
            return True
        x = max(0, (pw - w) // 2)
        y = max(0, (ph - h) // 2)
        u.SetWindowPos(hwnd, 0, x, y, 0, 0, 0x0001 | 0x0004)  # SWP_NOSIZE | SWP_NOZORDER
        log.info(f"   moved ClubGG onto the primary (capturable) display at ({x},{y}) "
                 f"[was at ({r.left},{r.top})]")
        return True
    except Exception as e:
        log.warning(f"move_clubgg_to_primary_display failed: {e}")
        return False


def find_clubgg_hwnd_including_minimized():
    """Find ClubGG's top-level window by class ('UnityWndClass') + exact title
    ('ClubGG') EVEN WHEN MINIMIZED/off-screen. get_clubgg_windows() filters minimized
    windows out (their off-screen rect is ~128x22, below the size filter), so use this
    to detect a minimized ClubGG. Returns hwnd (int) or None."""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(h, _l):
            h = int(h)
            cbuf = ctypes.create_unicode_buffer(300)
            u.GetClassNameW(h, cbuf, 300)
            tbuf = ctypes.create_unicode_buffer(300)
            u.GetWindowTextW(h, tbuf, 300)
            if cbuf.value == "UnityWndClass" and tbuf.value.strip().lower() == "clubgg":
                found.append(h)
            return True

        u.EnumWindows(_cb, 0)
        return found[0] if found else None
    except Exception:
        return None


def restore_clubgg_window():
    """If ClubGG is minimized/off-screen, restore it so it can be captured/clicked.
    Returns True if a ClubGG window was found (restoring it if it was minimized)."""
    hwnd = find_clubgg_hwnd_including_minimized()
    if not hwnd:
        return False
    try:
        import ctypes
        u = ctypes.windll.user32
        if u.IsIconic(hwnd):
            log.info("   ClubGG was minimized; restoring it")
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.4)
        force_window_foreground(hwnd)
        time.sleep(0.3)
        return True
    except Exception:
        return False


def capture_clubgg_printwindow(hwnd=None, flag=2):
    """Capture the ClubGG window's OWN device context via PrintWindow with
    PW_RENDERFULLCONTENT (flag=2). This renders the window's real surface directly,
    so it is OCCLUSION-PROOF (a terminal on top cannot corrupt it) and it works for
    Chromium/CEF/Unity GPU windows that PIL's ImageGrab.grab(window=) fails on with
    'screen grab failed'. Returns a PIL RGB image, or None if PrintWindow fails or
    the surface comes back essentially black (which happens for some GPU windows)."""
    if not PYAUTOGUI_OK:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        from PIL import Image
        if hwnd is None:
            hwnd = get_clubgg_window_handle()
        if not hwnd:
            return None
        hwnd = int(hwnd)
        user32 = _u32()
        gdi32 = ctypes.windll.gdi32
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if w <= 0 or h <= 0:
            return None
        hwnd_dc = user32.GetWindowDC(hwnd)
        if not hwnd_dc:
            return None
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
        gdi32.SelectObject(mem_dc, bmp)
        ok = user32.PrintWindow(hwnd, mem_dc, int(flag))

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # negative => top-down rows
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        buffer = ctypes.create_string_buffer(w * h * 4)
        got = gdi32.GetDIBits(mem_dc, bmp, 0, h, buffer,
                              ctypes.byref(bmi), 0)  # DIB_RGB_COLORS
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)
        if not ok or not got:
            return None
        img = Image.frombuffer("RGB", (w, h), buffer.raw, "raw", "BGRX", 0, 1)
        # Reject an essentially-black surface (GPU window that PrintWindow could not
        # render). Sample a coarse grid.
        try:
            px = img.load()
            dark = total = 0
            for yy in range(0, h, max(1, h // 40)):
                for xx in range(0, w, max(1, w // 40)):
                    r, g, b = px[xx, yy][:3]
                    total += 1
                    if r < 12 and g < 12 and b < 12:
                        dark += 1
            if total and dark / total > 0.92:
                return None
        except Exception:
            pass
        return img
    except Exception as e:
        log.warning(f"PrintWindow capture failed: {e}")
        return None


def image_visible(image_name, confidence=0.7, base_dir=None):
    if not PYAUTOGUI_OK:
        return False
    full_path = resolve_screenshot_path(image_name, base_dir=base_dir)
    if not os.path.isfile(full_path):
        return False
    region = get_clubgg_region()
    if not region:
        return False
    try:
        return pyautogui.locateOnScreen(full_path, confidence=confidence, region=region) is not None
    except Exception:
        return False


def find_and_click_any_image(image_names, timeout=10, confidence=0.7, base_dir=None):
    if isinstance(image_names, str):
        image_names = [image_names]
    image_names = [name for name in image_names if name]
    if not image_names:
        return None, None
    per_image_timeout = max(1.2, float(timeout) / max(len(image_names), 1))
    for image_name in image_names:
        loc = find_and_click_image(image_name, timeout=per_image_timeout, confidence=confidence, base_dir=base_dir)
        if loc:
            return image_name, loc
    return None, None


def locate_any_image(image_names, timeout=10, confidence=0.7, base_dir=None):
    if isinstance(image_names, str):
        image_names = [image_names]
    image_names = [name for name in image_names if name]
    if not image_names:
        return None, None
    per_image_timeout = max(1.2, float(timeout) / max(len(image_names), 1))
    for image_name in image_names:
        loc = locate_image(image_name, timeout=per_image_timeout, confidence=confidence, base_dir=base_dir)
        if loc:
            return image_name, loc
    return None, None


def any_image_visible(image_names, confidence=0.7, base_dir=None):
    if isinstance(image_names, str):
        image_names = [image_names]
    for image_name in image_names:
        if image_visible(image_name, confidence=confidence, base_dir=base_dir):
            return image_name
    return None


def wait_for_image_gone(image_name, label, timeout=6):
    start = time.time()
    while time.time() - start < timeout:
        if not image_visible(image_name, confidence=0.65):
            return True
        time.sleep(0.5)
    raise RuntimeError(
        f"{label} did not change after click. "
        "Run the bot from a real Administrator terminal and make sure ClubGG is not blocking synthetic clicks."
    )


def click_required(image_name, label, timeout=10, confidence=0.7, base_dir=None):
    loc = find_and_click_image(image_name, timeout=timeout, confidence=confidence, base_dir=base_dir)
    if not loc:
        folder = os.path.relpath(base_dir or SCREENSHOTS_DIR, SCRIPT_DIR).replace("\\", "/")
        raise RuntimeError(f"Could not find/click {label} using {folder}/{image_name}")
    log.info(f"   PyAutoGUI clicked {label} ({image_name})")
    return loc


REGISTRATION_TERMS_IMAGES = [
    "checkbox_terms_complete_signup.png",
    "checkbox_terms_registration_alt.png",
    "checkbox_terms.png",
]
REGISTRATION_COMPLETE_IMAGES = ["btn_confirm.png", "btn_complete_signup.png"]
REGISTRATION_PASSKEY_SKIP_IMAGES = ["btn_skip_passkey_outline.png", "btn_skip_passkey.png"]
REGISTRATION_PASSKEY_SCREEN_IMAGES = ["passkey_title.png", "passkey_icon.png"]
REGISTRATION_SKIP_7_DAYS_IMAGES = ["dont_show_again.png", "dont_show_7_days_text.png"]
REGISTRATION_PROMO_MODAL_IMAGES = ["promo_get_membership_button.png", "promo_modal_body.png"]
PASSKEY_SKIP_X_RATIO = 0.29
PASSKEY_SKIP_Y_RATIO = 0.485
REGISTRATION_PROFILE_SCREEN_SIGNALS = [
    "profile_create_title.png",
    "profile_edit_chip.png",
    "profile_avatar.png",
    "profile_country.png",
    "profile_flag.png",
    "profile_nickname_field_empty.png",
    "input_nickname.png",
]
NICKNAME_DUPLICATE_WARNING_IMAGE = "nickname_duplicate_warning.png"


def normalize_screen_text(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def registration_screen_text(image):
    if not image:
        return ""
    try:
        return normalize_screen_text(run_windows_ocr_on_pil_image(image) or "")
    except Exception as e:
        log.warning(f"   registration screen OCR failed: {e}")
        return ""


def save_registration_screen_debug(image, state, reasons, text=""):
    if not image:
        return None
    try:
        os.makedirs(DEBUG_SCREENS_DIR, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_state = re.sub(r"[^a-zA-Z0-9_\-]", "_", state or "unknown")
        path = os.path.join(DEBUG_SCREENS_DIR, f"registration_{timestamp}_{safe_state}.png")
        image.save(path)
        meta_path = os.path.splitext(path)[0] + ".txt"
        with open(meta_path, "w", encoding="utf-8") as f:
            f.write(f"state={state}\n")
            f.write(f"reasons={', '.join(reasons or [])}\n")
            if text:
                f.write(f"ocr={text}\n")
        log.info(f"   registration screen debug saved: {path}")
        return path
    except Exception as e:
        log.warning(f"   registration screen debug save failed: {e}")
        return None


def parse_openai_screen_response(data):
    text = data.get("output_text")
    if not text:
        parts = []
        for item in data.get("output", []) or []:
            for content in item.get("content", []) or []:
                value = content.get("text")
                if value:
                    parts.append(value)
        text = " ".join(parts)
    text = normalize_screen_text(text)
    allowed = {
        "complete_signup",
        "country_dropdown",
        "email_verification",
        "passkey",
        "set_password",
        "profile",
        "profile_duplicate",
        "promo",
        "loading",
        "email",
        "unknown",
    }
    aliases = {
        "verification_code": "email_verification",
        "password": "set_password",
    }
    for token in re.findall(r"[a-z_]+", text):
        if token in aliases:
            return aliases[token]
        if token in allowed:
            return token
    for state in allowed:
        if state in text:
            return state
    for old_state, new_state in aliases.items():
        if old_state in text:
            return new_state
    return "unknown"


def ai_screen_classifier(image):
    global SCREEN_CLASSIFIER_LAST_AI_AT
    if not AI_SCREEN_BACKUP_ENABLED or not AI_SCREEN_BACKUP_KEY:
        return None
    if not image:
        return None

    now = time.time()
    if now - SCREEN_CLASSIFIER_LAST_AI_AT < AI_SCREEN_BACKUP_MIN_INTERVAL:
        return None

    try:
        ai_image = image.copy()
        ai_image.thumbnail((768, 768))
        fd, temp_path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            ai_image.save(temp_path, format="JPEG", quality=72)
            with open(temp_path, "rb") as f:
                encoded = base64.b64encode(f.read()).decode("ascii")
        finally:
            try:
                os.remove(temp_path)
            except Exception:
                pass

        digest = hashlib.sha1(encoded.encode("ascii")).hexdigest()
        if digest in SCREEN_CLASSIFIER_AI_CACHE:
            return SCREEN_CLASSIFIER_AI_CACHE[digest]

        SCREEN_CLASSIFIER_LAST_AI_AT = now
        payload = {
            "model": AI_SCREEN_BACKUP_MODEL,
            "input": [{
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            "Classify this ClubGG registration screen. "
                            "Reply with exactly one label from: "
                            "complete_signup, country_dropdown, email_verification, passkey, set_password, "
                            "profile, profile_duplicate, promo, loading, unknown. "
                            "Use country_dropdown when the country picker/search country list is open. "
                            "Use email_verification when code input boxes or a Verify button are visible. "
                            "Use passkey when a Use password button or passkey choice screen is visible. "
                            "Use set_password when password and confirm password fields are visible. "
                            "Use profile_duplicate only when a duplicate/unavailable nickname error is visible. "
                            "Use promo when a membership/WSOP/Get Membership modal is visible."
                        ),
                    },
                    {
                        "type": "input_image",
                        "image_url": f"data:image/jpeg;base64,{encoded}",
                        "detail": "low",
                    },
                ],
            }],
            "max_output_tokens": 16,
        }
        response = requests.post(
            "https://api.openai.com/v1/responses",
            headers={
                "Authorization": f"Bearer {AI_SCREEN_BACKUP_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=AI_SCREEN_BACKUP_TIMEOUT,
        )
        response.raise_for_status()
        state = parse_openai_screen_response(response.json())
        SCREEN_CLASSIFIER_AI_CACHE[digest] = state
        log.info(f"   AI screen backup classified current screen as: {state}")
        return state
    except Exception as e:
        log.warning(f"   AI screen backup failed: {e}")
        return None


def log_registration_screen_state(state, reasons):
    global SCREEN_CLASSIFIER_LAST_STATE
    if state != SCREEN_CLASSIFIER_LAST_STATE:
        reason_text = f" ({', '.join(reasons)})" if reasons else ""
        log.info(f"   registration screen state: {state}{reason_text}")
        SCREEN_CLASSIFIER_LAST_STATE = state


def classify_registration_screen(image=None, use_ocr=True, allow_ai=False, save_unknown=False, log_state=False):
    image = image or capture_clubgg_window_image()
    if not image:
        return "unknown", []

    reasons = []

    def finish(state, state_reasons):
        if log_state:
            log_registration_screen_state(state, state_reasons)
        return state, state_reasons

    if screenshot_looks_like_desktop(image):
        return finish("loading", ["desktop_transition"])

    if promo_modal_color_visible(image=image):
        return finish("promo", ["promo_green_button"])

    hard_image_reasons = []
    text = registration_screen_text(image) if use_ocr else ""
    if text:
        if "get membership" in text or "road to" in text or "wsop" in text or "don't show" in text or "dont show" in text:
            return finish("promo", ["promo_text"])
        if "use password" in text:
            return finish("passkey", ["use_password_text"])
        if "sign in faster" in text or "fingerprint" in text or "passkey" in text:
            return finish("passkey", ["passkey_text"])
        if (
            "create a ggpass account" in text
            or "already have an account" in text
        ):
            return finish("email", ["email_registration_text"])
        if "verification code" in text or "enter code" in text or "code from" in text:
            return finish("email_verification", ["verification_text"])
        if (
            "set your password" in text
            or "must be between 8" in text
            or "at least one numeric digit" in text
            or "password" in text and "confirm" in text
        ):
            return finish("set_password", ["password_text"])
        if "join" in text and ("email" in text or "mail" in text):
            return finish("email", ["email_text"])
        if "search country" in text or "pitcairn" in text or "poland" in text and "portugal" in text:
            return finish("country_dropdown", ["country_dropdown_text"])
        if "complete sign up" in text:
            return finish("complete_signup", ["complete_signup_text"])
        if "loading" in text or "please wait" in text:
            return finish("loading", ["loading_text"])

    if image_visible("input_email.png", confidence=0.65):
        hard_image_reasons.append("email_input")
        return finish("email", hard_image_reasons)
    if image_visible("btn_verify.png", confidence=0.65) and text and (
        "verification" in text or "enter code" in text or "code" in text
    ):
        hard_image_reasons.append("verify_button")
        return finish("email_verification", hard_image_reasons)
    if image_visible("input_code.png", confidence=0.65) and text and (
        "verification" in text or "enter code" in text or "code" in text
    ):
        hard_image_reasons.append("verification_template")
        return finish("email_verification", hard_image_reasons)
    if image_visible("btn_use-password.png", confidence=0.65):
        hard_image_reasons.append("use_password_button")
        return finish("passkey", hard_image_reasons)
    if image_visible("input_password.png", confidence=0.65) or image_visible("confirminput_password.png", confidence=0.65):
        hard_image_reasons.append("password_template")
        return finish("set_password", hard_image_reasons)
    if complete_signup_country_dropdown_open(image=image):
        return finish("country_dropdown", ["country_dropdown_open"])

    if registration_loading_visible(image=image):
        return finish("loading", ["loading_visual"])

    profile_evidence = registration_profile_evidence_visible(image=image, text=text)
    profile_surface = profile_form_surface_visible(image=image)
    if profile_surface:
        reasons.append("profile_surface")
    if profile_evidence:
        reasons.append("profile_evidence")
    if profile_surface and profile_layout_color_visible(image=image):
        reasons.append("profile_layout_color")
        profile_evidence = True

    duplicate_text = bool(
        "duplicate nickname" in text
        or "duplicate" in text and "nickname" in text
        or "already" in text and "nickname" in text
    )
    if duplicate_text:
        reasons.append("duplicate_text")

    duplicate_template = nickname_duplicate_warning_visible() if profile_evidence else False
    if duplicate_template:
        reasons.append("duplicate_template")

    if profile_surface and profile_evidence and (duplicate_text or duplicate_template):
        return finish("profile_duplicate", reasons)

    if text and ("create your profile" in text or "nickname" in text and "next" in text):
        return finish("profile", reasons + ["profile_text"])

    if profile_surface and profile_evidence:
        return finish("profile", reasons)

    if allow_ai:
        ai_state = ai_screen_classifier(image)
        if ai_state and ai_state != "unknown":
            reasons.append("ai_backup")
            return finish(ai_state, reasons)

    if save_unknown:
        save_registration_screen_debug(image, "unknown", reasons, text=text)
    return finish("unknown", reasons)


def require_registration_state(expected_states, context, allow_ai=True, save_unknown=True):
    if isinstance(expected_states, str):
        expected_states = {expected_states}
    else:
        expected_states = set(expected_states)
    image = capture_clubgg_window_image()
    state, reasons = classify_registration_screen(
        image=image,
        use_ocr=True,
        allow_ai=allow_ai,
        save_unknown=save_unknown,
        log_state=True,
    )
    if state in expected_states:
        return state, reasons
    path = save_registration_screen_debug(image, f"unexpected_{state}", reasons)
    raise UnknownRegistrationScreenError(
        f"{context}: expected {sorted(expected_states)}, got {state}"
        + (f"; screenshot={path}" if path else "")
    )


def wait_for_registration_state(expected_states, context, timeout=12, allow_ai=True):
    if isinstance(expected_states, str):
        expected_states = {expected_states}
    else:
        expected_states = set(expected_states)
    start = time.time()
    last_state = "unknown"
    last_reasons = []
    while time.time() - start < timeout:
        image = capture_clubgg_window_image()
        state, reasons = classify_registration_screen(
            image=image,
            use_ocr=True,
            allow_ai=allow_ai and time.time() - start >= 3,
            save_unknown=False,
            log_state=True,
        )
        last_state = state
        last_reasons = reasons
        if state in expected_states:
            return state, reasons
        if state == "loading":
            time.sleep(0.7)
            continue
        time.sleep(0.5)
    path = save_registration_screen_debug(capture_clubgg_window_image(), f"wait_failed_{last_state}", last_reasons)
    raise UnknownRegistrationScreenError(
        f"{context}: expected {sorted(expected_states)}, got {last_state}"
        + (f"; screenshot={path}" if path else "")
    )


def wait_for_stable_registration_state(expected_states, context, timeout=12, consecutive=2, allow_ai=True):
    if isinstance(expected_states, str):
        expected_states = {expected_states}
    else:
        expected_states = set(expected_states)
    start = time.time()
    stable_state = None
    stable_count = 0
    last_state = "unknown"
    last_reasons = []
    while time.time() - start < timeout:
        image = capture_clubgg_window_image()
        state, reasons = classify_registration_screen(
            image=image,
            use_ocr=True,
            allow_ai=allow_ai and time.time() - start >= 3,
            save_unknown=False,
            log_state=True,
        )
        last_state = state
        last_reasons = reasons
        if state == "loading":
            stable_state = None
            stable_count = 0
            time.sleep(0.6)
            continue
        if state in expected_states:
            if state == stable_state:
                stable_count += 1
            else:
                stable_state = state
                stable_count = 1
            if stable_count >= consecutive:
                return state, reasons
        else:
            stable_state = None
            stable_count = 0
        time.sleep(0.5)
    path = save_registration_screen_debug(capture_clubgg_window_image(), f"stable_wait_failed_{last_state}", last_reasons)
    raise UnknownRegistrationScreenError(
        f"{context}: expected stable {sorted(expected_states)}, got {last_state}"
        + (f"; screenshot={path}" if path else "")
    )


def click_registration_action(expected_states, label, image_name=None, x_ratio=None, y_ratio=None, timeout=6, confidence=0.65):
    state, reasons = wait_for_registration_state(
        expected_states,
        f"before clicking {label}",
        timeout=timeout,
        allow_ai=True,
    )
    if image_name:
        try:
            click_required(image_name, label, timeout=3, confidence=confidence)
            return True
        except Exception as e:
            if x_ratio is None or y_ratio is None:
                image = capture_clubgg_window_image()
                path = save_registration_screen_debug(image, f"missing_{normalize_profile_choice(label)}", reasons)
                raise UnknownRegistrationScreenError(
                    f"{label}: image not found on {state} screen; screenshot={path}"
                ) from e
            log.warning(f"   {label} image missed on confirmed {state} screen; using calibrated fallback: {e}")
    if x_ratio is None or y_ratio is None:
        image = capture_clubgg_window_image()
        path = save_registration_screen_debug(image, f"missing_{normalize_profile_choice(label)}", reasons)
        raise UnknownRegistrationScreenError(f"{label}: no safe action target available; screenshot={path}")
    return click_relative_to_clubgg(x_ratio, y_ratio, label)


def nickname_duplicate_warning_visible():
    return image_visible(NICKNAME_DUPLICATE_WARNING_IMAGE, confidence=0.45)


def registration_profile_evidence_visible(image=None, text=""):
    lowered = text or registration_screen_text(image)
    if (
        "set your password" in lowered
        or "must be between 8" in lowered
        or "at least one numeric digit" in lowered
        or "create a ggpass account" in lowered
        or "verification code" in lowered
        or "complete sign up" in lowered
        or "sign in faster" in lowered
        or "get membership" in lowered
    ):
        return False
    if "create your profile" in lowered or "duplicate nickname" in lowered:
        return True
    if "nickname" in lowered and ("country" in lowered or "must be between 4" in lowered or "allows only" in lowered):
        return True

    title = image_visible("profile_create_title.png", confidence=0.66)
    edit = image_visible("profile_edit_chip.png", confidence=0.66)
    nickname = image_visible("input_nickname.png", confidence=0.66) or image_visible("profile_nickname_field_empty.png", confidence=0.66)
    country = image_visible("profile_country.png", confidence=0.66) or image_visible("profile_flag.png", confidence=0.66)
    avatar = image_visible("profile_avatar.png", confidence=0.66)

    if title and (nickname or country or edit):
        return True
    if nickname and country and (edit or avatar):
        return True
    return False


def profile_form_surface_visible(image=None):
    image = image or capture_clubgg_window_image()
    if not image:
        return False
    width, height = image.size
    left = int(width * 0.08)
    right = int(width * 0.92)
    top = int(height * 0.38)
    bottom = int(height * 0.64)
    light_pixels = 0
    total = 0
    for y in range(top, bottom, 5):
        for x in range(left, right, 5):
            r, g, b = image.getpixel((x, y))[:3]
            total += 1
            if r >= 210 and g >= 210 and b >= 210:
                light_pixels += 1
    return total > 0 and (light_pixels / total) >= 0.38


def profile_layout_color_visible(image=None):
    image = image or capture_clubgg_window_image()
    if not image:
        return False
    width, height = image.size

    def gray_ratio(x1, y1, x2, y2):
        left = int(width * x1)
        right = int(width * x2)
        top = int(height * y1)
        bottom = int(height * y2)
        gray = 0
        total = 0
        for y in range(top, bottom, 4):
            for x in range(left, right, 4):
                r, g, b = image.getpixel((x, y))[:3]
                total += 1
                if 205 <= r <= 248 and 205 <= g <= 248 and 205 <= b <= 248 and max(r, g, b) - min(r, g, b) <= 22:
                    gray += 1
        return gray / total if total else 0

    def avatar_signal():
        left = int(width * 0.32)
        right = int(width * 0.68)
        top = int(height * 0.20)
        bottom = int(height * 0.43)
        colored_or_dark = 0
        total = 0
        for y in range(top, bottom, 4):
            for x in range(left, right, 4):
                r, g, b = image.getpixel((x, y))[:3]
                total += 1
                pale = r >= 220 and g >= 220 and b >= 220
                saturated = max(r, g, b) - min(r, g, b) >= 35
                dark = r <= 120 and g <= 120 and b <= 120
                if not pale and (saturated or dark):
                    colored_or_dark += 1
        return total > 0 and (colored_or_dark / total) >= 0.08

    country_row = gray_ratio(0.08, 0.43, 0.92, 0.52)
    nickname_row = gray_ratio(0.08, 0.50, 0.92, 0.61)
    return avatar_signal() and country_row >= 0.22 and nickname_row >= 0.22


def nickname_red_error_visible():
    image = capture_clubgg_window_image()
    if not image:
        return False
    if promo_modal_color_visible(image=image):
        return False
    if not profile_form_surface_visible(image=image):
        return False
    return nickname_red_error_visible_on_image(image)


def nickname_red_error_visible_on_image(image):
    if not image:
        return False
    width, height = image.size

    def count_red_band(x1, y1, x2, y2):
        left = int(width * x1)
        right = int(width * x2)
        top = int(height * y1)
        bottom = int(height * y2)
        red_pixels = 0
        red_rows = 0
        total = 0
        for y in range(top, bottom, 2):
            row_red = 0
            for x in range(left, right, 2):
                r, g, b = image.getpixel((x, y))[:3]
                total += 1
                # ClubGG renders the duplicate message and input border as a
                # soft red that varies with scaling/RDP compression.
                if r >= 125 and r > g + 28 and r > b + 28:
                    red_pixels += 1
                    row_red += 1
            if row_red >= 3:
                red_rows += 1
        return red_pixels, red_rows, total

    # Main nickname input + error text area on the profile page.
    bands = (
        (0.05, 0.48, 0.95, 0.61),
        (0.06, 0.50, 0.94, 0.66),
        (0.10, 0.54, 0.92, 0.60),
    )
    for band in bands:
        red_pixels, red_rows, total = count_red_band(*band)
        if red_pixels > max(10, total * 0.001) or red_rows >= 2:
            return True
    return False


def nickname_error_state_visible():
    image = capture_clubgg_window_image()
    state, reasons = classify_registration_screen(image=image, use_ocr=True)
    if state == "promo":
        return False
    if state == "profile_duplicate":
        log.info(f"   nickname duplicate/error state detected by screen classifier: {', '.join(reasons)}")
        return True
    text = registration_screen_text(image)
    if not registration_profile_evidence_visible(image=image, text=text):
        return False
    if nickname_duplicate_warning_visible():
        log.info("   duplicate nickname warning detected")
        return True
    if nickname_duplicate_ocr_visible():
        log.info("   duplicate nickname text detected by OCR")
        return True
    return False


def nickname_duplicate_ocr_visible():
    image = capture_clubgg_window_image()
    if not image:
        return False
    text = registration_screen_text(image)
    if not registration_profile_evidence_visible(image=image, text=text):
        return False
    width, height = image.size
    crop = image.crop((int(width * 0.04), int(height * 0.42), int(width * 0.96), int(height * 0.68)))
    text = (run_windows_ocr_on_pil_image(crop) or "").lower()
    return "duplicate" in text or "already" in text or "nickname" in text and "use" in text


def create_profile_nickname_screen_visible():
    if not PYAUTOGUI_OK:
        return False
    region = get_clubgg_region()
    if not region:
        return False

    state, _ = classify_registration_screen(use_ocr=True, log_state=True)
    if state in ("complete_signup", "country_dropdown", "promo", "passkey", "email_verification", "set_password", "loading"):
        return False

    terms_visible = any_image_visible(REGISTRATION_TERMS_IMAGES, confidence=0.65)
    passkey_visible = any_image_visible(REGISTRATION_PASSKEY_SCREEN_IMAGES, confidence=0.65)
    if terms_visible or passkey_visible:
        return False

    signals = []
    for image_name in REGISTRATION_PROFILE_SCREEN_SIGNALS:
        if image_visible(image_name, confidence=0.62):
            signals.append(image_name)

    # Current ClubGG profile screen can show a disabled pink Next button while
    # the nickname input artwork differs from screenshots/input_nickname.png.
    next_visible = image_visible("btn_next.png", confidence=0.62)
    if next_visible:
        signals.append("btn_next.png")

    if len(signals) >= 2:
        log.info(f"   profile screen detected by signals: {', '.join(signals[:4])}")
        return True
    return False


def nickname_input_visible():
    return image_visible("input_nickname.png", confidence=0.65)


def registration_nickname_screen_visible():
    state, _ = classify_registration_screen(use_ocr=True, log_state=True)
    if state in ("complete_signup", "country_dropdown", "promo", "passkey", "email_verification", "set_password", "loading"):
        return False
    input_visible = nickname_input_visible()
    duplicate_visible = nickname_duplicate_warning_visible()
    profile_layout_visible = create_profile_nickname_screen_visible()
    if input_visible or duplicate_visible:
        return True
    if profile_layout_visible:
        log.info("   nickname/profile screen indicated by profile layout; input image may be missed")
        return True
    return False


def nickname_screen_visible():
    return (
        registration_nickname_screen_visible()
        or nickname_duplicate_warning_visible()
    )


def registration_complete_signup_page_visible():
    state, _ = classify_registration_screen(use_ocr=True, log_state=True)
    if state in ("complete_signup", "country_dropdown"):
        return True
    terms_visible = any_image_visible(REGISTRATION_TERMS_IMAGES, confidence=0.65)
    complete_visible = image_visible("btn_complete_signup.png", confidence=0.65)
    country_visible = image_visible("complete_signup_country_arrow.png", confidence=0.65)
    passkey_visible = registration_passkey_prompt_visible()
    return complete_visible and (terms_visible or country_visible) and not passkey_visible


def wait_for_post_password_registration_state(timeout=25):
    start = time.time()
    logged_wait = False
    saw_complete_signup = False
    while time.time() - start < timeout:
        state, reasons = classify_registration_screen(use_ocr=True, allow_ai=True, save_unknown=False, log_state=True)
        if state in ("complete_signup", "country_dropdown"):
            saw_complete_signup = True
            return "complete_signup"
        if saw_complete_signup and state in ("unknown", "email_verification", "loading"):
            log.info("   Complete Sign Up was already detected after password; continuing with Complete Sign Up")
            return "complete_signup"
        if state in ("profile", "profile_duplicate", "passkey", "promo"):
            return "tail"
        if state == "loading":
            time.sleep(0.8)
            continue
        if state == "set_password":
            log.warning("   still on set-password screen after password submit")
            time.sleep(0.8)
            continue
        if registration_complete_signup_page_visible():
            return "complete_signup"
        if (
            registration_passkey_prompt_visible()
            or registration_nickname_screen_visible()
            or image_visible("btn_skip.png", confidence=0.60)
        ):
            return "tail"
        if not logged_wait:
            log.info("   waiting for post-password registration screen")
            logged_wait = True
        time.sleep(0.8)
    save_registration_screen_debug(capture_clubgg_window_image(), "unknown_post_password_timeout", [])
    return "unknown"


def complete_signup_country_name(flag_code):
    normalized = normalize_profile_choice(flag_code).lower()
    if normalized in COUNTRY_CODE_TO_NAME:
        return COUNTRY_CODE_TO_NAME[normalized]
    if normalized in FLAG_NAME_ALIASES and FLAG_NAME_ALIASES[normalized]:
        return FLAG_NAME_ALIASES[normalized][0]
    compact_name_map = {
        normalize_profile_choice(name).lower(): name
        for name in COUNTRY_CODE_TO_NAME.values()
    }
    extra_aliases = {
        "usa": "United States",
        "america": "United States",
        "gb": "United Kingdom",
        "uk": "United Kingdom",
        "unitedkingdom": "United Kingdom",
        "greatbritain": "United Kingdom",
        "deu": "Germany",
        "korea": "South Korea",
    }
    compact_name_map.update(extra_aliases)
    if normalized in compact_name_map:
        return compact_name_map[normalized]
    return None


def read_complete_signup_selected_country():
    """OCR the selected-country control at the top of the Complete Sign Up page
    and return the country NAME currently shown there (or None). This is the
    profile flag control, independent of the network proxy country."""
    image = capture_clubgg_window_image()
    if not image:
        return None
    width, height = image.size
    crop = image.crop((int(width * 0.08), int(height * 0.285), int(width * 0.94), int(height * 0.365)))
    text = (run_windows_ocr_on_pil_image(crop) or "").strip()
    if not text:
        return None
    lowered = text.lower()
    for name in COUNTRY_CODE_TO_NAME.values():
        if name.lower() in lowered:
            return name
    return text


def select_complete_signup_country(animator=None):
    # The profile flag (preferred_flag_code) is the country shown on the ClubGG
    # profile. It is INDEPENDENT of proxy_country_code (network routing). We set
    # the profile to preferred_flag_code and NEVER to the proxy country.
    flag_code, flag_field = get_dashboard_field_value(animator or {}, PROFILE_FLAG_FIELDS)
    flag_code = flag_code or "us"
    country = complete_signup_country_name(flag_code)
    proxy_code, _proxy_field = get_proxy_country_code(animator or {})
    log.info(f"[COUNTRY] proxy_country_code={proxy_code}")
    log.info(f"[COUNTRY] preferred_flag_code={flag_code}")
    if not country:
        log.warning(f"   complete-sign-up country selection skipped; unsupported flag={flag_code}")
        log.info("[COUNTRY] selection_failed=True")
        log.info("[STATE] manual_intervention_required")
        image = capture_clubgg_window_image()
        save_registration_screen_debug(image, f"country_unsupported_{flag_code}", [])
        return False

    def country_confirmed():
        # Confirmed only when the top control shows the preferred country AND the
        # dropdown is closed. No accept-on-close-without-confirm shortcut.
        return complete_signup_country_visible(country) and not complete_signup_country_dropdown_open()

    currently_selected = read_complete_signup_selected_country()
    log.info(f"[COUNTRY] currently_selected={currently_selected}")

    # If the profile already shows the preferred country, it is already confirmed;
    # do not disturb the dropdown.
    if bool(currently_selected) and country.lower() in currently_selected.lower():
        log.info("[COUNTRY] dropdown_opened=False")
        log.info(f"[COUNTRY] selected={flag_code}")
        log.info("[COUNTRY] selection_confirmed=True")
        log.info(f"   complete-sign-up profile country already {country}; keeping it")
        return True

    log.info(f"   complete-sign-up profile country target: {flag_code} ({country}); current={currently_selected}")
    dropdown_opened = False
    confirmed = False
    for attempt in range(1, 4):
        arrow_loc = locate_image("complete_signup_country_arrow.png", timeout=2, confidence=0.65)
        if complete_signup_country_dropdown_open():
            dropdown_opened = True
            log.info("   complete-sign-up country dropdown already open; using existing picker")
        else:
            try:
                arrow_loc = click_required("complete_signup_country_arrow.png", "complete-sign-up country dropdown arrow", timeout=4, confidence=0.65)
                dropdown_opened = True
            except Exception as e:
                log.warning(f"   country dropdown arrow image missed; clicking expected arrow position: {e}")
                if click_relative_to_clubgg(0.86, 0.303, "complete-sign-up country dropdown arrow"):
                    dropdown_opened = True
            time.sleep(1.5)
        if not complete_signup_country_dropdown_open():
            log.warning(f"   complete-sign-up country dropdown did not open (attempt {attempt}); retrying")
            continue
        # Type-to-filter (react-select style): type the name, then commit with
        # Enter (highlights + selects the first match); fall back to clicking the
        # first result row if Enter does not commit.
        enter_country_search_text(country, arrow_loc=arrow_loc)
        time.sleep(1.0)
        pyautogui.press("enter")
        time.sleep(1.5)
        if country_confirmed():
            confirmed = True
            log.info(f"   complete-sign-up country selected via keyboard Enter: {country}")
            break
        log.info("   keyboard Enter did not confirm; clicking the first result row")
        click_complete_signup_country_result(arrow_loc=arrow_loc, label="complete-sign-up country search result")
        time.sleep(2.0)
        if country_confirmed():
            confirmed = True
            log.info(f"   complete-sign-up country confirmed after result click: {country}")
            break
        log.warning(f"   complete-sign-up country not confirmed after attempt {attempt}: {country}")

    log.info(f"[COUNTRY] dropdown_opened={dropdown_opened}")
    log.info(f"[COUNTRY] selected={flag_code}")
    if confirmed:
        log.info("[COUNTRY] selection_confirmed=True")
        return True
    # Could not confirm the preferred country -> do NOT continue to terms/Complete.
    log.info("[COUNTRY] selection_confirmed=False")
    log.info("[COUNTRY] selection_failed=True")
    log.info("[STATE] manual_intervention_required")
    image = capture_clubgg_window_image()
    path = save_registration_screen_debug(image, f"country_select_failed_{flag_code}", [])
    log.warning(f"   Complete Sign Up country could not be confirmed as {country}; screenshot={path}")
    return False


def complete_signup_country_dropdown_open(image=None):
    image = image or capture_clubgg_window_image()
    if not image:
        return False
    width, height = image.size
    crop = image.crop((int(width * 0.08), int(height * 0.34), int(width * 0.94), int(height * 0.76)))
    text = run_windows_ocr_on_pil_image(crop) or ""
    lowered = text.lower()
    return "search country" in lowered or "antigua" in lowered or "armenia" in lowered


def registration_loading_visible(image=None):
    image = image or capture_clubgg_window_image()
    if not image:
        return False
    width, height = image.size
    text = registration_screen_text(image)
    if (
        "create a ggpass account" in text
        or "already have an account" in text
        or "complete sign up" in text
        or "verification code" in text
        or "create your profile" in text
    ):
        return False
    # Transitional ClubGG screens are usually mostly pale/blank inside the app
    # with only the black window header and ClubGG logo visible.
    left = int(width * 0.08)
    right = int(width * 0.92)
    top = int(height * 0.20)
    bottom = int(height * 0.82)
    pale = 0
    dark = 0
    total = 0
    for y in range(top, bottom, 8):
        for x in range(left, right, 8):
            r, g, b = image.getpixel((x, y))[:3]
            total += 1
            if r >= 220 and g >= 220 and b >= 225:
                pale += 1
            if r <= 45 and g <= 45 and b <= 45:
                dark += 1
    if total == 0:
        return False
    pale_ratio = pale / total
    dark_ratio = dark / total
    if image_visible("input_email.png", confidence=0.65) or image_visible("btn_next.png", confidence=0.62):
        return False
    return pale_ratio >= 0.72 and dark_ratio <= 0.04


def complete_signup_country_visible(country):
    image = capture_clubgg_window_image()
    if not image:
        return False
    width, height = image.size
    # Only inspect the selected-country control at the top, not the dropdown
    # result list below it.
    crop = image.crop((int(width * 0.08), int(height * 0.285), int(width * 0.94), int(height * 0.365)))
    text = run_windows_ocr_on_pil_image(crop) or ""
    if country.lower() in text.lower():
        return True
    return False


def close_complete_signup_country_dropdown_if_open():
    if not complete_signup_country_dropdown_open():
        return True
    log.warning("   complete-sign-up country dropdown is still open; closing it before terms")
    try:
        pyautogui.press("esc")
    except Exception:
        pass
    time.sleep(0.8)
    if complete_signup_country_dropdown_open():
        click_relative_to_clubgg(0.50, 0.18, "complete-sign-up header area")
        time.sleep(0.8)
    return not complete_signup_country_dropdown_open()


def force_close_complete_signup_country_dropdown(context="before Complete Sign Up action"):
    """Close the Complete Sign Up country dropdown even when OCR misses it."""
    log.info(f"   ensuring complete-sign-up country dropdown is closed ({context})")
    focus_clubgg_window()
    for _ in range(2):
        try:
            pyautogui.press("esc")
        except Exception:
            pass
        time.sleep(0.35)
    if complete_signup_country_dropdown_open():
        # Click a stable area above the country control/dropdown only if Esc did
        # not close it. Avoid touching the country row when selection is skipped.
        click_relative_to_clubgg(0.50, 0.49, "Complete Sign Up title area")
        time.sleep(0.7)
    if complete_signup_country_dropdown_open():
        log.warning("   complete-sign-up country dropdown still appears open after forced close")
        return False
    return True


def finish_complete_signup_page(animator=None):
    require_registration_state(("complete_signup", "country_dropdown"), "before Complete Sign Up actions")
    log.info("   Registration complete-sign-up page detected")
    if SELECT_COMPLETE_SIGNUP_COUNTRY:
        country_confirmed_ok = select_complete_signup_country(animator)
        time.sleep(0.8)
        if not country_confirmed_ok:
            # Preferred profile country not confirmed -> stop here. Do not click
            # the terms checkbox or Complete with the wrong country selected.
            image = capture_clubgg_window_image()
            path = save_registration_screen_debug(image, "country_selection_manual_required", [])
            raise UnknownRegistrationScreenError(
                f"Complete Sign Up country not confirmed; manual intervention required (screenshot={path})"
            )
    else:
        log.info("   complete-sign-up country selection skipped; using proxy/preselected country")
    if complete_signup_country_dropdown_open():
        if not close_complete_signup_country_dropdown_if_open():
            image = capture_clubgg_window_image()
            path = save_registration_screen_debug(image, "country_dropdown_stuck_open", [])
            raise UnknownRegistrationScreenError(f"Complete Sign Up country dropdown stayed open; screenshot={path}")
    force_close_complete_signup_country_dropdown("before terms checkbox")
    if not registration_complete_signup_page_visible():
        log.warning("   Complete Sign Up page was not reclassified before terms; continuing with known terms/Complete positions")
    for terms_attempt in range(1, 3):
        if terms_attempt > 1:
            log.warning("   retrying terms checkbox after closing country dropdown")
            force_close_complete_signup_country_dropdown("before terms retry")
        try:
            click_any_required(
                REGISTRATION_TERMS_IMAGES,
                "terms checkbox on complete-sign-up page",
                timeout=5,
                confidence=0.65,
            )
        except Exception as e:
            log.warning(f"   terms checkbox image missed; clicking expected checkbox position: {e}")
            click_relative_to_clubgg(0.105, 0.64, "terms checkbox on complete-sign-up page")
        time.sleep(0.8)
        state, _reasons = classify_registration_screen(
            use_ocr=True,
            allow_ai=False,
            save_unknown=False,
            log_state=True,
        )
        if state != "country_dropdown":
            break
    log.info("[COUNTRY] terms_checked=True")
    if complete_signup_country_dropdown_open():
        force_close_complete_signup_country_dropdown("before Complete button")
    try:
        click_required("btn_complete_signup.png", "Complete button on complete-sign-up page", timeout=8, confidence=0.65)
    except Exception as e:
        log.warning(f"   Complete image missed; clicking expected Complete button position: {e}")
        click_relative_to_clubgg(0.50, 0.735, "Complete button on complete-sign-up page")
    wait_for_stable_registration_state(
        ("passkey", "profile", "profile_duplicate", "promo", "complete_signup"),
        "after submitting Complete Sign Up",
        timeout=12,
        consecutive=2,
        allow_ai=True,
    )
    log.info("   Registration complete-sign-up submitted; waiting for passkey/profile/skip tail")


def registration_passkey_prompt_visible():
    state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
    return state == "passkey"


def wait_after_passkey_skip(timeout=14):
    """Passkey dismissal can show transition frames; do not fail a confirmed Skip click."""
    start = time.time()
    last_state = "unknown"
    last_reasons = []
    while time.time() - start < timeout:
        elapsed = time.time() - start
        image = capture_clubgg_window_image()
        state, reasons = classify_registration_screen(
            image=image,
            use_ocr=True,
            allow_ai=elapsed >= 4,
            save_unknown=False,
            log_state=True,
        )
        last_state = state
        last_reasons = reasons
        if state in ("profile", "profile_duplicate", "promo", "passkey"):
            log.info(f"   passkey Skip result screen: {state}")
            return state
        if state in ("loading", "unknown", "email_verification", "set_password", "complete_signup", "country_dropdown"):
            time.sleep(0.8)
            continue
        time.sleep(0.8)
    path = save_registration_screen_debug(
        capture_clubgg_window_image(),
        f"post_passkey_unstable_{last_state}",
        last_reasons,
    )
    log.warning(
        "   passkey Skip was clicked, but the next screen did not stabilize; "
        f"continuing to tail/profile handler; screenshot={path}"
    )
    return last_state


def click_registration_passkey_skip():
    state, reasons = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
    if state != "passkey":
        log.info(f"   passkey action skipped; current screen is {state}")
        return False
    image_name, loc = find_and_click_any_image(
        REGISTRATION_PASSKEY_SKIP_IMAGES,
        timeout=3,
        confidence=0.65,
    )
    if loc:
        log.info(f"   PyAutoGUI clicked passkey Skip button ({image_name})")
        wait_after_passkey_skip()
        return True
    log.warning("   Passkey Skip image not found; clicking expected left-button position")
    clicked = click_relative_to_clubgg(PASSKEY_SKIP_X_RATIO, PASSKEY_SKIP_Y_RATIO, "passkey Skip button")
    if clicked:
        wait_after_passkey_skip()
    return clicked


def handle_initial_passkey_after_complete(timeout=12):
    start = time.time()
    time.sleep(2)
    while time.time() - start < timeout:
        state, reasons = classify_registration_screen(use_ocr=True, allow_ai=time.time() - start >= 3, save_unknown=False, log_state=True)
        if state in ("profile", "profile_duplicate"):
            log.info("   profile screen visible after complete-sign-up/passkey gate")
            return True
        if state == "passkey":
            log.info("   passkey screen detected after complete-sign-up")
            click_registration_passkey_skip()
            time.sleep(3)
            return True
        if state == "promo":
            return True
        if state == "loading":
            time.sleep(0.8)
            continue
        if state in ("complete_signup", "country_dropdown"):
            finish_complete_signup_page()
            time.sleep(2)
            continue
        if state == "unknown" and time.time() - start >= 4:
            path = save_registration_screen_debug(capture_clubgg_window_image(), "unknown_after_complete_signup", reasons)
            raise UnknownRegistrationScreenError(
                f"after Complete Sign Up: expected passkey/profile/promo, got unknown; screenshot={path}"
            )
        time.sleep(0.8)
    return False


def capture_registration_tail_debug_screenshot():
    path = os.path.join(SCRIPT_DIR, "debug_registration_tail.png")
    try:
        image = capture_clubgg_window_image()
        if image:
            image.save(path)
            log.info(f"   Registration tail debug screenshot saved: {path}")
            return path
    except Exception as e:
        log.warning(f"   Registration tail debug screenshot failed: {e}")
    return None


def registration_legacy_tail_visible():
    return (
        registration_nickname_screen_visible()
        or registration_passkey_prompt_visible()
        or image_visible("btn_skip.png", confidence=0.65)
        or any_image_visible(REGISTRATION_TERMS_IMAGES, confidence=0.65)
        or any_image_visible(REGISTRATION_COMPLETE_IMAGES, confidence=0.65)
    )


def registration_later_tail_step_visible():
    state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, log_state=True)
    if state in ("promo", "passkey"):
        return True
    return (
        image_visible("btn_skip.png", confidence=0.55)
        or any_image_visible(REGISTRATION_SKIP_7_DAYS_IMAGES, confidence=0.60)
        or bool(promo_modal_visible(timeout=0.4))
    )


def wait_for_legacy_nickname_result(timeout=6):
    time.sleep(2.5)
    start = time.time()
    last_state = "unknown"
    while time.time() - start < timeout:
        elapsed = time.time() - start
        image = capture_clubgg_window_image()
        state, reasons = classify_registration_screen(
            image=image,
            use_ocr=True,
            allow_ai=elapsed >= 3,
            save_unknown=elapsed >= 3,
            log_state=True,
        )
        last_state = state
        if state == "promo":
            log.info(f"   nickname submit advanced to promo screen: {', '.join(reasons)}")
            return "accepted"
        if state == "passkey":
            log.info(f"   nickname submit advanced to passkey screen: {', '.join(reasons)}")
            return "accepted"
        if state == "profile_duplicate":
            log.info(f"   nickname rejected on profile screen: {', '.join(reasons)}")
            return "duplicate"
        if state == "profile":
            text = registration_screen_text(image)
            if nickname_red_error_visible_on_image(image) or "duplicate nickname" in text:
                log.info("   nickname rejected on visible profile screen by red/error text")
                return "duplicate"
        if registration_later_tail_step_visible():
            return "accepted"
        time.sleep(0.4)

    image = capture_clubgg_window_image()
    state, reasons = classify_registration_screen(image=image, use_ocr=True, allow_ai=True, save_unknown=True, log_state=True)
    if state == "promo":
        log.info(f"   nickname submit advanced to promo screen after wait: {', '.join(reasons)}")
        return "accepted"
    if state == "passkey":
        log.info(f"   nickname submit advanced to passkey screen after wait: {', '.join(reasons)}")
        return "accepted"
    if state == "profile_duplicate":
        log.info(f"   nickname rejected on profile screen after wait: {', '.join(reasons)}")
        return "duplicate"
    if state == "profile":
        text = registration_screen_text(image)
        if nickname_red_error_visible_on_image(image) or "duplicate nickname" in text:
            log.info("   nickname rejected on visible profile screen after wait by red/error text")
            return "duplicate"
        log.warning("   profile screen still visible after nickname submit; treating username as rejected")
        return "duplicate"
    if registration_nickname_screen_visible():
        log.warning(f"   nickname/profile screen still visible after submit ({state or last_state}); treating username as rejected")
        return "duplicate"
    if state == "unknown":
        log.warning("   nickname result is unknown after submit; refusing to guess accepted/rejected")
        return "unknown"
    return "accepted"


def click_next_after_nickname():
    return click_registration_action(
        ("profile", "profile_duplicate"),
        "Next button after nickname",
        image_name="btn_next.png",
        x_ratio=0.50,
        y_ratio=0.72,
        timeout=8,
        confidence=0.62,
    )


def wait_for_registration_nickname_screen(timeout=18):
    start = time.time()
    while time.time() - start < timeout:
        if registration_nickname_screen_visible():
            return True
        time.sleep(0.8)
    return False


def finish_registration_legacy_tail(animator, timeout=30):
    current_nickname = None
    profile_setup_deadline = time.time() + PROFILE_SETUP_TIMEOUT_SECONDS
    start = time.time()
    handled_any = False
    logged_no_nickname_screen = False

    def attempt_nickname_step(force_profile_actions=False):
        nonlocal current_nickname
        state, reasons = classify_registration_screen(use_ocr=True, allow_ai=True, save_unknown=True, log_state=True)
        if state in ("complete_signup", "country_dropdown"):
            log.info(f"   Profile setup requested but Complete Sign Up is active ({state}); finishing it first")
            finish_complete_signup_page(animator)
            time.sleep(2)
            return
        if state not in ("profile", "profile_duplicate"):
            raise UnknownRegistrationScreenError(
                f"profile setup blocked: expected profile/profile_duplicate, got {state}"
            )
        log.info("   Registration tail: nickname step detected")
        if force_profile_actions:
            log.info("   profile screen confirmed by fallback classifier signals; continuing profile setup")
        else:
            log.info("   nickname screen confirmed; waiting for dashboard profile setup")
        mark_profile_setup_required(animator)
        rejected_username = None
        profile_setup_applied = False
        while time.time() < profile_setup_deadline:
            if not get_clubgg_region():
                raise NicknameScreenNotReachedError("ClubGG window unavailable during profile setup")
            latest_animator, profile_values = wait_for_profile_setup_values(
                animator,
                rejected_username=rejected_username,
                deadline=profile_setup_deadline,
            )
            if not profile_values:
                break
            if profile_values.get("profile_already_accepted"):
                current_nickname = current_nickname or profile_values.get("preferred_username")
                log.info("   nickname/profile screen already advanced; treating profile setup as accepted")
                return
            current_nickname = profile_values["preferred_username"]
            if rejected_username:
                log.info(f"   new preferred_username received: {current_nickname}")
                log.info("   retrying nickname with updated preferred_username")
            if not profile_setup_applied:
                apply_profile_setup_via_pyautogui(profile_values)
                profile_setup_applied = True
            log.info(f"   trying preferred username: {current_nickname}")
            enter_nickname(current_nickname)
            click_next_after_nickname()
            result = wait_for_legacy_nickname_result()
            if result == "accepted":
                log.info(f"   nickname accepted: {current_nickname}")
                return
            if promo_modal_visible(timeout=0.8) or registration_later_tail_step_visible():
                log.info("   profile advanced to promo/tail after nickname submit")
                log.info(f"   nickname accepted: {current_nickname}")
                return
            rejected_username = current_nickname
            if result == "duplicate":
                log.warning("   preferred username rejected; waiting for updated preferred_username")
            else:
                log.warning("   preferred username was not accepted; waiting for updated preferred_username")
            mark_nickname_unavailable(latest_animator or animator)
            if registration_nickname_screen_visible():
                log.info("   still waiting for new preferred_username from dashboard")
                continue
            if get_clubgg_region():
                log.warning("   nickname screen image missed after rejection; staying on profile workflow for new username")
                continue
            raise NicknameScreenNotReachedError("Nickname screen disappeared after username rejection")
        raise ProfileSetupTimeoutError(PROFILE_SETUP_TIMEOUT_ERROR)

    while time.time() - start < timeout:
        handled_step = False
        state, reasons = classify_registration_screen(use_ocr=True, allow_ai=True, save_unknown=False, log_state=True)

        if state in ("complete_signup", "country_dropdown"):
            log.info(f"   Registration tail: Complete Sign Up still active ({state}); finishing it before profile setup")
            finish_complete_signup_page(animator)
            handled_any = True
            handled_step = True
            time.sleep(2)
            continue

        if state == "promo":
            if current_nickname:
                log.info("   Registration tail: promo screen visible after nickname; final cleanup")
                cleanup_registration_final_screens_best_effort()
                return current_nickname
            log.warning("   Registration tail: promo visible before accepted nickname was recorded; continuing cleanup cautiously")
            cleanup_registration_final_screens_best_effort()
            return current_nickname

        if state == "loading":
            time.sleep(0.8)
            continue

        if state in ("email_verification", "set_password"):
            path = save_registration_screen_debug(capture_clubgg_window_image(), f"wrong_tail_state_{state}", reasons)
            raise UnknownRegistrationScreenError(
                f"Registration tail handler received {state}; refusing to run tail actions"
                + (f"; screenshot={path}" if path else "")
            )

        if state == "unknown":
            path = save_registration_screen_debug(capture_clubgg_window_image(), "unknown_registration_tail", reasons)
            raise UnknownRegistrationScreenError(f"Registration tail screen is unknown; screenshot={path}")

        if registration_nickname_screen_visible():
            attempt_nickname_step()
            handled_any = True
            handled_step = True
            continue

        if registration_passkey_prompt_visible():
            log.info("   Registration tail: passkey prompt detected")
            click_registration_passkey_skip()
            if current_nickname:
                log.info("   post-nickname passkey Skip dismissed; continuing final cleanup")
                time.sleep(3)
                handled_any = True
                handled_step = True
                continue
            log.info("   passkey dismissed; checking for nickname/profile screen")
            if wait_for_registration_nickname_screen(timeout=18):
                log.info("   nickname/profile screen confirmed after passkey skip")
                attempt_nickname_step()
            elif registration_passkey_prompt_visible():
                log.warning("   passkey prompt still visible after skip")
            else:
                image = capture_clubgg_window_image()
                state, reasons = classify_registration_screen(image=image, use_ocr=True, allow_ai=True, save_unknown=True, log_state=True)
                if state in ("profile", "profile_duplicate"):
                    log.info("   profile screen confirmed after passkey skip by state classifier")
                    attempt_nickname_step()
                elif state == "promo":
                    log.info("   promo screen appeared after passkey skip")
                    cleanup_registration_final_screens_best_effort()
                    return current_nickname
                elif state in ("loading", "unknown", "email_verification", "set_password"):
                    log.warning(
                        f"   after passkey skip screen is still settling ({state}); "
                        "continuing tail/profile wait"
                    )
                    handled_any = True
                    handled_step = True
                    time.sleep(1.5)
                    continue
                else:
                    path = save_registration_screen_debug(image, f"post_passkey_{state}", reasons)
                    raise UnknownRegistrationScreenError(
                        f"after passkey skip: expected profile/profile_duplicate/promo, got {state}; screenshot={path}"
                    )
            handled_any = True
            handled_step = True
            continue

        if not logged_no_nickname_screen:
            log.info(f"   nickname/profile screen not active yet; current tail state is {state}")
            logged_no_nickname_screen = True

        if registration_nickname_screen_visible():
            attempt_nickname_step()
            handled_any = True
            handled_step = True
            continue

        if image_visible("btn_skip.png", confidence=0.65):
            log.info("   Registration tail: skip step detected")
            click_required("btn_skip.png", "Skip button", timeout=8)
            time.sleep(2)
            handled_any = True
            handled_step = True
            continue

        if any_image_visible(REGISTRATION_TERMS_IMAGES, confidence=0.65):
            log.info("   Registration tail: final terms step detected")
            click_any_required(
                REGISTRATION_TERMS_IMAGES,
                "registration terms checkbox",
                timeout=10,
                confidence=0.65,
            )
            time.sleep(0.8)
            handled_any = True
            handled_step = True
            continue

        if registration_passkey_prompt_visible():
            continue

        if any_image_visible(REGISTRATION_COMPLETE_IMAGES, confidence=0.65):
            log.info("   Registration tail: final confirm/complete step detected")
            click_any_required(
                REGISTRATION_COMPLETE_IMAGES,
                "registration confirm/complete button",
                timeout=10,
                confidence=0.65,
            )
            time.sleep(3)
            handled_any = True
            handled_step = True
            continue

        if handled_any:
            break
        if not handled_step:
            time.sleep(0.5)

    if not handled_any:
        log.info("   Registration tail: no additional legacy screens detected")
        capture_registration_tail_debug_screenshot()
        if get_clubgg_region():
            state, reasons = classify_registration_screen(use_ocr=True, allow_ai=True, save_unknown=True, log_state=True)
            if state in ("complete_signup", "country_dropdown"):
                log.info(f"   Registration tail fallback found Complete Sign Up ({state}); finishing it before profile setup")
                finish_complete_signup_page(animator)
                time.sleep(2)
                return finish_registration_legacy_tail(animator, timeout=timeout)
            if state == "passkey":
                log.info("   Registration tail fallback found passkey; dismissing it cleanly")
                click_registration_passkey_skip()
                time.sleep(2)
                return finish_registration_legacy_tail(animator, timeout=timeout)
            if state in ("profile", "profile_duplicate"):
                log.info(f"   Registration tail fallback found {state}; continuing profile setup")
                attempt_nickname_step(force_profile_actions=(state == "profile_duplicate"))
                handled_any = True
            elif state == "promo":
                cleanup_registration_final_screens_best_effort()
                return current_nickname
            else:
                path = save_registration_screen_debug(capture_clubgg_window_image(), "unknown_registration_tail_fallback", reasons)
                raise UnknownRegistrationScreenError(f"Registration tail fallback is unknown; screenshot={path}")
        else:
            raise NicknameScreenNotReachedError("Registration did not reach nickname/profile screen")
    if not current_nickname:
        capture_registration_tail_debug_screenshot()
        if get_clubgg_region():
            state, reasons = classify_registration_screen(use_ocr=True, allow_ai=True, save_unknown=True, log_state=True)
            if state in ("profile", "profile_duplicate"):
                log.warning("   no accepted nickname yet; profile is still visible, retrying profile step")
                attempt_nickname_step(force_profile_actions=(state == "profile_duplicate"))
            else:
                path = save_registration_screen_debug(capture_clubgg_window_image(), f"missing_nickname_{state}", reasons)
                raise UnknownRegistrationScreenError(f"Registration ended without accepted nickname and screen={state}; screenshot={path}")
        else:
            raise NicknameScreenNotReachedError("Registration did not reach nickname/profile screen")

    cleanup_registration_final_screens_best_effort()
    return current_nickname


def click_any_required(image_names, label, timeout=10, confidence=0.7, base_dir=None):
    image_name, loc = find_and_click_any_image(
        image_names,
        timeout=timeout,
        confidence=confidence,
        base_dir=base_dir,
    )
    if not loc:
        folder = os.path.relpath(base_dir or SCREENSHOTS_DIR, SCRIPT_DIR).replace("\\", "/")
        tried = ", ".join(image_names)
        raise RuntimeError(f"Could not find/click {label} using {folder}/[{tried}]")
    log.info(f"   PyAutoGUI clicked {label} ({image_name})")
    return image_name, loc


def profile_choice_screenshot_exists(base_dir, value):
    return os.path.isfile(os.path.join(base_dir, profile_screenshot_name(value)))


def open_profile_area_pyautogui():
    if not registration_nickname_screen_visible():
        if get_clubgg_region():
            log.warning("   profile screen image check missed; continuing with profile coordinate fallback")
            return True
        raise ProfileSetupSelectionError("Profile setup screen is not active before PyAutoGUI profile selection")
    log.info("   profile setup screen is active")
    return True


def select_profile_choice_via_pyautogui(kind, value, open_images, target_dir, confirm_images):
    if not normalize_profile_choice(value):
        raise ProfileSetupSelectionError(f"Missing preferred_{kind}_code" if kind == "flag" else f"Missing preferred_{kind}_key")
    open_profile_area_pyautogui()

    if kind == "flag" and select_flag_slot_fallback(value):
        return True
    if kind == "avatar" and select_avatar_slot_fallback(value):
        return True

    target_image = profile_screenshot_name(value)
    target_path = os.path.join(target_dir, target_image)
    if not os.path.isfile(target_path):
        rel_path = os.path.relpath(target_path, SCRIPT_DIR).replace("\\", "/")
        raise ProfileSetupSelectionError(
            f"Missing {kind} screenshot for '{value}': {rel_path}. "
            f"Capture the exact selectable {kind} tile/button and save it there."
        )

    opened = False
    try:
        click_any_required(open_images, f"{kind} picker", timeout=6, confidence=0.62)
        opened = True
    except Exception as e:
        log.warning(f"   {kind} picker opener image was not found: {e}")
        if kind == "flag":
            # Common profile layout: flag/country control sits under the avatar,
            # slightly left of center. This is a calibration fallback only; the
            # target tile screenshot is still required before we claim success.
            opened = click_relative_to_clubgg(0.42, 0.44, "flag/country picker fallback")
        elif kind == "avatar":
            opened = click_relative_to_clubgg(0.50, 0.28, "avatar picker fallback")
    if not opened:
        openers = ", ".join(open_images)
        raise ProfileSetupSelectionError(
            f"Could not open {kind} picker. Capture one opener screenshot in screenshots/ "
            f"using one of: {openers}."
        )

    time.sleep(1.0)
    click_required(target_image, f"{kind} {value}", timeout=10, confidence=0.65, base_dir=target_dir)
    time.sleep(0.8)
    try:
        if any_screenshot_exists(confirm_images):
            click_any_required(confirm_images, f"{kind} picker confirm", timeout=3, confidence=0.65)
    except Exception:
        log.info(f"   {kind} picker did not need an explicit confirm")
    log.info(f"   selected {kind}: {value}")
    return True


def select_flag_slot_fallback(flag_code):
    normalized = normalize_profile_choice(flag_code)
    if not complete_signup_country_name(normalized):
        return False
    log.info("   profile country/flag is controlled by complete-sign-up selection; not opening profile flag picker")
    return True


def select_avatar_slot_fallback(avatar_key):
    normalized = normalize_profile_choice(avatar_key)
    match = re.search(r"(\d+)$", normalized)
    if not match:
        return False
    requested_avatar_number = int(match.group(1))
    avatar_number = max(1, min(requested_avatar_number, 28))
    if avatar_number != requested_avatar_number:
        log.warning(
            f"   requested avatar_{requested_avatar_number:02d} is outside calibrated built-in range; "
            f"using avatar_{avatar_number:02d}"
        )
    log.info(f"   selecting avatar via built-in slot fallback: {avatar_key}")
    # Click the small Edit chip above the avatar first; clicking the face itself
    # can be ignored on some profile screens.
    click_relative_to_clubgg(0.50, 0.235, "avatar Edit chip fallback")
    time.sleep(2.0)
    # Upload Image is tile 0; built-in avatar_01 begins at tile 1.
    tile_index = avatar_number
    col = tile_index % 4
    row = tile_index // 4
    x_positions = [0.215, 0.405, 0.603, 0.798]
    y_positions = [0.295, 0.410, 0.525, 0.640, 0.755]
    row = min(row, len(y_positions) - 1)
    click_relative_to_clubgg(x_positions[col], y_positions[row], f"avatar slot {avatar_number:02d}")
    time.sleep(1.0)
    click_relative_to_clubgg(0.50, 0.705, "avatar picker OK fallback")
    time.sleep(1.0)
    state, reasons = classify_registration_screen(use_ocr=True, allow_ai=True, save_unknown=False, log_state=True)
    if state not in ("profile", "profile_duplicate"):
        log.warning(f"   avatar picker did not return to profile after OK (state={state}); retrying OK once")
        click_relative_to_clubgg(0.50, 0.705, "avatar picker OK fallback retry")
        time.sleep(1.0)
        state, reasons = classify_registration_screen(use_ocr=True, allow_ai=True, save_unknown=True, log_state=True)
        if state not in ("profile", "profile_duplicate"):
            image = capture_clubgg_window_image()
            path = save_registration_screen_debug(image, f"avatar_select_unconfirmed_{avatar_number:02d}", reasons)
            raise ProfileSetupSelectionError(
                f"Avatar selection did not return to profile screen after avatar_{avatar_number:02d}; screenshot={path}"
            )
    log.info(f"   selected avatar by fallback: {avatar_key}")
    return True


def select_flag_via_pyautogui(flag_code):
    return select_profile_choice_via_pyautogui(
        "flag",
        flag_code,
        PROFILE_FLAG_OPEN_IMAGES,
        PROFILE_FLAG_SCREENSHOTS_DIR,
        PROFILE_FLAG_CONFIRM_IMAGES,
    )


def select_avatar_via_pyautogui(avatar_key):
    return select_profile_choice_via_pyautogui(
        "avatar",
        avatar_key,
        PROFILE_AVATAR_OPEN_IMAGES,
        PROFILE_AVATAR_SCREENSHOTS_DIR,
        PROFILE_AVATAR_CONFIRM_IMAGES,
    )


def apply_profile_setup_via_pyautogui(profile_values):
    flag_code = profile_values.get("preferred_flag_code")
    avatar_key = profile_values.get("preferred_avatar_key")
    select_avatar_via_pyautogui(avatar_key)
    select_flag_via_pyautogui(flag_code)
    log.info(f"   profile setup selections applied: flag={flag_code}, avatar={avatar_key}")


def click_left_side_of_box(loc, x_fraction=0.18):
    x = int(loc.left + min(max(loc.width * x_fraction, 24), loc.width - 8))
    y = int(loc.top + loc.height * 0.5)
    focus_clubgg_window()
    safe_pyautogui_click(x, y, "left side of input")
    time.sleep(0.4)


def click_relative_to_clubgg(x_ratio, y_ratio, label):
    region = get_clubgg_region()
    if not region:
        log.warning(f"Cannot click {label}; ClubGG window region unavailable")
        return False
    left, top, width, height = region
    x = int(left + width * x_ratio)
    y = int(top + height * y_ratio)
    focus_clubgg_window()
    if not safe_pyautogui_click(x, y, label):
        return False
    time.sleep(0.4)
    log.info(f"   PyAutoGUI clicked {label} by window position")
    return True


def screenshot_looks_like_console(image):
    if not image:
        return False
    width, height = image.size
    dark = 0
    total = 0
    for y in range(0, height, 10):
        for x in range(0, width, 10):
            r, g, b = image.getpixel((x, y))[:3]
            total += 1
            if r < 55 and g < 55 and b < 55:
                dark += 1
    if not total or dark / total < 0.18:
        return False
    try:
        text = normalize_screen_text(run_windows_ocr_on_pil_image(image) or "")
    except Exception:
        return False
    console_markers = ("powershell", "pyautogui", "[info]", "[warning]", ".png", "c:\\users", "registration tail")
    return any(marker in text for marker in console_markers)


def screenshot_looks_like_desktop(image):
    if not image:
        return False
    width, height = image.size
    blue = 0
    pale = 0
    dark = 0
    total = 0
    for y in range(0, height, 12):
        for x in range(0, width, 12):
            r, g, b = image.getpixel((x, y))[:3]
            total += 1
            if b > 130 and g > 80 and r < 80:
                blue += 1
            if r > 225 and g > 225 and b > 225:
                pale += 1
            if r < 50 and g < 50 and b < 50:
                dark += 1
    if not total:
        return False
    blue_ratio = blue / total
    pale_ratio = pale / total
    dark_ratio = dark / total
    if blue_ratio < 0.70 or pale_ratio > 0.08 or dark_ratio > 0.08:
        return False
    text = registration_screen_text(image)
    return not any(
        marker in text
        for marker in (
            "clubgg",
            "complete sign up",
            "sign in faster",
            "create your profile",
            "verification",
            "password",
            "nickname",
        )
    )


def screenshot_looks_like_wrong_window(image):
    if not image:
        return False
    try:
        text = normalize_screen_text(run_windows_ocr_on_pil_image(image) or "")
    except Exception:
        return False
    wrong_markers = (
        "visual studio code",
        "run_registration_worker.py",
        "administrator: windows powershell",
        "windows powershell",
        "install the latest powershell",
        "root_dir",
        "main_task_worker",
    )
    if any(marker in text for marker in wrong_markers):
        return True
    # A real ClubGG registration window normally has ClubGG/account/profile
    # markers. If OCR sees only source-code/terminal text, refuse it.
    code_or_shell = ("import os" in text or "def " in text or "ps c:" in text)
    clubgg_marker = any(
        marker in text
        for marker in (
            "clubgg",
            "ggpass",
            "complete sign up",
            "verify your email",
            "create your profile",
            "set your password",
        )
    )
    return code_or_shell and not clubgg_marker


def capture_clubgg_window_image():
    if not PYAUTOGUI_OK:
        return None
    focus_clubgg_window()
    time.sleep(0.3)
    hwnd = get_clubgg_window_handle()
    if hwnd:
        try:
            from PIL import ImageGrab
            image = ImageGrab.grab(window=int(hwnd))
            if image and not screenshot_looks_like_console(image) and not screenshot_looks_like_wrong_window(image):
                return image
            log.warning("Direct ClubGG window capture looked invalid; falling back to region screenshot")
        except Exception as e:
            log.warning(f"Direct ClubGG window capture failed; falling back to region screenshot: {e}")
    region = get_clubgg_region()
    if not region:
        return None
    try:
        image = pyautogui.screenshot(region=region)
        if screenshot_looks_like_console(image):
            log.warning("Captured terminal instead of ClubGG; minimizing console windows and retrying")
            minimize_console_windows_for_pyautogui()
            focus_clubgg_window()
            time.sleep(0.5)
            region = get_clubgg_region() or region
            image = pyautogui.screenshot(region=region)
            if screenshot_looks_like_console(image):
                log.warning("Still captured terminal instead of ClubGG after retry; refusing to classify this screenshot")
                return None
        if screenshot_looks_like_wrong_window(image):
            log.warning("Captured non-ClubGG window; refocusing ClubGG and retrying")
            focus_clubgg_window()
            time.sleep(0.6)
            region = get_clubgg_region() or region
            image = pyautogui.screenshot(region=region)
            if screenshot_looks_like_wrong_window(image):
                log.warning("Still captured non-ClubGG window after retry; refusing to classify this screenshot")
                return None
        if screenshot_looks_like_desktop(image):
            log.warning("Captured desktop instead of ClubGG; refocusing ClubGG and retrying")
            focus_clubgg_window()
            time.sleep(0.8)
            region = get_clubgg_region() or region
            image = pyautogui.screenshot(region=region)
            if screenshot_looks_like_desktop(image):
                log.warning("Still captured desktop instead of ClubGG after retry; refusing to classify this screenshot")
                return None
        return image
    except Exception as e:
        log.warning(f"Could not capture ClubGG window image: {e}")
        return None


def capture_clubgg_region_screenshot():
    """Screen-REGION grab of the ClubGG window off the composited desktop. Unlike
    ImageGrab.grab(window=hwnd)/PrintWindow (which render the CEF/Unity GPU-overlay content
    BLANK -- see the CEF GPU-overlay capture note), a full-screen grab cropped to the window
    captures what is actually on screen, so overlay text like the Me-screen player ID is
    OCR-able. Returns a PIL image cropped to the ClubGG window, or None."""
    if not PYAUTOGUI_OK:
        return None
    try:
        from PIL import ImageGrab
        focus_clubgg_window()
        time.sleep(0.3)
        region = get_clubgg_region()
        if not region:
            return None
        x, y, w, h = region
        full = ImageGrab.grab(all_screens=True)
        # all_screens grab starts at the virtual-desktop origin; offset the window coords by it
        # so a monitor left of / above the primary (negative origin) still crops correctly.
        try:
            import ctypes
            ox = ctypes.windll.user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
            oy = ctypes.windll.user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        except Exception:
            ox, oy = 0, 0
        cx, cy = x - ox, y - oy
        return full.crop((cx, cy, cx + w, cy + h))
    except Exception as e:
        log.warning(f"ClubGG region screenshot failed: {e}")
        return None


def save_debug_text(filename, text):
    try:
        path = os.path.join(SCRIPT_DIR, filename)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text or "")
        return path
    except Exception:
        return None


def build_player_id_ocr_variants(image):
    try:
        from PIL import ImageOps
    except Exception:
        return [("full", image)]

    variants = [("full", image)]
    gray = ImageOps.autocontrast(ImageOps.grayscale(image))
    variants.append(("full_gray", gray))

    gray_big = gray.resize((gray.width * 2, gray.height * 2))
    variants.append(("full_gray_2x", gray_big))
    variants.append(("full_bw", gray_big.point(lambda p: 255 if p > 170 else 0)))

    width, height = image.size
    top_crop = image.crop((0, 0, width, int(height * 0.7)))
    top_gray = ImageOps.autocontrast(ImageOps.grayscale(top_crop))
    top_big = top_gray.resize((top_gray.width * 2, top_gray.height * 2))
    variants.append(("top_gray_2x", top_big))
    variants.append(("top_bw", top_big.point(lambda p: 255 if p > 170 else 0)))
    return variants


def run_windows_ocr_on_image_path(image_path):
    escaped_path = image_path.replace("'", "''")
    script = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.FileAccessMode, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 }})[0]
function Await($Operation, $ResultType) {{
    $netTask = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    $netTask.Wait()
    return $netTask.Result
}}
$path = '{escaped_path}'
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {{ throw 'Windows OCR engine unavailable' }}
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult, Windows.Media.Ocr, ContentType=WindowsRuntime])
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Write-Output $result.Text
"""
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            timeout=40,
        )
    except Exception as e:
        log.warning(f"Windows OCR process failed: {e}")
        return None
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        log.warning(f"Windows OCR failed: {stderr[:200]}")
        return None
    return (completed.stdout or "").strip()


def run_windows_ocr_on_pil_image(image):
    fd, temp_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        image.save(temp_path)
        return run_windows_ocr_on_image_path(temp_path)
    finally:
        try:
            os.remove(temp_path)
        except Exception:
            pass


def normalize_player_id(candidate):
    if not candidate:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9\-]", "", candidate.strip()).upper()
    if len(cleaned) < 4:
        return None
    if cleaned in {"ID", "PLAYER", "PLAYERID", "USER", "MEMBER"}:
        return None
    return cleaned


def extract_player_id_from_text(text):
    if not text:
        return None

    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        for pattern in PLAYER_ID_PATTERNS:
            match = re.search(pattern, line, re.IGNORECASE)
            if match:
                candidate = normalize_player_id(match.group(1))
                if candidate:
                    return candidate

    id_lines = [line for line in lines if "ID" in line.upper()]
    for line in id_lines:
        tokens = re.findall(r"\b[A-Z0-9\-]{4,20}\b", line.upper())
        filtered = [token for token in tokens if token not in {"ID", "PLAYER", "USER", "MEMBER"}]
        if len(filtered) == 1:
            candidate = normalize_player_id(filtered[0])
            if candidate:
                return candidate

    numeric_candidates = sorted(set(re.findall(r"\b\d{6,12}\b", text)), key=len, reverse=True)
    if len(numeric_candidates) == 1:
        return numeric_candidates[0]
    return None


def scrape_player_id_from_me_screen():
    if not SCRAPE_PLAYER_ID_AFTER_REGISTRATION:
        return None
    return scrape_player_id_core(navigate=True)


def scrape_player_id_core(navigate=True):
    """OCR the public ClubGG player ID (e.g. '7018-4026') off the Me screen. UN-gated
    (unlike scrape_player_id_from_me_screen, which honors SCRAPE_PLAYER_ID_AFTER_REGISTRATION)
    so the post-registration personalization sequence can capture it directly. When
    navigate=True, clicks the profile header first; pass False if already on the Me/profile
    screen. Returns the id string or None."""
    if not PYAUTOGUI_OK:
        log.warning("Player ID scrape skipped: PyAutoGUI unavailable")
        return None

    focus_clubgg_window()
    if navigate:
        click_profile_header_after_me()
    time.sleep(PLAYER_ID_SCRAPE_DELAY)
    # Region grab FIRST: the ID is overlay-rendered text that the window/PrintWindow capture
    # renders blank; the screen-region grab reads it. Fall back to the window capture.
    image = capture_clubgg_region_screenshot() or capture_clubgg_window_image()
    if image is None:
        log.warning("Player ID scrape skipped: could not capture ClubGG window")
        return None

    if PLAYER_ID_OCR_DEBUG:
        try:
            image.save(os.path.join(SCRIPT_DIR, "debug_player_id_screen.png"))
        except Exception:
            pass

    ocr_outputs = []
    for label, variant in build_player_id_ocr_variants(image):
        text = run_windows_ocr_on_pil_image(variant)
        if text:
            ocr_outputs.append(f"[{label}]\n{text}")
        candidate = extract_player_id_from_text(text)
        if candidate:
            if PLAYER_ID_OCR_DEBUG:
                save_debug_text("debug_player_id_ocr.txt", "\n\n".join(ocr_outputs))
            log.info(f"   Scraped ClubGG player ID: {candidate}")
            return candidate

    if PLAYER_ID_OCR_DEBUG and ocr_outputs:
        save_debug_text("debug_player_id_ocr.txt", "\n\n".join(ocr_outputs))
    log.warning("Could not scrape ClubGG player ID from Me screen")
    return None


def clubgg_is_focused():
    try:
        import pygetwindow as gw
        active = gw.getActiveWindow()
        return bool(active and "ClubGG" in active.title)
    except Exception:
        return False


def paste_or_type(text, sensitive=False, clear=True):
    method = PYAUTO_TEXT_METHOD
    if method not in ("paste", "type"):
        method = "paste"
    if clear:
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.2)
        pyautogui.press("backspace")
        time.sleep(0.2)
    if method == "paste":
        try:
            import pyperclip
            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
        except Exception as e:
            log.warning(f"Clipboard paste failed; falling back to typing: {e}")
            method = "type"
    if method != "paste":
        pyautogui.typewrite(text, interval=PYAUTO_TYPE_INTERVAL)
    shown = "***" if sensitive else text
    log.info(f"   PyAutoGUI entered {shown} using {method}")


def enter_password_text(text):
    method = PYAUTO_PASSWORD_TEXT_METHOD
    if method not in ("paste", "type"):
        method = "type"
    if method == "paste":
        paste_or_type(text, sensitive=True, clear=False)
        return
    pyautogui.typewrite(str(text), interval=max(0.05, PYAUTO_TYPE_INTERVAL))
    log.info("   PyAutoGUI entered *** using type")


def click_absolute_in_clubgg(x, y, label):
    focus_clubgg_window()
    if not safe_pyautogui_click(x, y, label):
        return False
    time.sleep(0.4)
    log.info(f"   PyAutoGUI clicked {label} by anchored position")
    return True


def enter_country_search_text(country, arrow_loc=None):
    method = PYAUTO_COUNTRY_TEXT_METHOD
    if method not in ("paste", "type"):
        method = "type"

    # Country dropdown focus is more fragile than regular inputs. Click the
    # search box, clear it with keyboard events, then type slowly by default.
    if arrow_loc:
        region = get_clubgg_region()
        if region:
            left, _top, width, _height = region
            search_x = int(left + width * 0.50)
            search_y = int(arrow_loc.top + arrow_loc.height * 0.5 + 55)
            click_absolute_in_clubgg(search_x, search_y, "complete-sign-up country search")
        else:
            click_relative_to_clubgg(0.50, 0.63, "complete-sign-up country search")
    else:
        click_relative_to_clubgg(0.50, 0.63, "complete-sign-up country search")
    time.sleep(0.35)
    if method == "paste":
        paste_clipboard_into_focused_field(country, clear=False)
    else:
        if not windows_type_unicode(country):
            pyautogui.typewrite(str(country), interval=max(0.06, PYAUTO_TYPE_INTERVAL))
        log.info(f"   PyAutoGUI typed country search: {country}")
    time.sleep(0.7)
    return True


def click_complete_signup_country_result(arrow_loc=None, label="complete-sign-up country search result"):
    if arrow_loc:
        region = get_clubgg_region()
        if region:
            left, _top, width, _height = region
            result_x = int(left + width * 0.50)
            result_y = int(arrow_loc.top + arrow_loc.height * 0.5 + 105)
            return click_absolute_in_clubgg(result_x, result_y, label)
    return click_relative_to_clubgg(0.50, 0.69, label)


def set_clipboard_text(text):
    try:
        import pyperclip
        pyperclip.copy(str(text))
        return True
    except Exception as e:
        log.warning(f"Clipboard copy failed: {e}")
        return False


def windows_key_tap(vk, ctrl=False, shift=False):
    try:
        import ctypes
        user32 = ctypes.windll.user32
        KEYEVENTF_KEYUP = 0x0002
        VK_CONTROL = 0x11
        VK_SHIFT = 0x10
        if ctrl:
            user32.keybd_event(VK_CONTROL, 0, 0, 0)
            time.sleep(0.04)
        if shift:
            user32.keybd_event(VK_SHIFT, 0, 0, 0)
            time.sleep(0.04)
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.04)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        if shift:
            time.sleep(0.04)
            user32.keybd_event(VK_SHIFT, 0, KEYEVENTF_KEYUP, 0)
        if ctrl:
            time.sleep(0.04)
            user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception as e:
        log.warning(f"Windows key tap failed: {e}")
        return False


def windows_type_unicode(text):
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        INPUT_KEYBOARD = 1
        KEYEVENTF_KEYUP = 0x0002
        KEYEVENTF_UNICODE = 0x0004

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
            ]

        class INPUT_UNION(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("union", INPUT_UNION)]

        for ch in str(text):
            scan = ord(ch)
            down = INPUT(type=INPUT_KEYBOARD, union=INPUT_UNION(ki=KEYBDINPUT(0, scan, KEYEVENTF_UNICODE, 0, None)))
            up = INPUT(type=INPUT_KEYBOARD, union=INPUT_UNION(ki=KEYBDINPUT(0, scan, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)))
            user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
            user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))
            time.sleep(0.025)
        log.info(f"   Windows typed {text} using unicode input")
        return True
    except Exception as e:
        log.warning(f"Windows unicode typing failed: {e}")
        return False


def clear_focused_field_windows():
    windows_key_tap(ord("A"), ctrl=True)
    time.sleep(0.08)
    windows_key_tap(0x08)
    time.sleep(0.08)


def paste_clipboard_into_focused_field(text, clear=True):
    if clear:
        clear_focused_field_windows()
    if set_clipboard_text(text):
        time.sleep(0.08)
        windows_key_tap(ord("V"), ctrl=True)
        time.sleep(0.35)
        log.info(f"   Windows pasted {text} using Ctrl+V")
        return True
    pyautogui.typewrite(str(text), interval=0.03)
    time.sleep(0.35)
    log.info(f"   PyAutoGUI typed {text} using fast fallback")
    return True


def type_direct(text, sensitive=False):
    focus_clubgg_window()
    pyautogui.typewrite(str(text), interval=max(0.16, PYAUTO_TYPE_INTERVAL))
    shown = "***" if sensitive else text
    log.info(f"   PyAutoGUI typed {shown} using keyboard")


def registration_email_value_visible(email_addr):
    image = capture_clubgg_window_image()
    if not image:
        return False
    text = registration_screen_text(image)
    if not text:
        return False
    lowered_email = normalize_screen_text(email_addr)
    if lowered_email in text:
        return True
    parts = str(email_addr).split("@", 1)
    if len(parts) != 2:
        return False
    local_part = normalize_screen_text(parts[0])
    domain = normalize_screen_text(parts[1])
    return bool(local_part and domain and local_part in text and domain in text)


def focus_registration_email_field():
    state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
    if state != "email":
        log.warning(f"Email field focus requested while current screen is {state}")
        return False
    pyautogui.press("esc")
    time.sleep(0.15)
    email_input = locate_image("input_email.png", timeout=1.5, confidence=0.62)
    if email_input:
        log.info("   PyAutoGUI located email input (input_email.png)")
        # Click the empty/right side of the input. Clicking directly on the
        # placeholder text can select page text in WebView2 instead of focusing
        # the editable field.
        click_left_side_of_box(email_input, x_fraction=0.62)
        return True
    log.warning("Email input image not found; clicking calibrated email field position")
    # (0.50, 0.46) = centre of the Email Address box on the current GGPass layout
    # (matches interaction.py's email_field_roi). The old (0.62, 0.53) landed in the
    # gap under the box on 2026-09-17: Ctrl+A selected the page, nothing was typed,
    # Next stayed disabled.
    if click_relative_to_clubgg(0.50, 0.46, "email input"):
        return True
    return False


def _type_text_into_focused_field(text, interval=0.06):
    # Character-by-character typing. Unlike Ctrl+V (a clipboard *command* that
    # CEF/Vuplex often ignores when input is forwarded from Unity), this sends
    # real per-key events that the webview accepts as text input. Clear any
    # partial content first so retries don't append to a half-filled field.
    pyautogui.hotkey("ctrl", "a")
    time.sleep(0.15)
    pyautogui.press("delete")
    time.sleep(0.15)
    pyautogui.typewrite(str(text), interval=interval)


def enter_email(email_addr, attempts=3):
    log.info("   Email screen detected; entering email into the email field")
    for attempt in range(1, attempts + 1):
        state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
        if state == "email_verification" or registration_code_screen_visible():
            log.info("   email screen already advanced to verification; stopping email entry")
            return True
        if state != "email":
            log.warning(f"   email entry stopped because current screen is {state}")
            return state in ("loading", "unknown")
        if attempt > 1:
            log.warning(f"   email field still empty; clicking + entering again ({attempt}/{attempts})")
            if not focus_registration_email_field():
                state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
                if state == "email_verification" or registration_code_screen_visible():
                    log.info("   email screen advanced before retry entry; stopping email entry")
                    return True
                return False
            time.sleep(0.3)
        else:
            log.info("   email field should already be focused; pasting without clicking")

        if attempt == 1:
            set_clipboard_text(email_addr)
            time.sleep(0.15)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.35)
            log.info(f"   PyAutoGUI pasted {email_addr} into focused email field")
        elif attempt == 2:
            # Ctrl+V is ignored by WebView2 on some VPS/RDP sessions. Unicode
            # SendInput is slower, but it is still fenced to the email screen
            # before the Next click, so it cannot leak into OTP.
            windows_type_unicode(email_addr)
        else:
            pyautogui.typewrite(str(email_addr), interval=max(0.08, PYAUTO_TYPE_INTERVAL))
            log.info(f"   PyAutoGUI typed {email_addr} using keyboard fallback")

        time.sleep(1.0)
        state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
        if state == "email_verification" or registration_code_screen_visible():
            log.info("   email submit advanced to verification during email entry")
            return True
        if state == "email" and registration_email_value_visible(email_addr):
            log.info(f"   PyAutoGUI entered {email_addr}; verified visible in email field")
            return True
        if attempt == 1 and state == "email":
            log.info("   email not OCR-confirmed after direct paste; continuing to Next without disturbing focus")
            return True
    # Do not claim success we cannot confirm. The caller's submit loop re-checks
    # whether the screen actually advanced past the email page.
    log.warning(
        f"   email field still appears empty after {attempts} attempts; "
        f"automatic keyboard input appears blocked"
    )
    if MANUAL_EMAIL_ENTRY_ON_FAILURE:
        set_clipboard_text(email_addr)
        log.warning("   Manual email fallback enabled.")
        log.warning(f"   Email copied to clipboard: {email_addr}")
        log.warning("   Paste/type it into the ClubGG email box, then press Enter in this terminal.")
        input("Press Enter after the email is visible in ClubGG...")
        time.sleep(0.8)
        if registration_email_value_visible(email_addr):
            log.info("   Manual email entry confirmed; continuing")
            return True
        log.warning("   Manual email entry was not confirmed by OCR; continuing to Next so screen transition can confirm")
        return True
    return False


def enter_password_fields(password):
    password_input = locate_image("input_password.png", timeout=3, confidence=0.65)
    if password_input:
        log.info("   PyAutoGUI located password input (input_password.png); clicking known field center")
    else:
        log.warning("Password input image not found; using expected password field position")
    click_relative_to_clubgg(0.50, 0.595, "password input")
    enter_password_text(password)
    time.sleep(0.8)

    confirm_input = locate_image("confirminput_password.png", timeout=5, confidence=0.65)
    if confirm_input:
        log.info("   PyAutoGUI located confirm-password input; clicking known field center")
    else:
        log.warning("Confirm-password image not found; clicking expected confirm-password field position")
    if not click_relative_to_clubgg(0.50, 0.65, "confirm-password input"):
        pyautogui.press("tab")
        time.sleep(0.4)
    enter_password_text(password)
    time.sleep(0.8)


def enter_login_email(email_addr):
    email_input = locate_image("input_login_email.png", timeout=6, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
    if email_input:
        log.info("   Login email field is visible")
    else:
        log.warning("Login email field image not visible yet; trying focused paste first")

    if clubgg_is_focused():
        log.info("   ClubGG is focused; typing login email into current field")
    else:
        log.warning("ClubGG is not focused; login email may miss current field")
    paste_or_type(email_addr, clear=False)
    time.sleep(PYAUTO_AFTER_LOGIN_EMAIL_PASTE_DELAY)

    if image_visible("input_login_email.png", confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR):
        log.warning("Login email field still looks empty after focused paste; clicking the email field and retrying")
        email_input = find_and_click_image("input_login_email.png", timeout=4, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
        if email_input:
            log.info("   PyAutoGUI clicked login email input (input_login_email.png)")
            click_left_side_of_box(email_input)
        else:
            log.warning("Login email input image not found on retry; typing into current focused field")
        paste_or_type(email_addr, clear=False)
        time.sleep(PYAUTO_AFTER_LOGIN_EMAIL_PASTE_DELAY)

    if image_visible("input_login_email.png", confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR):
        raise RuntimeError("Login email field still appears empty after retry")


def enter_login_password(password):
    password_input = locate_image("input_login_password.png", timeout=6, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
    if password_input:
        log.info("   Login password field is visible")
    else:
        log.warning("Login password field image not visible yet; trying focused paste first")

    if clubgg_is_focused():
        log.info("   ClubGG is focused; typing login password into current field")
    else:
        log.warning("ClubGG is not focused; login password may miss current field")
    paste_or_type(password, sensitive=True, clear=False)
    time.sleep(PYAUTO_AFTER_LOGIN_PASSWORD_PASTE_DELAY)

    if image_visible("input_login_password.png", confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR):
        log.warning("Login password field still looks empty after focused paste; clicking the password field and retrying")
        password_input = find_and_click_image("input_login_password.png", timeout=4, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
        if password_input:
            log.info("   PyAutoGUI clicked login password input (input_login_password.png)")
            click_left_side_of_box(password_input)
        else:
            log.warning("Login password input image not found on retry; typing into current focused field")
        paste_or_type(password, sensitive=True, clear=False)
        time.sleep(PYAUTO_AFTER_LOGIN_PASSWORD_PASTE_DELAY)

    if image_visible("input_login_password.png", confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR):
        raise RuntimeError("Login password field still appears empty after retry")


def login_via_pyautogui(animator):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}

    email_addr = animator["email"]
    password = get_account_password(animator)
    if not password:
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    click_required("btn_signin.png", "Sign In button", timeout=15, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_LOGIN_SIGNIN_DELAY)

    enter_login_email(email_addr)
    if image_visible("input_login_email.png", confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR):
        return {"success": False, "error": "Login email field still looks empty before clicking Next"}
    click_required("btn_login_next.png", "Login Next button after email", timeout=10, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_NEXT_DELAY)

    enter_login_password(password)
    if image_visible("input_login_password.png", confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR):
        return {"success": False, "error": "Login password field still looks empty before clicking Next"}
    click_required("btn_login_next.png", "Login Next button after password", timeout=10, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_LOGIN_SUBMIT_DELAY)

    success, message = detect_logged_in_home(timeout=15)
    if success:
        return {"success": True, "message": message}
    return {"success": False, "error": message}


CLUB_HOME_SEARCH_IMAGES = ["input_search_club.png", "secg.png"]
CLUB_ID_FIELD_IMAGES = ["enter_club_id_field.png"]
CLUB_ID_CONFIRM_IMAGES = ["btn_club_id_confirm.png", "conl.png"]
CLUB_SEARCH_IMAGES = ["btn_club_search.png", "secg.png"]
CLUB_JOIN_IMAGES = ["btn_join_club.png", "jokl.png"]
CLUB_ENTER_IMAGES = ["btn_enter_club.png"]
CLUB_FINAL_CONFIRM_IMAGES = ["btn_club_confirm.png", "con after join.png"]
CLUB_JOIN_SUCCESS_IMAGES = [
    "club_join_success.png",
    "club_joined_indicator.png",
    "btn_enter_club.png",
    "label_joined.png",
]


def club_digit_images_available(code):
    for digit in code:
        if not os.path.isfile(resolve_screenshot_path(f"key_{digit}.png", base_dir=CLUB_SCREENSHOTS_DIR)):
            return False
    return True


def any_screenshot_exists(image_names, base_dir=None):
    if isinstance(image_names, str):
        image_names = [image_names]
    return any(os.path.isfile(resolve_screenshot_path(name, base_dir=base_dir)) for name in image_names if name)


def enter_club_code(code):
    log.info(f"   Entering club code: {code}")
    type_direct(code)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    confirm_ready = any_image_visible(CLUB_ID_CONFIRM_IMAGES, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    search_ready = any_image_visible(CLUB_SEARCH_IMAGES, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    if confirm_ready or search_ready:
        return

    if club_digit_images_available(code):
        log.warning("Club code field did not advance after keyboard typing; retrying with on-screen keypad digits")
        click_any_required(CLUB_ID_FIELD_IMAGES, "club ID entry field", timeout=5, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
        for digit in code:
            click_required(f"key_{digit}.png", f"club keypad digit {digit}", timeout=5, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
            time.sleep(0.2)
        time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)


def open_club_search_by_code(club_code):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}

    click_any_required(CLUB_HOME_SEARCH_IMAGES, "Search Club field", timeout=10, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    click_any_required(CLUB_ID_FIELD_IMAGES, "club ID entry field", timeout=10, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(0.5)

    enter_club_code(club_code)

    click_any_required(CLUB_ID_CONFIRM_IMAGES, "club ID confirm button", timeout=10, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    click_any_required(CLUB_SEARCH_IMAGES, "club search button", timeout=10, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    return {"success": True}


def join_club_via_pyautogui(club_code):
    open_result = open_club_search_by_code(club_code)
    if not open_result.get("success"):
        return open_result

    click_any_required(CLUB_JOIN_IMAGES, "Join Club button", timeout=12, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    click_any_required(CLUB_FINAL_CONFIRM_IMAGES, "club final confirm button", timeout=12, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_FINAL_DELAY)

    join_still_visible = any_image_visible(CLUB_JOIN_IMAGES, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    final_confirm_still_visible = any_image_visible(CLUB_FINAL_CONFIRM_IMAGES, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    success_indicator = any_image_visible(CLUB_JOIN_SUCCESS_IMAGES, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    home_or_search_visible = any_image_visible(
        CLUB_HOME_SEARCH_IMAGES + CLUB_SEARCH_IMAGES,
        confidence=0.65,
        base_dir=CLUB_SCREENSHOTS_DIR,
    )

    if success_indicator:
        log.info(f"   Join club success indicator visible ({success_indicator})")
        return {
            "success": True,
            "message": f"Join club verified by {success_indicator}",
            "verified": True,
        }

    if not join_still_visible and not final_confirm_still_visible and home_or_search_visible:
        log.info("   Join club verified by post-confirm state change")
        return {
            "success": True,
            "message": "Join club verified by post-confirm state change",
            "verified": True,
        }

    if join_still_visible:
        return {"success": False, "error": "Join Club button is still visible after confirm; join may not have completed"}
    if final_confirm_still_visible:
        return {"success": False, "error": "Final club confirm is still visible after click; join may not have completed"}

    return {
        "success": True,
        "message": "Join club flow completed, but success indicator was not explicit",
        "verified": False,
    }


def enter_existing_club_via_pyautogui(club_code):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}
    if not any_screenshot_exists(CLUB_ENTER_IMAGES, base_dir=CLUB_SCREENSHOTS_DIR):
        return {"success": False, "error": "Enter Club screenshot missing (capture screenshots/club/btn_enter_club.png)"}

    open_result = open_club_search_by_code(club_code)
    if not open_result.get("success"):
        return open_result

    click_any_required(CLUB_ENTER_IMAGES, "Enter Club button", timeout=12, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_FINAL_DELAY)

    enter_still_visible = any_image_visible(CLUB_ENTER_IMAGES, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    home_or_search_visible = any_image_visible(
        CLUB_HOME_SEARCH_IMAGES + CLUB_SEARCH_IMAGES,
        confidence=0.65,
        base_dir=CLUB_SCREENSHOTS_DIR,
    )

    if enter_still_visible:
        return {"success": False, "error": "Enter Club button is still visible after click; club may not have opened"}
    if not home_or_search_visible:
        return {"success": True, "message": "Entered club successfully", "verified": True}

    return {
        "success": True,
        "message": "Enter club click completed, but state change was not explicit",
        "verified": False,
    }


def enter_nickname(nickname):
    log.info(f"   Entering nickname: {nickname}")
    nickname_input = locate_image("input_nickname.png", timeout=8, confidence=0.65)
    if nickname_input:
        log.info("   PyAutoGUI located nickname input (input_nickname.png)")
        click_left_side_of_box(nickname_input)
    else:
        log.warning("   nickname input image missed; using fallback nickname field position")
        click_relative_to_clubgg(0.50, 0.47, "nickname input")
    paste_or_type(nickname, clear=True)


def enter_verification_code(code):
    wait_for_registration_state("email_verification", "before typing verification code", timeout=8, allow_ai=False)
    code_input = locate_image("input_code.png", timeout=5, confidence=0.65)
    if code_input:
        x = int(code_input.left + code_input.width * 0.395)
        y = int(code_input.top + code_input.height * 0.36)
        focus_clubgg_window()
        safe_pyautogui_click(x, y, "first verification-code box")
        log.info("   PyAutoGUI clicked first verification-code box (input_code.png)")
        time.sleep(0.4)
    else:
        log.warning("Verification-code input image not found; clicking expected code box position")
        if not click_relative_to_clubgg(0.41, 0.31, "first verification-code box"):
            focus_clubgg_window()

    # Clear any accidental characters already sitting in the OTP widgets before
    # sending the dashboard code.
    pyautogui.hotkey("ctrl", "a")
    time.sleep(0.1)
    pyautogui.press("backspace")
    for _ in range(8):
        pyautogui.press("backspace")
        time.sleep(0.03)
    log.info("   entering dashboard verification code into OTP boxes")
    for d in code:
        pyautogui.typewrite(d)
        time.sleep(0.2)
    time.sleep(2)
    if image_visible("btn_use-password.png", confidence=0.65):
        log.info("   Verification auto-advanced after code entry")


def click_verify_button():
    if find_and_click_image("btn_verify.png", timeout=8):
        log.info("   PyAutoGUI clicked Verify button (btn_verify.png)")
        return True
    log.warning("Verify button image not found; clicking expected Verify button position")
    if click_relative_to_clubgg(0.50, 0.47, "Verify button"):
        return True
    pyautogui.press("enter")
    log.warning("Verify button fallback position unavailable; pressed Enter")
    return False


def click_dont_show_again_if_visible(timeout=3, log_miss=True):
    if not CLICK_DONT_SHOW_AGAIN:
        return False
    state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
    if state not in ("promo", "unknown"):
        if log_miss:
            log.info(f"   promo cleanup skipped; current screen is {state}")
        return False
    image_name, loc = find_and_click_any_image(REGISTRATION_SKIP_7_DAYS_IMAGES, timeout=timeout, confidence=0.60)
    if loc:
        log.info(f"   PyAutoGUI clicked Skip for 7 days ({image_name})")
        time.sleep(1)
        return True
    promo_image = promo_modal_visible(timeout=1.2)
    if promo_image:
        if click_skip_7_days_expected_position(f"promo modal visible ({promo_image})"):
            return True
    if log_miss:
        log.info("   Skip for 7 days not visible; no promo checkbox click attempted")
    return False


def promo_modal_visible(timeout=1.5):
    image_name, loc = locate_any_image(REGISTRATION_PROMO_MODAL_IMAGES, timeout=timeout, confidence=0.58)
    if loc:
        return image_name
    if promo_modal_color_visible():
        return "promo_green_button_region"
    return None


def promo_modal_color_visible(image=None):
    image = image or capture_clubgg_window_image()
    if not image:
        return False
    width, height = image.size
    # The final promotion has a wide green "Get Membership" button near the
    # bottom. Detect the color/region so we still recognize it when templates
    # miss because the artwork changes.
    left = int(width * 0.04)
    right = int(width * 0.96)
    top = int(height * 0.72)
    bottom = int(height * 0.97)
    green_pixels = 0
    green_rows = 0
    total = 0
    for y in range(top, bottom, 3):
        row_green = 0
        for x in range(left, right, 3):
            r, g, b = image.getpixel((x, y))[:3]
            total += 1
            if 0 <= r <= 135 and 100 <= g <= 255 and 35 <= b <= 210 and g > r + 30 and g > b:
                green_pixels += 1
                row_green += 1
        if row_green >= 14:
            green_rows += 1
    if green_pixels > max(60, total * 0.012) or green_rows >= 3:
        return True

    footer = image.crop((int(width * 0.12), int(height * 0.93), int(width * 0.88), int(height * 0.995)))
    footer_text = registration_screen_text(footer)
    if "don't show" in footer_text or "dont show" in footer_text or "7 days" in footer_text:
        return True
    return False


def click_skip_7_days_expected_position(reason):
    log.warning(f"   {reason}; clicking expected Skip for 7 days footer position")
    # (0.49, 0.954) = centre of the "Don't show this again for 7 days." text on the home
    # promo -- there is no checkbox; operator-cursor-verified 2026-09-17 (0.965 landed
    # just under it and the promo stayed open).
    if click_relative_to_clubgg(0.49, 0.954, "Skip for 7 days footer"):
        time.sleep(1.2)
        return True
    return False


def click_post_profile_skip_if_visible(timeout=3, log_miss=True):
    state, _ = classify_registration_screen(use_ocr=True, allow_ai=False, save_unknown=False, log_state=True)
    if state in ("complete_signup", "country_dropdown", "email_verification", "set_password"):
        if log_miss:
            log.info(f"   post-profile Skip not attempted on {state} screen")
        return False
    image_name, loc = find_and_click_any_image(
        ["btn_skip.png", "btn_skip_passkey_outline.png", "btn_skip_passkey.png"],
        timeout=timeout,
        confidence=0.55,
    )
    if loc:
        log.info(f"   PyAutoGUI clicked post-profile Skip ({image_name})")
        time.sleep(1)
        return True
    if registration_passkey_prompt_visible():
        log.warning("   post-profile passkey screen detected; clicking expected passkey Skip position")
        click_relative_to_clubgg(PASSKEY_SKIP_X_RATIO, PASSKEY_SKIP_Y_RATIO, "post-profile passkey Skip button")
        time.sleep(1)
        return True
    if log_miss:
        log.info("   post-profile Skip not visible; no Skip click attempted")
    return False


def cleanup_registration_final_screens_best_effort(timeout=45):
    log.info("   profile setup accepted; final promo cleanup is best-effort")
    time.sleep(4.0)
    start = time.time()
    clicked_any = False
    footer_fallback_clicked = False
    while time.time() - start < timeout:
        clicked = False
        if click_post_profile_skip_if_visible(timeout=1.2, log_miss=False):
            clicked = True
            clicked_any = True
            time.sleep(1.5)
        if click_dont_show_again_if_visible(timeout=1.2, log_miss=False):
            clicked = True
            clicked_any = True
            time.sleep(1.5)
        if not clicked and promo_modal_visible(timeout=0.8):
            if click_dont_show_again_if_visible(timeout=0.8, log_miss=False):
                clicked = True
                clicked_any = True
                time.sleep(1.5)
        elapsed = time.time() - start
        if not clicked and not footer_fallback_clicked and elapsed >= 10:
            footer_fallback_clicked = True
            if click_skip_7_days_expected_position("final promo image not matched after wait"):
                clicked = True
                clicked_any = True
        if not clicked:
            time.sleep(1.0)
    if clicked_any:
        log.info("   final promo/skip cleanup completed")
    else:
        log.info("   final promo/skip screen not detected after wait; completing registration")
    return True


def click_me_button_if_visible():
    if not CLICK_ME_AFTER_REGISTRATION:
        return False
    time.sleep(2)
    if find_and_click_image("btn_me.png", timeout=8, confidence=0.65):
        log.info("   PyAutoGUI clicked Me button")
        return True
    else:
        log.warning("Me button image not found; clicking expected bottom-left Me position")
        if not click_relative_to_clubgg(0.10, 0.95, "Me button"):
            log.info("   Me button not visible")
            return False
        return True


def click_profile_header_after_me():
    if not CLICK_PROFILE_AFTER_ME:
        return False
    time.sleep(1.5)
    membership_loc = locate_image("get_membership.png", timeout=6, confidence=0.65)
    if membership_loc:
        candidate_points = [
            (
                int(max(membership_loc.left - max(min(membership_loc.width * 0.95, 110), 80), 10)),
                int(max(membership_loc.top - max(min(membership_loc.height * 0.35, 14), 8), 10)),
                "avatar area above-left of get_membership.png",
            ),
            (
                int(max(membership_loc.left - max(min(membership_loc.width * 0.45, 62), 42), 10)),
                int(max(membership_loc.top - max(min(membership_loc.height * 0.28, 12), 6), 10)),
                "name area above-left of get_membership.png",
            ),
            (
                int(max(membership_loc.left - max(min(membership_loc.width * 0.70, 88), 60), 10)),
                int(max(membership_loc.top + membership_loc.height * 0.12, 10)),
                "profile area left of get_membership.png",
            ),
        ]

        for x, y, label in candidate_points:
            focus_clubgg_window()
            safe_pyautogui_click(x, y, label)
            time.sleep(0.8)
            log.info(f"   PyAutoGUI clicked {label}")
            if not image_visible("get_membership.png", confidence=0.65):
                return True
        log.warning("Profile header did not open after get_membership anchor clicks")
    for image_name in ("profile_avatar.png", "profile_header.png"):
        if find_and_click_image(image_name, timeout=6, confidence=0.65):
            log.info(f"   PyAutoGUI clicked top-left profile using {image_name}")
            return True
    log.warning("Top-left profile image not found; clicking expected avatar position")
    return click_relative_to_clubgg(0.07, 0.06, "top-left profile avatar")


def wait_for_manual_code_entry(code):
    focus_clubgg_window()
    try:
        import pyperclip
        pyperclip.copy(code)
        log.info("   Verification code copied to clipboard")
    except Exception:
        pass
    log.warning(f"Manual code entry enabled. Type/paste code {code} in ClubGG, then press Enter in this terminal.")
    input("Press Enter here after the code is visible in ClubGG...")


def registration_code_screen_visible():
    image = capture_clubgg_window_image()
    text = registration_screen_text(image)
    if "verification code" in text or "enter code" in text or "code from" in text:
        return True
    return image_visible("input_code.png", confidence=0.65) and bool(text and "code" in text)


def email_submit_retry_error_visible(image=None):
    image = image or capture_clubgg_window_image()
    text = registration_screen_text(image)
    if not text:
        return False
    return any(
        marker in text
        for marker in (
            "recaptcha",
            "captcha",
            "can't verify",
            "cant verify",
            "cannot verify",
            "could not verify",
            "unable to verify",
            "verify you are",
            "try again",
        )
    )


def wait_for_registration_code_screen(timeout=18):
    start = time.time()
    while time.time() - start < timeout:
        elapsed = time.time() - start
        state, _ = classify_registration_screen(use_ocr=True, allow_ai=elapsed >= 3, save_unknown=False, log_state=True)
        if state == "email_verification" or registration_code_screen_visible():
            return True
        if state == "loading":
            time.sleep(0.5)
            continue
        if state == "unknown" and elapsed > 6:
            save_registration_screen_debug(capture_clubgg_window_image(), "unknown_waiting_for_email_verification", [])
            return False
        time.sleep(0.5)
    return False


def wait_for_registration_entry_state(timeout=35):
    start = time.time()
    last_state = "unknown"
    last_reasons = []
    while time.time() - start < timeout:
        elapsed = time.time() - start
        if image_visible("btn_join.png", confidence=0.62):
            return "join", ["btn_join"]
        image = capture_clubgg_window_image()
        state, reasons = classify_registration_screen(
            image=image,
            use_ocr=True,
            allow_ai=elapsed >= 5,
            save_unknown=False,
            log_state=True,
        )
        last_state = state
        last_reasons = reasons
        if state in (
            "email",
            "email_verification",
            "passkey",
            "set_password",
            "complete_signup",
            "country_dropdown",
            "profile",
            "profile_duplicate",
            "promo",
        ):
            return state, reasons
        time.sleep(0.8 if state == "loading" else 0.5)
    path = save_registration_screen_debug(
        capture_clubgg_window_image(),
        f"entry_wait_failed_{last_state}",
        last_reasons,
    )
    raise UnknownRegistrationScreenError(
        f"Registration entry screen did not become Join/email; last={last_state}; screenshot={path}"
    )


def _click_email_next(label="Next button after email"):
    click_registration_action(
        "email",
        label,
        image_name="btn_next.png",
        x_ratio=0.50,
        y_ratio=0.48,
        timeout=8,
        confidence=0.62,
    )


def submit_email_and_wait_for_code_screen(email_addr=None, max_attempts=3):
    # ClubGG's email page uses invisible reCAPTCHA: the first Next click shows a
    # red "Captcha verification failed" error, and simply clicking Next a second
    # time passes it. The email is already in the field, so we do NOT re-type it
    # -- we just re-click Next while we remain on the email screen.
    _click_email_next()
    log.info("   email submit completed; checking for verification code screen")
    next_clicks = 1
    max_clicks = 1 + EMAIL_CAPTCHA_MAX_RETRIES
    start = time.time()
    last_state = "unknown"
    while True:
        elapsed = time.time() - start
        if registration_code_screen_visible():
            return True
        image = capture_clubgg_window_image()
        state, _ = classify_registration_screen(
            image=image,
            use_ocr=True,
            allow_ai=elapsed >= 4,
            save_unknown=False,
            log_state=True,
        )
        last_state = state
        if state == "email_verification":
            return True
        # Still on the email page a couple seconds after clicking Next -> the
        # recaptcha error is showing. Click Next again (second click passes it).
        still_on_email = state in ("email", "unknown", "loading")
        captcha_msg = email_submit_retry_error_visible(image=image)
        if (captcha_msg or (still_on_email and elapsed >= 2.5)) and next_clicks < max_clicks:
            next_clicks += 1
            reason = "captcha error shown" if captcha_msg else f"still on email after {elapsed:.0f}s"
            log.warning(f"   clicking Next again ({next_clicks}/{max_clicks}); {reason}")
            time.sleep(1.0)
            _click_email_next(f"Next button retry #{next_clicks}")
            start = time.time()  # fresh watch window for this submit
            time.sleep(1.5)
            continue
        if next_clicks >= max_clicks and still_on_email and elapsed >= 4:
            break
        time.sleep(0.7)
    image = capture_clubgg_window_image()
    path = save_registration_screen_debug(image, f"email_submit_failed_{last_state}", [])
    log.warning(f"   email submit did not reach verification screen after {next_clicks} Next clicks; screenshot={path}")
    return False


def register_via_pyautogui(animator):
    """Last-resort fallback when CDP isn't reachable."""
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}

    log.warning("âš ï¸ Falling back to PyAutoGUI image clicks (likely blocked by WebView2)")
    email_addr = animator["email"]
    email_pass = animator.get("email_password")
    nickname = None
    password = get_account_password(animator)
    if not password:
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    try:
        minimize_console_windows_for_pyautogui()
        focus_clubgg_window()
        entry_state, _entry_reasons = wait_for_registration_entry_state(timeout=40)
        email_already_submitted = False
        if entry_state == "join":
            click_required("btn_join.png", "Join button", timeout=8)
            wait_for_image_gone("btn_join.png", "Join screen", timeout=6)
            log.info(f"   Waiting {PYAUTO_AFTER_JOIN_DELAY:.1f}s for email page to settle")
            time.sleep(PYAUTO_AFTER_JOIN_DELAY)
            wait_for_registration_state("email", "before entering registration email", timeout=25)
        elif entry_state == "email":
            log.info("   registration already on email screen; skipping Join click")
        elif entry_state == "email_verification":
            log.info("   registration already on verification screen; skipping Join/email submit")
            email_already_submitted = True
        else:
            image = capture_clubgg_window_image()
            path = save_registration_screen_debug(image, f"unexpected_entry_{entry_state}", _entry_reasons)
            raise UnknownRegistrationScreenError(
                f"Registration started on unexpected screen {entry_state}; screenshot={path}"
            )

        if not email_already_submitted:
            enter_email(email_addr)
            state, _reasons = classify_registration_screen(
                use_ocr=True,
                allow_ai=False,
                save_unknown=False,
                log_state=True,
            )
            if state == "email_verification" or registration_code_screen_visible():
                log.info("   email entry already reached verification screen; skipping email Next click")
                email_already_submitted = True
            else:
                log.info(f"   Waiting {PYAUTO_AFTER_EMAIL_PASTE_DELAY:.1f}s before clicking Next")
                time.sleep(PYAUTO_AFTER_EMAIL_PASTE_DELAY)
                if not submit_email_and_wait_for_code_screen(email_addr=email_addr, max_attempts=3):
                    log.warning("   verification code screen not reached; not updating dashboard to pending_verification")
                    return {
                        "success": False,
                        "error_code": "registration_not_at_code_screen",
                        "error": "Registration did not reach verification code screen",
                    }
                time.sleep(PYAUTO_AFTER_NEXT_DELAY)

        wait_for_registration_state("email_verification", "before waiting for dashboard verification code", timeout=8)
        log.info("   verification code screen confirmed; updating dashboard to pending_verification")
        status_result = update_registration_status(animator["id"], REGISTRATION_STATUS_PENDING_VERIFICATION)
        if not status_result.get("success"):
            log.warning(f"Dashboard status update failed: {status_result.get('error', status_result)}")
        code = wait_for_code_any_source(animator["id"], email_addr, email_pass, timeout=VERIFICATION_CODE_TIMEOUT_SECONDS)
        if not code:
            mark_verification_timeout(animator, VERIFICATION_CODE_TIMEOUT_SECONDS)
            return {
                "success": False,
                "error": f"No verification code received within {VERIFICATION_CODE_TIMEOUT_SECONDS}s",
                "error_code": REGISTRATION_STATUS_VERIFICATION_TIMEOUT,
            }

        if MANUAL_CODE_ENTRY:
            wait_for_manual_code_entry(code)
            log.info(f"   Manual code entered; waiting {PYAUTO_AFTER_MANUAL_CODE_DELAY:.1f}s before Use password")
            time.sleep(PYAUTO_AFTER_MANUAL_CODE_DELAY)
        else:
            wait_for_registration_state("email_verification", "before entering verification code", timeout=8)
            enter_verification_code(code)
            if image_visible("btn_use-password.png", confidence=0.65):
                log.info("   Use password button visible after code entry; skipping Verify click")
            else:
                click_verify_button()
            wait_for_stable_registration_state(
                ("passkey", "loading"),
                "after verification code submit",
                timeout=10,
                consecutive=2,
                allow_ai=True,
            )
            time.sleep(1)
        wait_for_registration_state("passkey", "before clicking Use password", timeout=12)
        click_registration_action(
            "passkey",
            "Use password button",
            image_name="btn_use-password.png",
            x_ratio=0.50,
            y_ratio=0.48,
            timeout=8,
            confidence=0.65,
        )
        wait_for_stable_registration_state(
            ("set_password", "loading"),
            "after clicking Use password",
            timeout=10,
            consecutive=2,
            allow_ai=True,
        )
        time.sleep(0.8)
        wait_for_registration_state("set_password", "before filling registration password", timeout=10)
        for password_attempt in range(1, 3):
            if password_attempt > 1:
                log.warning("   still on Set Password after Next; retrying password fields once")
                wait_for_registration_state("set_password", "before retrying registration password", timeout=8)
            enter_password_fields(password)
            click_registration_action(
                "set_password",
                "Next button after password",
                image_name="btn_next.png",
                x_ratio=0.50,
                y_ratio=0.79,
                timeout=8,
                confidence=0.62,
            )
            try:
                wait_for_stable_registration_state(
                    ("complete_signup", "country_dropdown", "passkey", "profile", "profile_duplicate", "promo", "loading"),
                    "after clicking Next on password screen",
                    timeout=14,
                    consecutive=1,
                    allow_ai=True,
                )
                break
            except UnknownRegistrationScreenError:
                if password_attempt >= 2:
                    raise
                state, _reasons = classify_registration_screen(
                    image=capture_clubgg_window_image(),
                    use_ocr=True,
                    allow_ai=False,
                    save_unknown=False,
                    log_state=True,
                )
                if state != "set_password":
                    raise
        time.sleep(1.5)

        post_password_state = wait_for_post_password_registration_state(timeout=25)
        if post_password_state == "complete_signup":
            wait_for_registration_state(("complete_signup", "country_dropdown"), "before handling Complete Sign Up", timeout=8)
            finish_complete_signup_page(animator)
            handle_initial_passkey_after_complete(timeout=12)
            nickname = finish_registration_legacy_tail(animator, timeout=30)
            if not nickname:
                raise ProfileSetupTimeoutError("Profile setup did not complete with an accepted username")
            time.sleep(3)

            player_id = None
            if click_me_button_if_visible():
                player_id = scrape_player_id_from_me_screen()

            return {
                "success": True,
                "clubgg_username": nickname,
                "clubgg_password": password,
                "clubgg_player_id": player_id,
            }

        if post_password_state == "unknown":
            image = capture_clubgg_window_image()
            path = save_registration_screen_debug(image, "unknown_post_password", ["post_password_state_unknown"])
            raise UnknownRegistrationScreenError(f"Post-password registration screen was not detected; screenshot={path}")

        nickname = finish_registration_legacy_tail(animator)
        if not nickname:
            raise ProfileSetupTimeoutError("Profile setup did not complete with an accepted username")
        player_id = None
        if click_me_button_if_visible():
            player_id = scrape_player_id_from_me_screen()

        return {
            "success": True,
            "clubgg_username": nickname,
            "clubgg_password": password,
            "clubgg_player_id": player_id,
        }
    except ProfileSetupTimeoutError as e:
        mark_profile_setup_timeout(animator)
        kill_clubgg()
        return {"success": False, "error_code": REGISTRATION_STATUS_PROFILE_SETUP_TIMEOUT, "error": str(e)}
    except ProfileSetupSelectionError as e:
        mark_profile_setup_selection_failed(animator, e)
        kill_clubgg()
        return {"success": False, "error_code": PROFILE_SETUP_SELECTION_FAILED_TASK, "error": str(e)}
    except UnknownRegistrationScreenError as e:
        kill_clubgg()
        return {"success": False, "error_code": "unknown_registration_screen", "error": str(e)}
    except NicknameScreenNotReachedError as e:
        log.warning(f"   nickname screen not visible; not entering profile setup wait: {e}")
        return {
            "success": False,
            "error_code": "nickname_screen_not_reached",
            "error": "Registration did not reach nickname/profile screen",
        }
    except NicknameConflictError as e:
        mark_username_required(animator)
        return {"success": False, "error_code": "nickname_conflict", "error": str(e)}
    except Exception as e:
        log.error(f"PyAutoGUI fallback error: {e}")
        return {"success": False, "error": str(e)}


# Legacy animator queue support. New dashboard work should arrive as
# register_animator bot_tasks, but older "pending" API records still land here.
def process_animator(animator_id):
    # Legacy pending-animator intake. Registration is now driven by register_animator
    # bot_tasks (claimed, carrying a task_id so the Change-2 verification loop can PATCH
    # result.verification on the task). This legacy path runs a sign-up WITHOUT a task_id
    # and RACES the bot_task path (realtime on the animators table + the poll sweep),
    # leaving the task queued/unclaimed and the code states published nowhere. Disabled on
    # the registration worker by default; set ENABLE_LEGACY_ANIMATOR_SWEEP=1 to restore.
    if worker_handles_registration() and os.getenv("ENABLE_LEGACY_ANIMATOR_SWEEP", "0") != "1":
        log.info(f"[REG] legacy animator intake disabled -> {animator_id} must run via a "
                 f"register_animator bot_task (skipping the no-task_id path)")
        return
    animator = fetch_animator(animator_id)
    if not animator:
        log.error(f"Could not fetch animator {animator_id}")
        return

    created_at = parse_timestamp(animator.get("created_at"))
    if not PROCESS_EXISTING_PENDING and BOT_STARTED_AT and created_at and created_at <= BOT_STARTED_AT:
        log.info(f"â© Skipping {animator['name']} â€” created before this bot session")
        return
    if not is_pending_status(animator.get("registration_status", "")):
        log.info(f"â© Skipping {animator['name']} â€” not pending")
        return
    result = perform_registration(animator)
    if not result.get("success"):
        log.error(f"{animator['name']}: {result.get('error', 'Registration failed')}")


# â”€â”€ Polling fallback â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def poll_fallback(known_ids, started_at):
    while True:
        try:
            r = api_get("pending")
            if r.get("success"):
                new_tasks = []
                for t in r.get("tasks", []):
                    aid = t.get("id")
                    if not aid or not is_pending_status(t.get("registration_status", "")):
                        continue
                    if remember_animator(aid, known_ids):
                        new_tasks.append(t)
                if new_tasks:
                    log.info(f"ðŸ”„ Poll: {len(new_tasks)} NEW pending task(s)")
                for t in new_tasks:
                    task_queue.put(t["id"])
        except Exception as e:
            log.warning(f"Poll error: {e}")
        time.sleep(POLL_INTERVAL)


# â”€â”€ Main â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def main():
    global BOT_STARTED_AT
    enable_windows_dpi_awareness()
    ensure_windows_admin()

    log.info("=" * 60)
    log.info("ðŸ¤– ClubGG Registration Bot â€” CDP Edition")
    log.info(f"   API: {API_BASE}")
    log.info(f"   Realtime: {'Enabled' if SUPABASE_URL else 'Disabled'}")
    log.info(f"   ClubGG: {CLUBGG_EXE_PATH}")
    log.info(f"   CDP: http://{CDP_HOST}:{CDP_PORT}")
    log.info(f"   Playwright: {'OK' if PLAYWRIGHT_OK else 'MISSING'}")
    log.info(f"   PyAutoGUI fallback: {'enabled' if PYAUTOGUI_OK and not DISABLE_PYAUTOGUI_FALLBACK else 'disabled'}")
    log.info(f"   Existing pending tasks: {'process' if PROCESS_EXISTING_PENDING else 'ignore'}")
    log.info(f"   Poll: {POLL_INTERVAL}s | Retries: {MAX_RETRIES}")
    log.info(f"   Realtime reconnect: {REALTIME_RECONNECT_DELAY:.0f}s | Heartbeat: {REALTIME_HEARTBEAT_INTERVAL:.0f}s")
    log.info("=" * 60)

    if not API_BASE or not API_KEY:
        log.error("âŒ Missing API_BASE_URL or API_KEY in .env")
        sys.exit(1)
    if not PLAYWRIGHT_OK:
        log.error("âŒ Playwright is required. Run: pip install playwright && playwright install chromium")
        sys.exit(1)

    known_ids = set()
    started_at = datetime.now(timezone.utc)
    BOT_STARTED_AT = started_at
    try:
        r = api_get("pending")
        if r.get("success"):
            existing_tasks = [t for t in r.get("tasks", []) if t.get("id") and is_pending_status(t.get("registration_status", ""))]
            if PROCESS_EXISTING_PENDING:
                for t in existing_tasks:
                    known_ids.add(t["id"])
                    task_queue.put(t["id"])
                log.info(f"ðŸ“‹ Queued {len(existing_tasks)} pre-existing pending animator(s) for processing")
            else:
                for t in existing_tasks:
                    known_ids.add(t["id"])
                log.info(f"ðŸ“‹ Ignoring {len(known_ids)} pre-existing animator(s) â€” only NEW ones will be processed")
    except Exception:
        pass

    send_worker_heartbeat()
    log.info("ðŸ’“ Heartbeat sent")
    threading.Thread(target=worker_heartbeat_loop, daemon=True).start()
    log.info(f"Worker heartbeat loop started ({BOT_HEARTBEAT_INTERVAL:g}s)")

    if SUPABASE_URL:
        threading.Thread(target=realtime_listener, args=(known_ids, started_at), daemon=True).start()
        log.info("âš¡ Realtime listener started")
    threading.Thread(target=poll_fallback, args=(known_ids, started_at), daemon=True).start()
    log.info("ðŸ”„ Poll fallback started")

    recently_processed = set()
    while True:
        try:
            try:
                aid = task_queue.get(timeout=30)
            except queue.Empty:
                send_worker_heartbeat()
                continue
            if aid in recently_processed:
                continue
            recently_processed.add(aid)
            if len(recently_processed) > 500:
                recently_processed = set(list(recently_processed)[-200:])
            process_animator(aid)
            send_worker_heartbeat()
        except KeyboardInterrupt:
            log.info("ðŸ‘‹ Stopped by user")
            log.info(f"Stats: {stats}")
            break
        except Exception as e:
            log.error(f"Unexpected: {e}")
            log.error(traceback.format_exc())


def fetch_animator(animator_id):
    detail = api_get("get-task", {"id": animator_id}, retries=2, timeout=10)
    if detail.get("success") and isinstance(detail.get("task"), dict):
        return detail["task"]
    return None


def tag_automation_path(result, path):
    """Annotate a registration result dict with which path produced it."""
    if isinstance(result, dict):
        result.setdefault("automation_path", path)
    return result


def _run_full_registration_for_worker(animator, task_id=None):
    """Run a worker registration through the continuous MITM-aware flow
    (run_full_registration_test) -- the same path as `--run-full`. That flow updates the
    dashboard status throughout (pending_verification -> password_setup -> registered /
    nickname_unavailable / needs_attention), calls complete-registration (with
    registered_country), and logs the account out itself. Here we only translate its
    outcome into the worker's result/stats shape (never re-marking the dashboard)."""
    # Guard: the worker can re-run an animator from its own in-memory pending list/cache
    # even though the dashboard's pending query already excludes registered animators
    # (confirmed with the dashboard team 2026-10-19). Re-fetch the LIVE status and skip if
    # it is no longer pending -- avoids a wasted run (a fresh email/IP + a needless
    # reCAPTCHA hit) on an already-registered account, and avoids a failed re-run clobbering
    # the record. Belt-and-suspenders with the terminal-status set + the dashboard 409 guard.
    _aid = animator.get("id")
    if _aid:
        try:
            _live = fetch_animator(_aid)
            _st = str((_live or {}).get("registration_status") or "").strip().lower()
            # Only skip when the animator genuinely reached a TERMINAL state (already handled) --
            # NOT when it merely shows a transient in-flight status like 'running'/'claimed' that
            # THIS worker set moments ago via the claim/update-task fallback. Skipping on our own
            # transient 'running' caused a self-race (2026-11-25, kashif21900 + ddsf): the guard
            # fired before the 15s settle (no ClubGG launch), returned success, and bot-api's
            # complete-task flipped the row to 'registered' with NO code. Exclude those transients,
            # and return success=False so the caller NEVER completes a skipped run as a registration.
            _transient = {"running", "claimed", "claiming", "processing", "in_progress"}
            if _live and _st and _st not in _transient and not is_pending_status(_st):
                log.info(f"[REG] {animator.get('name')}: live status='{_st}' is terminal/already-handled; "
                         f"skipping re-run (task will NOT be completed as registered)")
                return {"success": False, "skipped": True, "registration_status": _st}
        except Exception as e:
            log.warning(f"[REG] could not re-check live status before run ({e}); proceeding")
    # interaction.py lives in registration_flow/ and imports its siblings (screen_model, ...)
    # by bare name, so that dir must be on sys.path for the import to resolve.
    _rf_dir = os.path.join(SCRIPT_DIR, "registration_flow")
    if _rf_dir not in sys.path:
        sys.path.insert(0, _rf_dir)
    try:
        from interaction import run_full_registration_test
    except Exception:
        from registration_flow.interaction import run_full_registration_test
    try:
        res = run_full_registration_test(animator_id=animator.get("id"), task_id=task_id) or {}
    except Exception as e:
        log.error(f"[REG] registration flow error: {e}")
        log.error(traceback.format_exc())
        try:
            kill_clubgg()
        except Exception:
            pass
        stats["failed"] += 1
        return {"success": False, "error": str(e)}
    prof = res.get("profile") if isinstance(res, dict) else None
    accepted = prof.get("accepted") if isinstance(prof, dict) else None
    outcome = res.get("nickname_outcome") if isinstance(res, dict) else None
    if res.get("success") and accepted is True:
        stats["registered"] += 1
        nickname = prof.get("nickname") if isinstance(prof, dict) else None
        result = {"success": True, "worker_status": REGISTRATION_STATUS_REGISTERED}
        # Phase B: merge the nickname outcome into complete-task's result. State 1 ->
        # clubgg_username = applied nickname; State 2 -> nickname_applied=false +
        # nickname_message + clubgg_username_guess + nickname_source, and NO clubgg_username
        # (so bot-api never copies the chosen name onto the row as the real username).
        if isinstance(outcome, dict):
            result.update(outcome)
        else:
            result["clubgg_username"] = nickname  # legacy fallback
        # Custom proxy: carry the country we actually registered under so bot-api mirrors it onto
        # the record (preferred_flag_code). Provider runs won't set it (flag already correct).
        rc = res.get("registration_country") if isinstance(res, dict) else None
        if rc:
            result["registration_country"] = str(rc).lower()
        log.info(f"[REG] {animator.get('name')}: registered "
                 f"(nickname_applied={result.get('nickname_applied')} "
                 f"clubgg_username={result.get('clubgg_username')!r} "
                 f"registration_country={result.get('registration_country')})")
        return result
    # Reached the profile but not accepted (taken/unconfirmed -> dashboard already flagged
    # nickname_unavailable/nickname_unconfirmed), or a stage failed/timed out (run_full set
    # the status / needs_attention already). Report failure for stats; do NOT re-mark.
    stats["failed"] += 1
    reason = res.get("reason") or (prof.get("reason") if isinstance(prof, dict) else None)
    log.warning(f"[REG] {animator.get('name')}: not registered "
                f"(stage={res.get('stage')} reason={reason} accepted={accepted})")
    return {"success": False, "stage": res.get("stage"), "reason": reason, "accepted": accepted,
            "error": res.get("error")}


def perform_registration(animator, registration_context=None, task_id=None):
    if not animator:
        return {"success": False, "error": "Missing animator data"}
    if not animator.get("email"):
        return {"success": False, "error": "Missing email address"}
    if not get_account_password(animator):
        log_missing_password_context(animator)
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    stats["total_attempts"] += 1

    # Registration runs the continuous MITM-aware flow (same as --run-full). It does the
    # locked-geometry blind navigation, the decrypting MITM for ClubGG's authoritative
    # nickname verdict + registered_country, every dashboard status update, and the
    # post-registration logout. The legacy CDP/PyAutoGUI path below is RETIRED for
    # registration (kept, unreachable).
    return _run_full_registration_for_worker(animator, task_id=task_id)

    direct_geo = None
    # Phase 1: confirm the dashboard proxy actually works and exits in the
    # expected country before we launch ClubGG on it.
    if USE_DASHBOARD_PROXY and VERIFY_PROXY_GEO:
        proxy_server = get_proxy_server(animator)
        if proxy_server:
            expected_country, _country_field = get_proxy_country_code(animator)
            if not expected_country:
                log.warning(
                    "   Proxy expected country is not present in dashboard data; "
                    "worker can verify proxy health but cannot detect country mismatch"
                )
            geo = verify_proxy_egress(proxy_server, expected_country=expected_country)
            direct_geo = geo
            if geo.get("ok"):
                log.info(f"[PROXY] direct_test country={geo.get('country')} expected={geo.get('expected_country')} match={geo.get('country_match')} healthy=True exit_ip={geo.get('ip')}")
                if geo.get("country_match") is False:
                    log.warning(
                        f"   Proxy country MISMATCH: exit={geo.get('country')} "
                        f"expected={geo.get('expected_country')}"
                    )
                    if PROXY_GEO_STRICT:
                        return {
                            "success": False,
                            "error_code": "proxy_country_mismatch",
                            "error": f"Proxy exits in {geo.get('country')} but {geo.get('expected_country')} expected",
                        }
            else:
                proxy_error = geo.get("error")
                log.warning(f"   Proxy egress check failed: {proxy_error}")
                if PROXY_AUTH_STRICT and is_proxy_auth_error(proxy_error):
                    log.error(
                        "   Proxy authentication rejected before ClubGG launch. "
                        "Fix/replace the dashboard proxy credentials or disable dashboard proxy for a local test."
                    )
                    return {
                        "success": False,
                        "error_code": "proxy_auth_failed",
                        "error": f"Proxy authentication failed: {proxy_error}",
                    }
                if PROXY_GEO_STRICT:
                    return {
                        "success": False,
                        "error_code": "proxy_unreachable",
                        "error": f"Proxy verification failed: {proxy_error}",
                    }

    for attempt in range(1, MAX_RETRIES + 1):
        log.info(f"Ã¢â€ÂÃ¢â€Â Attempt {attempt}/{MAX_RETRIES} for {animator['name']} Ã¢â€ÂÃ¢â€Â")
        if not launch_clubgg_with_cdp(animator):
            return {"success": False, "error": "Cannot launch ClubGG"}

        if SKIP_CDP_WAIT:
            # Give ClubGG time to start + open its first proxied connections
            # (so the proxy preflight sees traffic), but skip the ~40s dead wait
            # on a CDP port that never opens on this CEF build.
            log.info(f"   Skipping CDP wait (CEF); letting ClubGG start for {CLUBGG_STARTUP_SETTLE_SECONDS}s then using PyAutoGUI")
            cdp_ready = False
            time.sleep(CLUBGG_STARTUP_SETTLE_SECONDS)
        else:
            cdp_ready = wait_for_cdp_endpoint()
        if USE_DASHBOARD_PROXY and ENFORCE_CLUBGG_PROXY_PREFLIGHT:
            preflight = evaluate_clubgg_proxy_preflight(animator, direct_geo=direct_geo, cdp_ready=cdp_ready)
            if not preflight.get("passed"):
                return {
                    "success": False,
                    "error_code": "clubgg_proxy_preflight_failed",
                    "error": f"ClubGG proxy preflight failed: {preflight.get('reason')}",
                    "preflight": preflight.get("checks"),
                }
        result = None
        if cdp_ready:
            log.info("AUTOMATION_PATH=cdp (CDP endpoint reachable; driving DOM via Playwright)")
            stats["cdp_attempts"] += 1
            result = register_via_cdp(animator)
            if result and result.get("success"):
                stats["cdp_success"] += 1
            result = tag_automation_path(result, "cdp")
        elif not DISABLE_PYAUTOGUI_FALLBACK:
            log.warning("AUTOMATION_PATH=pyautogui (CDP endpoint NOT reachable; falling back to image/OCR)")
            stats["pyauto_attempts"] += 1
            time.sleep(5)
            result = register_via_pyautogui(animator)
            if result and result.get("success"):
                stats["pyauto_success"] += 1
            result = tag_automation_path(result, "pyautogui")
        else:
            log.error("AUTOMATION_PATH=none (CDP not reachable and PyAutoGUI fallback disabled)")
            result = {"success": False, "error": "CDP not reachable and fallback disabled", "automation_path": "none"}

        if result and result.get("success"):
            completed_at_utc = utc_now_iso()
            complete_result = api_post("complete-registration", {
                "animator_id": animator["id"],
                "clubgg_username": result.get("clubgg_username"),
                "clubgg_password": result.get("clubgg_password"),
                "clubgg_player_id": result.get("clubgg_player_id"),
                "registered_at": completed_at_utc,
                "updated_at": completed_at_utc,
            })
            if not complete_result.get("success"):
                log.warning(f"Dashboard complete-registration failed: {complete_result.get('error', complete_result)}")
                update_registration_status(animator["id"], REGISTRATION_STATUS_REGISTERED)
            update_registration_complete_fields(animator["id"], completed_at_utc)
            stats["registered"] += 1
            log.info(f"Ã¢Å“â€¦ {animator['name']}: registered (total: {stats['registered']})")
            log.info(f"{animator['name']}: registration completed at {completed_at_utc} UTC")
            log.info(f"{animator['name']}: registration worker finished; session worker will handle login/join")
            kill_clubgg()
            log.info("Waiting for next pending task...")
            return {
                "success": True,
                "clubgg_username": result.get("clubgg_username"),
                "clubgg_password": result.get("clubgg_password"),
                "clubgg_player_id": result.get("clubgg_player_id"),
                "registration_completed_at": completed_at_utc,
                "club_join_attempted": False,
                "worker_status": REGISTRATION_STATUS_REGISTERED,
            }

        if result and result.get("error_code") == "nickname_screen_not_reached":
            log.warning(f"{animator['name']}: nickname/profile screen was not reached; stopping registration task cleanly")
            kill_clubgg()
            time.sleep(3)
            return result

        log.error(f"Ã¢ÂÅ’ {animator['name']}: {result.get('error') if result else 'unknown'}")
        kill_clubgg()
        time.sleep(5)
        if result and result.get("error_code") == REGISTRATION_STATUS_VERIFICATION_TIMEOUT:
            log.warning(f"{animator['name']}: registration stopped after verification timeout; waiting for dashboard retry")
            kill_clubgg()
            time.sleep(3)
            return result
        if result and result.get("error_code") == "nickname_conflict":
            log.warning(f"{animator['name']}: preferred username unavailable; waiting for dashboard update")
            kill_clubgg()
            time.sleep(3)
            return result
        if result and result.get("error_code") == REGISTRATION_STATUS_PROFILE_SETUP_TIMEOUT:
            log.warning(f"{animator['name']}: profile setup timed out; stopping registration task cleanly")
            kill_clubgg()
            time.sleep(3)
            return result
        if result and result.get("error_code") == PROFILE_SETUP_SELECTION_FAILED_TASK:
            log.warning(f"{animator['name']}: profile setup selection failed; waiting for screenshot/UI calibration")
            kill_clubgg()
            time.sleep(3)
            return result
    stats["failed"] += 1
    return {"success": False, "error": f"All {MAX_RETRIES} registration attempts failed"}


# Session compatibility code starts here. It is intentionally kept out of the
# registration task route and is only used by login_flow/session_flow entrypoints.
def login_form_still_visible():
    return any(
        image_visible(name, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
        for name in ("btn_signin.png", "input_login_email.png", "input_login_password.png")
    )


def detect_logged_in_home(timeout=15):
    start = time.time()
    stable_hits = 0
    while time.time() - start < timeout:
        me_visible = image_visible("btn_me.png", confidence=0.65)
        membership_visible = image_visible("get_membership.png", confidence=0.65)

        if login_form_still_visible():
            stable_hits = 0
            time.sleep(1)
            continue

        if me_visible and membership_visible:
            stable_hits += 1
            if stable_hits >= 2:
                return True, "stable logged-in home indicators visible"
        elif me_visible or membership_visible:
            stable_hits += 1
            if stable_hits >= 4:
                return True, "single home indicator remained visible consistently"
        else:
            stable_hits = 0

        if image_visible("btn_join.png", confidence=0.65):
            return False, "Join button visible; session is not logged in automatically"
        time.sleep(1)
    return False, "Could not confirm logged-in home screen"


def perform_login(animator):
    if not animator:
        return {"success": False, "error": "Missing animator data"}
    if not animator.get("email"):
        return {"success": False, "error": "Missing email address"}
    if not get_account_password(animator):
        log_missing_password_context(animator)
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    for attempt in range(1, MAX_RETRIES + 1):
        log.info(f"Ã¢â€ÂÃ¢â€Â Login attempt {attempt}/{MAX_RETRIES} for {animator['name']} Ã¢â€ÂÃ¢â€Â")
        if not launch_clubgg_with_cdp(animator):
            return {"success": False, "error": "Cannot launch ClubGG"}

        wait_for_cdp_endpoint()
        time.sleep(8)
        success, message = detect_logged_in_home(timeout=12)
        if success:
            log.info(f"Ã¢Å“â€¦ {animator['name']}: login confirmed ({message})")
            kill_clubgg()
            time.sleep(3)
            return {"success": True, "message": message}

        log.warning(f"{animator['name']}: login not confirmed ({message})")
        kill_clubgg()
        time.sleep(5)

    return {"success": False, "error": "Session did not reach logged-in home screen"}


def perform_login_v2(animator):
    if not animator:
        return {"success": False, "error": "Missing animator data"}
    if not animator.get("email"):
        return {"success": False, "error": "Missing email address"}
    if not get_account_password(animator):
        log_missing_password_context(animator)
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    for attempt in range(1, MAX_RETRIES + 1):
        log.info(f"Login attempt {attempt}/{MAX_RETRIES} for {animator['name']}")
        if not launch_clubgg_with_cdp(animator):
            return {"success": False, "error": "Cannot launch ClubGG"}

        wait_for_cdp_endpoint()
        time.sleep(5)
        success, message = detect_logged_in_home(timeout=8)
        if success:
            log.info(f"{animator['name']}: login confirmed ({message})")
            return {"success": True, "message": message}

        log.info(f"{animator['name']}: auto-login not confirmed ({message}); attempting sign-in flow")
        if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
            kill_clubgg()
            time.sleep(5)
            return {"success": False, "error": "Login screenshots required but PyAutoGUI fallback is unavailable"}

        result = login_via_pyautogui(animator)
        if result.get("success"):
            log.info(f"{animator['name']}: login confirmed ({result.get('message')})")
            return result

        log.warning(f"{animator['name']}: login not confirmed ({result.get('error')})")
        kill_clubgg()
        time.sleep(5)

    return {"success": False, "error": "Session did not reach logged-in home screen"}


def perform_join_club(animator, task):
    target = extract_join_club_target(task)
    if not target:
        return {"success": False, "error": "Missing club_code in join_club task payload"}

    success, _ = detect_logged_in_home(timeout=5)
    if not success:
        log.info(f"{animator['name']}: session not confirmed before join_club; attempting login first")
        login_result = perform_login_v2(animator)
        if not login_result.get("success"):
            return {"success": False, "error": f"Could not log in before join_club: {login_result.get('error')}"}

    if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
        return {"success": False, "error": "join_club currently requires PyAutoGUI screenshots"}

    join_result = join_club_via_pyautogui(target["club_code"])
    if not join_result.get("success"):
        return join_result

    return {
        "success": True,
        "message": join_result.get("message", "Join club flow completed"),
        "verified": bool(join_result.get("verified")),
        "club_id": target.get("dashboard_club_id"),
        "club_code": target.get("club_code"),
        "club_name": target.get("club_name"),
        "club_join_status": "joined",
        "session_active": True,
        "login_status": "logged_in",
        "joined_at": datetime.now(timezone.utc).isoformat(),
    }


def perform_enter_club(animator, task):
    target = extract_join_club_target(task)
    if not target:
        return {"success": False, "error": "Missing club_code in enter_club task payload"}

    success, _ = detect_logged_in_home(timeout=5)
    if not success:
        log.info(f"{animator['name']}: session not confirmed before enter_club; attempting login first")
        login_result = perform_login_v2(animator)
        if not login_result.get("success"):
            return {"success": False, "error": f"Could not log in before enter_club: {login_result.get('error')}"}

    if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
        return {"success": False, "error": "enter_club currently requires PyAutoGUI screenshots"}

    enter_result = enter_existing_club_via_pyautogui(target["club_code"])
    if not enter_result.get("success"):
        return enter_result

    return {
        "success": True,
        "message": enter_result.get("message", "Enter club flow completed"),
        "verified": bool(enter_result.get("verified")),
        "club_id": target.get("dashboard_club_id"),
        "club_code": target.get("club_code"),
        "club_name": target.get("club_name"),
        "club_join_status": "joined",
        "session_active": True,
        "login_status": "logged_in",
        "joined_at": animator.get("joined_at") or datetime.now(timezone.utc).isoformat(),
        "club_action": "enter_club",
    }


def perform_club_access(animator, task):
    action = str((task or {}).get("action") or "").strip().lower()
    if action == "enter_club" or animator_has_joined_club(animator):
        return perform_enter_club(animator, task)
    return perform_join_club(animator, task)


def update_animator_for_club_access_success(animator_id, result, task_id=None, current_task="join_club"):
    update_animator_fields(
        animator_id,
        club_join_status="joined",
        club_id=result.get("club_id"),
        club_name=result.get("club_name"),
        joined_at=result.get("joined_at"),
        worker_status="in_club",
        current_bot_task_id=task_id,
        current_task=current_task,
        session_active=True,
        login_status="logged_in",
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )


def update_animator_for_club_access_failure(animator_id, task_id=None, current_task="join_club"):
    update_animator_fields(
        animator_id,
        club_join_status="failed",
        worker_status="failed",
        current_bot_task_id=task_id,
        current_task=current_task,
        session_active=True,
        login_status="logged_in",
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )


def perform_logout(animator, reason=None, task_id=None):
    if not animator:
        return {"success": False, "error": "Missing animator data"}
    if reason:
        log.info(f"{animator['name']}: logging out ({reason})")
    else:
        log.info(f"{animator['name']}: logging out")

    kill_clubgg()
    profile_result = clear_webview_profile(animator)
    success = profile_result.get("success", True)

    animator_id = animator.get("id")
    if animator_id:
        update_animator_fields(
            animator_id,
            login_status="logged_out",
            worker_status="idle",
            session_active=False,
            current_bot_task_id=task_id,
            current_task="logout_animator" if task_id else "session_closed",
            updated_at=datetime.now(timezone.utc).isoformat(),
            last_seen_at=datetime.now(timezone.utc).isoformat(),
        )

    return {
        "success": success,
        "message": "Animator session logged out" if success else "Animator session closed but profile reset failed",
        "session_active": False,
        "login_status": "logged_out",
        "worker_status": "idle",
        "profile_cleared": profile_result.get("cleared", False),
        "profile_dir": profile_result.get("profile_dir"),
        "logout_reason": reason,
        "error": profile_result.get("error"),
    }


def maybe_join_club_after_registration(animator, join_context=None):
    if not AUTO_JOIN_AFTER_REGISTRATION:
        return {
            "attempted": False,
            "joined": False,
            "club_join_status": "skipped",
            "message": "Automatic join after registration is disabled",
        }

    join_source = join_context if isinstance(join_context, dict) else animator
    if not is_join_club_requested(join_source):
        log.info(f"{animator['name']}: join club was not requested during registration; leaving session after signup")
        return {
            "attempted": False,
            "joined": False,
            "club_join_status": "not_requested",
            "message": "Join club was not requested for this registration task",
        }

    join_source = join_context if extract_join_club_target(join_context) else animator
    target = extract_join_club_target(join_source)
    if not target:
        log.info(f"{animator['name']}: no club target attached to registration; skipping auto join")
        return {
            "attempted": False,
            "joined": False,
            "club_join_status": "missing_target",
            "message": "No club target attached to registration",
        }

    animator_id = animator.get("id")
    if animator_id:
        update_animator_fields(
            animator_id,
            club_join_status="joining",
            worker_status="joining_club",
            session_active=True,
            login_status="logged_in",
            updated_at=datetime.now(timezone.utc).isoformat(),
            last_seen_at=datetime.now(timezone.utc).isoformat(),
        )

    log.info(f"{animator['name']}: attempting automatic club join after registration")
    result = perform_club_access(animator, join_source)

    if result.get("success"):
        if animator_id:
            update_animator_fields(
                animator_id,
                club_join_status="joined",
                club_id=result.get("club_id"),
                club_name=result.get("club_name"),
                joined_at=result.get("joined_at"),
                worker_status="in_club",
                session_active=True,
                login_status="logged_in",
                updated_at=datetime.now(timezone.utc).isoformat(),
                last_seen_at=datetime.now(timezone.utc).isoformat(),
            )
        if AUTO_LOGOUT_AFTER_JOIN:
            log.warning("Automatic logout after join is not implemented yet; leaving session active")
        return {"attempted": True, "joined": True, **result}

    if animator_id:
        update_animator_fields(
            animator_id,
            club_join_status="failed",
            worker_status="failed",
            session_active=True,
            login_status="logged_in",
            updated_at=datetime.now(timezone.utc).isoformat(),
            last_seen_at=datetime.now(timezone.utc).isoformat(),
        )
    log.warning(f"{animator['name']}: automatic club join failed ({result.get('error', 'unknown error')})")
    return {
        "attempted": True,
        "joined": False,
        "club_join_status": "failed",
        "club_join_error": result.get("error", "Join club failed"),
        "message": result.get("error", "Join club failed"),
    }


def maybe_join_club_after_login(animator, join_context=None, task_id=None):
    if not AUTO_JOIN_AFTER_LOGIN:
        return {
            "attempted": False,
            "joined": False,
            "club_join_status": "skipped",
            "message": "Automatic join after login is disabled",
        }

    join_source = join_context if isinstance(join_context, dict) else animator
    if not is_join_club_requested(join_source):
        log.info(f"{animator['name']}: join club was not requested during login; leaving session at the logged-in screen")
        return {
            "attempted": False,
            "joined": False,
            "club_join_status": "not_requested",
            "message": "Join club was not requested for this login task",
        }

    join_source = join_context if extract_join_club_target(join_context) else animator
    target = extract_join_club_target(join_source)
    if not target:
        log.info(f"{animator['name']}: no club target attached to login; skipping auto join")
        return {
            "attempted": False,
            "joined": False,
            "club_join_status": "missing_target",
            "message": "No club target attached to login",
        }

    animator_id = animator.get("id")
    if animator_id:
        update_animator_fields(
            animator_id,
            club_join_status="joining",
            worker_status="joining_club",
            current_bot_task_id=task_id,
            current_task="login_animator",
            session_active=True,
            login_status="logged_in",
            updated_at=datetime.now(timezone.utc).isoformat(),
            last_seen_at=datetime.now(timezone.utc).isoformat(),
        )

    log.info(f"{animator['name']}: attempting automatic club join after login")
    result = perform_club_access(animator, join_source)

    if result.get("success"):
        if animator_id:
            update_animator_fields(
                animator_id,
                club_join_status="joined",
                club_id=result.get("club_id"),
                club_name=result.get("club_name"),
                joined_at=result.get("joined_at"),
                worker_status="in_club",
                current_bot_task_id=task_id,
                current_task="login_animator",
                session_active=True,
                login_status="logged_in",
                updated_at=datetime.now(timezone.utc).isoformat(),
                last_seen_at=datetime.now(timezone.utc).isoformat(),
            )
        return {"attempted": True, "joined": True, **result}

    if animator_id:
        update_animator_fields(
            animator_id,
            club_join_status="failed",
            worker_status="failed",
            current_bot_task_id=task_id,
            current_task="login_animator",
            session_active=True,
            login_status="logged_in",
            updated_at=datetime.now(timezone.utc).isoformat(),
            last_seen_at=datetime.now(timezone.utc).isoformat(),
        )
    log.warning(f"{animator['name']}: automatic club join after login failed ({result.get('error', 'unknown error')})")
    return {
        "attempted": True,
        "joined": False,
        "club_join_status": "failed",
        "club_join_error": result.get("error", "Join club failed"),
        "message": result.get("error", "Join club failed"),
    }


def wait_for_followup_task_for_animator(animator_id, actions=None, timeout=60, poll_interval=3):
    if not animator_id:
        return None
    desired_actions = {str(action).strip().lower() for action in (actions or ()) if action}
    start = time.time()
    while time.time() - start < timeout:
        result = pending_bot_tasks()
        if result.get("success"):
            for task in result.get("tasks", []):
                if not isinstance(task, dict):
                    continue
                if not is_pending_bot_task_status(task.get("status", "")):
                    continue
                if extract_task_animator_id(task) != animator_id:
                    continue
                action = str(task.get("action") or "").strip().lower()
                if desired_actions and action not in desired_actions:
                    continue
                task_id = task.get("id")
                if not task_id:
                    continue
                claim_result = claim_bot_task(task_id)
                if not claim_result.get("success"):
                    continue
                update_bot_task_status(task_id, "running")
                detail = get_bot_task_detail(task_id)
                detailed_task = extract_bot_task(detail) or task
                return {"task_id": task_id, "task": detailed_task, "action": action}
        time.sleep(poll_interval)
    return None


def handle_post_registration_session(animator, post_join_result=None):
    join_result = post_join_result or {
        "attempted": False,
        "joined": False,
        "club_join_status": "not_requested",
        "message": "Join club was not requested for this registration task",
    }
    followup_action = None
    logout_result = None

    if not join_result.get("attempted"):
        if worker_handles_sessions():
            log.info(
                f"{animator['name']}: waiting up to {POST_REGISTRATION_FOLLOWUP_WAIT_SECONDS}s "
                "for a join_club or logout_animator follow-up task"
            )
            followup = wait_for_followup_task_for_animator(
                animator.get("id"),
                actions=("join_club", "enter_club", "logout_animator"),
                timeout=POST_REGISTRATION_FOLLOWUP_WAIT_SECONDS,
                poll_interval=3,
            )
            if followup:
                followup_action = followup.get("action")
                task_id = followup.get("task_id")
                task = followup.get("task") or {}
                if followup_action in ("join_club", "enter_club"):
                    access_result = perform_club_access(animator, task)
                    if access_result.get("success"):
                        update_animator_for_club_access_success(animator.get("id"), access_result, task_id=task_id, current_task=followup_action)
                        complete_bot_task(task_id, access_result)
                        join_result = {"attempted": True, "joined": True, **access_result}
                    else:
                        update_animator_for_club_access_failure(animator.get("id"), task_id=task_id, current_task=followup_action)
                        fail_bot_task(task_id, access_result.get("error", "Club access failed"))
                        join_result = {
                            "attempted": True,
                            "joined": False,
                            "club_join_status": "failed",
                            "club_join_error": access_result.get("error", "Club access failed"),
                            "message": access_result.get("error", "Club access failed"),
                        }
                elif followup_action == "logout_animator":
                    logout_result = perform_logout(animator, reason="Logout task triggered during post-registration wait", task_id=task_id)
                    if logout_result.get("success"):
                        complete_bot_task(task_id, logout_result)
                    else:
                        fail_bot_task(task_id, logout_result.get("error") or "Logout failed")
        else:
            log.info(
                f"{animator['name']}: registration worker will not claim join_club/enter_club follow-up tasks; leaving those for session workers"
            )

    if not logout_result:
        if join_result.get("attempted"):
            reason = "Completed post-registration club action"
        else:
            reason = f"No join trigger received within {POST_REGISTRATION_FOLLOWUP_WAIT_SECONDS}s after registration"
        logout_result = perform_logout(animator, reason=reason)

    return {
        "club_result": join_result,
        "logout_result": logout_result,
        "followup_action": followup_action,
    }


def handle_registration_bot_task(task_id, task, animator):
    current_status = animator.get("registration_status", "")
    if current_status == REGISTRATION_STATUS_REGISTERED:
        complete_bot_task(task_id, {"message": "Animator is already registered"})
        return
    if not is_pending_status(current_status):
        fail_bot_task(task_id, f"Animator is not in a registerable state ({current_status or 'unknown'})")
        return

    result = perform_registration(animator, task, task_id=task_id)
    if result.get("skipped"):
        # The run was SKIPPED (animator already terminal/already-handled) -- NOTHING was
        # registered this run. NEVER complete-task a skip: a completed task is immutable AND
        # bot-api historically read the completion as a registration and flipped the row to
        # 'registered' with no code (kashif21900/ddsf). Fail it with a specific reason so a
        # fresh task can be created to run it later; the row keeps its real status (bot-api
        # never touches an already-'registered' row on failure).
        reason = (f"skipped: animator not freshly registered this run "
                  f"(live status '{result.get('registration_status') or 'unknown'}'); task not run")
        fail_bot_task(task_id, reason)
        log.warning(f"[REG] task {task_id} skipped -> fail-task (never complete a skip): {reason}")
        return
    if result.get("success"):
        complete_bot_task(task_id, result)
    else:
        # Specific stage+reason so the needs_attention card says WHY (bare "Registration failed"
        # left the card blank). Keep "timed out"/"verification timed out" wording only where the
        # result already carries it (a real verification timeout) -- bot-api's cascade keys on
        # that phrase to set verification_timeout. Also mirror it into session_last_error so the
        # row shows the reason (fail-task alone doesn't populate it).
        stage = result.get("stage")
        reason = result.get("reason")
        err = result.get("error")
        if err:
            msg = err
        elif stage and reason:
            msg = f"{stage} stage: {reason}"
        elif stage:
            msg = f"{stage} stage failed"
        else:
            msg = "Registration failed"
        aid = animator.get("id")
        # Only write session_last_error when the stage gave a HUMAN 'error' message. A terse
        # stage+reason code (e.g. "preflight_proxy stage: no_usable_proxy_ip") is NOT better than
        # whatever a stage already wrote via mark_needs_attention (e.g. the preflight's "exit
        # country GB != flag US. Swap to a working US IP"), so never clobber it with the code.
        if aid and err:
            try:
                update_animator_fields(aid, session_last_error=msg)
            except Exception:
                pass
        # Forward the full result dict so the dashboard sees result.stage/state/final_state (the
        # token it keys cards on, e.g. email_already_registered) on this FAILED task, not just the text.
        fail_bot_task(task_id, msg, result=result)


def handle_session_bot_task(task_id, task, animator, animator_id):
    """Compatibility quarantine for login/session/club work.

    The registration worker never reaches this function because WORKER_MODE
    filters session actions before a task is claimed. Keeping the code here
    avoids breaking the existing login/session entrypoints while making the
    registration path above the primary path.
    """
    action = task.get("action")

    if action == "login_animator":
        current_status = animator.get("registration_status", "")
        if current_status != REGISTRATION_STATUS_REGISTERED:
            fail_bot_task(task_id, f"Animator must be registered before login (current status: {current_status or 'unknown'})")
            return
        update_login_status(animator_id, "logging_in", task_id=task_id)
        result = perform_login_v2(animator)
        if result.get("success"):
            update_login_status(animator_id, "logged_in", task_id=task_id)
            post_join_result = maybe_join_club_after_login(animator, task, task_id=task_id)
            if post_join_result.get("attempted") and not post_join_result.get("joined"):
                fail_bot_task(task_id, post_join_result.get("club_join_error", "Join club failed"))
                return
            complete_bot_task(task_id, {
                **result,
                "session_active": True,
                "worker_status": "in_club" if post_join_result.get("joined") else "logged_in",
                "login_status": "logged_in",
                "club_join_attempted": post_join_result.get("attempted", False),
                "club_join_status": post_join_result.get("club_join_status"),
                "club_join_error": post_join_result.get("club_join_error"),
                "club_id": post_join_result.get("club_id"),
                "club_code": post_join_result.get("club_code"),
                "club_name": post_join_result.get("club_name"),
            })
        else:
            update_login_status(animator_id, "login_failed", task_id=task_id)
            fail_bot_task(task_id, result.get("error", "Login failed"))
        return

    if action in ("join_club", "enter_club"):
        update_animator_fields(
            animator_id,
            club_join_status="joining",
            worker_status="joining_club",
            current_bot_task_id=task_id,
            current_task=action,
            session_active=True,
            updated_at=datetime.now(timezone.utc).isoformat(),
            last_seen_at=datetime.now(timezone.utc).isoformat(),
        )
        result = perform_club_access(animator, task)
        if result.get("success"):
            update_animator_for_club_access_success(animator_id, result, task_id=task_id, current_task=action)
            complete_bot_task(task_id, result)
        else:
            update_animator_for_club_access_failure(animator_id, task_id=task_id, current_task=action)
            fail_bot_task(task_id, result.get("error", "Join club failed"))
        return

    if action == "logout_animator":
        result = perform_logout(animator, reason="Logout task triggered", task_id=task_id)
        if result.get("success"):
            complete_bot_task(task_id, result)
        else:
            fail_bot_task(task_id, result.get("error") or "Logout failed")
        return

    fail_bot_task(task_id, f"Unsupported session task action: {action}")


def process_bot_task_item(item):
    task_id = item.get("id")
    if not task_id:
        return

    task_detail = get_bot_task_detail(task_id)
    task = extract_bot_task(task_detail) or item.get("record") or {}
    action = task.get("action")
    animator = extract_animator_from_task(task)
    animator_id = task.get("animator_id") or (animator or {}).get("id")

    if not action:
        log.warning(f"Bot task {task_id}: missing action")
        fail_bot_task(task_id, "Missing task action")
        return
    if not worker_handles_action(action):
        log.info(f"Bot task {task_id}: ignored by WORKER_MODE={WORKER_MODE} ({action})")
        return
    if not animator_id:
        log.warning(f"Bot task {task_id}: missing animator_id")
        fail_bot_task(task_id, "Missing animator_id")
        return
    if animator is None:
        animator = fetch_animator(animator_id)
    if animator is None:
        fail_bot_task(task_id, f"Could not fetch animator {animator_id}")
        return

    claim_result = claim_bot_task(task_id)
    if not claim_result.get("success"):
        log.warning(f"Bot task {task_id}: claim failed ({claim_result.get('error')})")
        return
    update_bot_task_status(task_id, "running")

    if action == REGISTRATION_ACTION:
        handle_registration_bot_task(task_id, task, animator)
        return
    if action in SESSION_ACTIONS:
        handle_session_bot_task(task_id, task, animator, animator_id)
        return

    fail_bot_task(task_id, f"Unsupported bot task action: {action}")


def task_poll_fallback(known_ids):
    while True:
        try:
            queued = 0
            result = pending_bot_tasks()
            tasks = result.get("tasks", []) if result.get("success") else []
            for task in tasks:
                if enqueue_bot_task_record(task, known_ids):
                    queued += 1
            # When there are no bot_tasks to run, ALSO sweep pending-registration
            # animators. Realtime inserts don't reach the worker (RLS hides rows from
            # the anon-key subscriber), so this poll is how a newly created pending
            # animator actually gets picked up. bot-api `pending` runs server-side and
            # returns them with the anon key. enqueue_animator_record still applies the
            # per-animator pending-status + dedup checks. Previously this only ran when
            # pending_bot_tasks FAILED, so a success-but-empty queue never swept and new
            # animators sat untriggered.
            if not tasks and worker_handles_registration():
                legacy = api_get("pending")
                if legacy.get("success"):
                    for animator in legacy.get("tasks", []):
                        if enqueue_animator_record(animator, known_ids):
                            queued += 1
            if queued:
                log.info(f"Ã°Å¸â€â€ž Poll: {queued} NEW pending task(s)")
        except Exception as e:
            log.warning(f"Poll error: {e}")
        time.sleep(POLL_INTERVAL)


def realtime_listener_v2(known_ids, started_at):
    import websockets.sync.client as ws_client

    ws_url = SUPABASE_URL.replace("https://", "wss://").replace("http://", "ws://")
    realtime_url = f"{ws_url}/realtime/v1/websocket?apikey={SUPABASE_KEY}&vsn=1.0.0"

    while True:
        try:
            log.info("Ã°Å¸â€Å’ Connecting to Realtime websocket...")
            with ws_client.connect(realtime_url, additional_headers={"apikey": SUPABASE_KEY}) as ws:
                ws.send(json.dumps({
                    "topic": "realtime:public:bot_tasks",
                    "event": "phx_join",
                    "payload": {"config": {
                        "broadcast": {"self": False},
                        "presence": {"key": ""},
                        "postgres_changes": [
                            {"event": "*", "schema": "public", "table": "bot_tasks"},
                            {"event": "*", "schema": "public", "table": "animators"},
                        ],
                    }},
                    "ref": "1",
                }))
                log.info("Ã¢Å“â€¦ Realtime connected Ã¢â‚¬â€ listening for new work")

                def hb():
                    while True:
                        try:
                            ws.send(json.dumps({"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref": None}))
                        except Exception:
                            break
                        time.sleep(REALTIME_HEARTBEAT_INTERVAL)

                threading.Thread(target=hb, daemon=True).start()

                while True:
                    raw = ws.recv()
                    msg = json.loads(raw)
                    if msg.get("event") != "postgres_changes":
                        continue
                    payload = msg.get("payload", {})
                    record = payload.get("data", {}).get("record", {})
                    if payload.get("data", {}).get("type") not in ("INSERT", "UPDATE"):
                        continue
                    created_at = parse_timestamp(record.get("created_at"))
                    if created_at and created_at <= started_at:
                        continue
                    if record.get("action") and is_pending_bot_task_status(record.get("status", "")):
                        if enqueue_bot_task_record(record, known_ids):
                            log.info(f"Ã¢Å¡Â¡ Realtime: queued bot task {record.get('action')} ({record.get('id')})")
                        continue
                    if record.get("id") and is_pending_status(record.get("registration_status", "")):
                        if enqueue_animator_record(record, known_ids):
                            log.info(f"Ã¢Å¡Â¡ Realtime: queued pending animator {record.get('name', record.get('id'))}")
        except Exception as e:
            log.warning(f"Realtime disconnected: {e}. Reconnecting in {REALTIME_RECONNECT_DELAY:.0f}s...")
            time.sleep(REALTIME_RECONNECT_DELAY)


def add_diagnostic_file_logger():
    diag_dir = os.path.join(SCRIPT_DIR, "diagnostics")
    os.makedirs(diag_dir, exist_ok=True)
    path = os.path.join(diag_dir, f"proxy_diagnostic_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    handler = logging.FileHandler(path, mode="w", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
    log.addHandler(handler)
    log.info(f"[DIAG] log_file={path}")
    return path


def load_diagnostic_animator(animator_id=None):
    """Return (animator, load_source). When ACTIVE_PROXY_PROVIDER is set, prefer
    a candidate whose proxy matches it so a stale record (e.g. an old Bright Data
    task) is not selected over the current provider's proxy."""
    animator_id = animator_id or os.getenv("DIAGNOSE_ANIMATOR_ID")
    if animator_id:
        animator = fetch_animator(animator_id)
        if animator:
            return animator, "explicit_id"
        raise RuntimeError(f"Could not load animator/task id {animator_id}")

    # Collect every candidate (animator, source) that carries a proxy, so we can
    # prefer the active provider instead of taking the first one blindly.
    candidates = []

    def consider(animator, source, task_id=None):
        if animator and get_proxy_server(animator):
            candidates.append((animator, source, task_id))
            return True
        return False

    result = pending_bot_tasks()
    if result.get("success"):
        for task in result.get("tasks", []):
            if task.get("action") and not worker_handles_action(task.get("action")):
                continue
            animator = extract_animator_from_task(task)
            if not consider(animator, "task_payload", task.get("id")):
                detail = get_bot_task_detail(task.get("id")) if task.get("id") else {}
                detail_task = extract_bot_task(detail) or detail
                consider(extract_animator_from_task(detail_task), "task_payload", task.get("id"))

    legacy = api_get("pending", retries=1, timeout=PENDING_TASKS_TIMEOUT)
    if legacy.get("success"):
        for animator in legacy.get("tasks", []):
            consider(animator, "legacy_fallback")

    if not candidates:
        raise RuntimeError("No pending animator/task with a proxy was found. Set DIAGNOSE_ANIMATOR_ID to test a specific record.")

    if ACTIVE_PROXY_PROVIDER:
        for animator, source, task_id in candidates:
            if proxy_provider_of(get_proxy_server(animator)) == ACTIVE_PROXY_PROVIDER:
                log.info(f"[DIAG] selected_proxy_task={task_id} animator={animator.get('id')} source={source} (matches ACTIVE_PROXY_PROVIDER)")
                return animator, source
        log.warning(
            f"[DIAG] no pending task matches ACTIVE_PROXY_PROVIDER={ACTIVE_PROXY_PROVIDER}; "
            f"loading first available so the stale-provider guard can report it"
        )

    animator, source, task_id = candidates[0]
    log.info(f"[DIAG] selected_proxy_task={task_id} animator={animator.get('id')} source={source}")
    return animator, source


def run_proxy_diagnostic(animator_id=None):
    log_path = add_diagnostic_file_logger()
    stage = "startup"
    try:
        enable_windows_dpi_awareness()
        ensure_windows_admin()
        log.info("[DIAG] mode=proxy")

        stage = "load_animator"
        animator, load_source = load_diagnostic_animator(animator_id)
        expected_country, country_field = get_proxy_country_code(animator)
        log.info(
            f"[DIAG] animator_id={animator.get('id')} name={animator.get('name')} "
            f"proxy_country_code={expected_country} preferred_flag_code={animator.get('preferred_flag_code')}"
        )

        # --- Stage 0: proxy source + provider guard (before anything else) ---
        stage = "proxy_source"
        raw_proxy = get_proxy_server(animator)
        source_info = describe_proxy_source(animator, load_source, raw_proxy)
        provider = source_info["provider"]
        check_proxy_consistency(animator, raw_proxy, load_source)
        # Refuse to test a proxy whose provider does not match the configured
        # active provider -- that is a stale record, not the current proxy.
        if ACTIVE_PROXY_PROVIDER and provider != "unknown" and provider != ACTIVE_PROXY_PROVIDER:
            log.warning(
                f"   Loaded {provider} proxy but ACTIVE_PROXY_PROVIDER={ACTIVE_PROXY_PROVIDER}; "
                "this is a stale proxy record. Not testing it and not launching ClubGG."
            )
            log.info("[PREFLIGHT] passed=False reason=stale_proxy_provider")
            return {
                "success": False,
                "log_file": log_path,
                "reason": "stale_proxy_provider",
                "loaded_provider": provider,
                "active_provider": ACTIVE_PROXY_PROVIDER,
            }

        # --- Stage 1: parse + upstream credential test (before any launch) ---
        stage = "proxy_parse"
        log_proxy_parse_diagnostics(raw_proxy)

        stage = "upstream_proxy_test"
        direct_geo = proxy_direct_test(animator)
        upstream_ok = bool(direct_geo.get("ok"))
        # Hard stop on an authentication failure: do NOT launch ClubGG on a proxy
        # whose credentials the upstream itself rejects.
        if not upstream_ok and direct_geo.get("auth_error"):
            log.info("[PREFLIGHT] PROXY_UPSTREAM_AUTH_PASSED=False")
            log.info("[PREFLIGHT] passed=False reason=upstream_proxy_authentication_failed")
            return {
                "success": False,
                "log_file": log_path,
                "reason": "upstream_proxy_authentication_failed",
            }
        log.info(f"[PREFLIGHT] PROXY_UPSTREAM_AUTH_PASSED={upstream_ok}")

        # --- Stage 2: local forwarder test (only meaningful if upstream works) ---
        stage = "local_forwarder_test"
        forwarder_ok = False
        forwarder_geo = {}
        if upstream_ok:
            forwarder_geo, _local = verify_local_forwarder(raw_proxy, expected_country=expected_country)
            forwarder_ok = bool(forwarder_geo.get("ok"))
            same_exit = (
                forwarder_ok
                and forwarder_geo.get("ip") == direct_geo.get("ip")
            )
            log.info(
                f"[PREFLIGHT] LOCAL_PROXY_FORWARDER_PASSED={forwarder_ok} "
                f"same_exit_ip_as_upstream={same_exit} "
                f"forwarder_country={forwarder_geo.get('country')}"
            )
        else:
            log.info("[PREFLIGHT] LOCAL_PROXY_FORWARDER_PASSED=skipped (upstream test failed)")

        # --- Stage 3: launch ClubGG and identify the real engine ---
        stage = "launch_clubgg"
        profile_dir = fresh_diagnostic_profile_dir()
        log.info(f"[DIAG] fresh_browser_profile={profile_dir}")
        launched = launch_clubgg_with_cdp(animator, profile_dir_override=profile_dir)
        if not launched:
            log.info("[PREFLIGHT] passed=False reason=clubgg_launch_failed")
            return {"success": False, "log_file": log_path, "error": "clubgg_launch_failed"}

        # Give ClubGG time to spawn its engine + open its first connections, then
        # inspect reality. Do NOT block for 20s on an HTTP port that (on CEF)
        # never opens -- check the TCP listener first.
        stage = "engine_settle"
        time.sleep(8)
        processes = relevant_clubgg_processes()
        log_relevant_processes(processes)

        stage = "engine_detect"
        engine = detect_browser_engine(processes)
        cef_args = inspect_cef_command_lines(processes)

        stage = "cdp_port_check"
        port_state = cdp_port_listening()
        endpoint_responding = False
        if port_state["listening"]:
            _u, version = fetch_cdp_json(CDP_PORT, "/json/version")
            endpoint_responding = bool(version)
        log.info(f"[CEF_CDP] port_listening={port_state['listening']}")
        log.info(f"[CEF_CDP] owning_pid={port_state['pid']}")
        log.info(f"[CEF_CDP] endpoint_responding={endpoint_responding}")

        stage = "network_ownership"
        connections = clubgg_outbound_connections(processes)
        for c in connections:
            log.info(
                f"[NET] process={c['process']} pid={c['pid']} "
                f"remote_host={c['remote_host']} remote_port={c['remote_port']} time={c['creation_time']}"
            )
        if not connections:
            log.info("[NET] no external outbound connections observed yet for the ClubGG process tree")

        # --- Stage 4: prove ClubGG proxy usage from DIRECT evidence only ---
        # Give ClubGG's first connections a moment to reach the forwarder.
        stage = "prove_clubgg_proxy"
        traffic = forwarder_traffic_summary()
        if LAST_WEBVIEW_PROXY_ENDPOINT is not None and traffic["connections"] == 0:
            for _ in range(8):
                time.sleep(1.5)
                traffic = forwarder_traffic_summary()
                if traffic["connections"] > 0:
                    break
        # PROVEN only when ClubGG's own process pushed traffic through the local
        # forwarder. This is NOT inferred from the Python upstream/forwarder tests
        # (those prove Python is proxied, not ClubGG).
        clubgg_proxy_proven = traffic["connections"] > 0
        external_direct = [c for c in connections if c.get("remote_host")]
        log.info(
            f"[PROXY] clubgg_forwarder_connections={traffic['connections']} "
            f"connect_ok={traffic['connect_ok']} targets={traffic['top_targets']}"
        )
        log.info(f"[FINAL] CLUBGG_PROXY_USAGE_PROVEN={clubgg_proxy_proven}")
        if not clubgg_proxy_proven and external_direct:
            log.warning(
                f"[PROXY] ClubGG made {len(external_direct)} direct external connection(s) not seen by the "
                "forwarder -> ClubGG is NOT routing through the assigned proxy"
            )

        # The proxy objective is the goal. CDP/debug-port availability is a
        # separate, intentionally-unused capability on this CEF build (we drive
        # registration via PyAutoGUI), so its absence is NOT a proxy failure.
        cdp_available = port_state["listening"] and endpoint_responding
        if not clubgg_proxy_proven:
            reason = "clubgg_not_proxied"
        elif engine["detected"] == "unknown":
            reason = "engine_unidentified"
        else:
            reason = None
        log.info(
            f"[DIAG] VERDICT proxy_routing={'PROVEN' if clubgg_proxy_proven else 'NOT_PROVEN'} "
            f"cdp_debugging={'available' if cdp_available else 'unavailable (expected on CEF; registration uses PyAutoGUI)'}"
        )

        stage = "screenshot"
        screenshot_path = None
        image = capture_clubgg_window_image()
        if image:
            os.makedirs(DEBUG_SCREENS_DIR, exist_ok=True)
            screenshot_path = os.path.join(DEBUG_SCREENS_DIR, f"proxy_diagnostic_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")
            image.save(screenshot_path)
            log.info(f"[DIAG] screenshot={screenshot_path}")
        else:
            log.info("[DIAG] screenshot=None")

        # Final consolidated checklist.
        final_checks = {
            "PROXY_UPSTREAM_AUTH_PASSED": upstream_ok,
            "LOCAL_PROXY_FORWARDER_PASSED": forwarder_ok,
            "PROXY_COUNTRY_MATCHED": direct_geo.get("country_match"),
            "ENGINE_DETECTED": engine["detected"],
            "CLUBGG_PROCESS_FOUND": bool(clubgg_shell_processes(processes)),
            "CEF_RECEIVED_DEBUG_ARGUMENT": cef_args["remote"],
            "CEF_RECEIVED_PROXY_ARGUMENT": cef_args["proxy"],
            "CDP_PORT_LISTENING": port_state["listening"],
            "CDP_ENDPOINT_RESPONDING": endpoint_responding,
            "CLUBGG_PROXY_USAGE_PROVEN": clubgg_proxy_proven,
        }
        for key, value in final_checks.items():
            log.info(f"[FINAL] {key}={value}")
        log.info(f"[DIAG] complete engine={engine['detected']} proxy_proven={clubgg_proxy_proven} reason={reason or 'ok'} log_file={log_path}")
        if reason:
            log.info(f"[PREFLIGHT] passed=False reason={reason}")
        else:
            log.info("[PREFLIGHT] passed=True reason=clubgg_proxy_routing_proven")

        return {
            "success": clubgg_proxy_proven,
            "log_file": log_path,
            "screenshot": screenshot_path,
            "engine": engine["detected"],
            "reason": reason,
            "clubgg_proxy_usage_proven": clubgg_proxy_proven,
            "cef_args": cef_args,
            "cdp_port_listening": port_state["listening"],
            "upstream_proxy_auth_passed": upstream_ok,
            "local_forwarder_passed": forwarder_ok,
            "final_checks": final_checks,
        }
    except Exception as e:
        log.error(f"[DIAG] exception type={type(e).__name__} stage={stage} message={e}")
        log.error("[DIAG] traceback:\n" + traceback.format_exc())
        return {"success": False, "log_file": log_path, "error": f"{type(e).__name__}: {e}", "stage": stage}


def main_task_worker():
    global BOT_STARTED_AT

    enable_windows_dpi_awareness()
    ensure_windows_admin()

    worker_title = "ClubGG Registration Worker" if WORKER_MODE == "registration" else "ClubGG Task Worker"
    log.info("=" * 60)
    log.info(f"{worker_title} - CDP Edition")
    log.info(f"   API: {API_BASE}")
    log.info(f"   Realtime: {'Enabled' if SUPABASE_URL else 'Disabled'}")
    log.info(f"   ClubGG: {CLUBGG_EXE_PATH}")
    log.info(f"   CDP: http://{CDP_HOST}:{CDP_PORT}")
    log.info(f"   Playwright: {'OK' if PLAYWRIGHT_OK else 'MISSING'}")
    log.info(f"   PyAutoGUI fallback: {'enabled' if PYAUTOGUI_OK and not DISABLE_PYAUTOGUI_FALLBACK else 'disabled'}")
    log.info(f"   Existing pending tasks: {'process' if PROCESS_EXISTING_PENDING else 'ignore'}")
    log.info(f"   Poll: {POLL_INTERVAL}s | Retries: {MAX_RETRIES}")
    log.info(f"   Worker mode: {WORKER_MODE} ({describe_worker_scope()})")
    log.info("=" * 60)

    if not API_BASE or not API_KEY:
        log.error("Ã¢ÂÅ’ Missing API_BASE_URL or API_KEY in .env")
        sys.exit(1)
    if not PLAYWRIGHT_OK:
        log.error("Ã¢ÂÅ’ Playwright is required. Run: pip install playwright && playwright install chromium")
        sys.exit(1)

    known_ids = set()
    started_at = datetime.now(timezone.utc)
    BOT_STARTED_AT = started_at
    try:
        queued = 0
        result = pending_bot_tasks()
        tasks = result.get("tasks", []) if result.get("success") else []
        for task in tasks:
            if enqueue_bot_task_record(task, known_ids):
                queued += 1
        # Also sweep pre-existing pending-registration animators when there are no
        # bot_tasks (same reason as the poll: realtime can't reach the anon-key worker,
        # and a success-but-empty bot_tasks queue previously skipped this, so animators
        # created while the worker was down were never picked up at startup).
        if not tasks and PROCESS_EXISTING_PENDING and worker_handles_registration():
            legacy = api_get("pending")
            if legacy.get("success"):
                for animator in legacy.get("tasks", []):
                    if enqueue_animator_record(animator, known_ids):
                        queued += 1
        log.info(f"Ã°Å¸â€œâ€¹ Queued {queued} pre-existing pending task(s) for processing")
    except Exception:
        pass

    # Fail any verification task orphaned by a previous worker's death (restart) so the
    # dashboard never hangs on a code window no live driver is watching.
    try:
        reconcile_orphaned_verification_tasks()
    except Exception:
        pass

    send_worker_heartbeat(timeout=10)
    log.info("Ã°Å¸â€™â€œ Heartbeat sent")
    threading.Thread(target=worker_heartbeat_loop, daemon=True).start()
    log.info(f"Worker heartbeat loop started ({BOT_HEARTBEAT_INTERVAL:g}s)")

    if SUPABASE_URL:
        threading.Thread(target=realtime_listener_v2, args=(known_ids, started_at), daemon=True).start()
        log.info("Ã¢Å¡Â¡ Realtime listener started")
    threading.Thread(target=task_poll_fallback, args=(known_ids,), daemon=True).start()
    log.info("Ã°Å¸â€â€ž Poll fallback started")

    recently_processed = set()
    while True:
        try:
            try:
                item = task_queue.get(timeout=30)
            except queue.Empty:
                send_worker_heartbeat(timeout=10)
                continue
            if not isinstance(item, dict):
                item = {"kind": "animator", "id": item}
            item_key = make_known_key(item.get("kind", "animator"), item.get("id"))
            if item_key in recently_processed:
                continue
            recently_processed.add(item_key)
            if len(recently_processed) > 500:
                recently_processed = set(list(recently_processed)[-200:])

            if item.get("kind") == "bot_task":
                process_bot_task_item(item)
            elif worker_handles_registration() and os.getenv("ENABLE_LEGACY_ANIMATOR_SWEEP", "0") != "1":
                # Legacy pending-animator intake disabled: registration runs ONLY via
                # claimed register_animator bot_tasks (carrying a task_id so the Change-2
                # verification loop can report result.verification). Running a sign-up here
                # with no task_id races the bot_task path and leaves the task unclaimed.
                log.info(f"[REG] legacy animator intake disabled -> {item.get('id')} must run "
                         f"via a register_animator bot_task (skipping the no-task_id path)")
            else:
                animator = fetch_animator(item.get("id"))
                perform_registration(animator)
            send_worker_heartbeat(timeout=10)
        except KeyboardInterrupt:
            log.info("Ã°Å¸â€˜â€¹ Stopped by user")
            log.info(f"Stats: {stats}")
            break
        except Exception as e:
            log.error(f"Unexpected: {e}")
            log.error(traceback.format_exc())


if __name__ == "__main__":
    main_task_worker()
