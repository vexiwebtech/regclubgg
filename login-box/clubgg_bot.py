"""
ClubGG Registration Bot — CDP (WebView2 Remote Debugging) Edition

Why this rewrite:
  ClubGG is a WebView2 (Chromium) app inside a Win32 shell. It blocks
  synthetic mouse / keyboard input from non-elevated, non-trusted processes
  (PyAutoGUI, Win32 PostMessage, PyWinAuto, UIAutomation — all fail).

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
import atexit
import uuid
import unicodedata
import math
from join_verification import verify_events
from native_capture import NativeCapture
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
import requests
from datetime import datetime, timezone
from urllib.parse import urlparse, unquote, quote
from dotenv import load_dotenv

load_dotenv()

# The Windows proxy is temporarily changed for ClubGG. Dashboard control
# traffic must retain normal TLS verification and must not follow that proxy.
API_HTTP_SESSION = requests.Session()
API_HTTP_SESSION.trust_env = False

# ── Logging ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", mode="a", encoding="utf-8"),
    ],
)
log = logging.getLogger("clubgg-bot")

# ── Config ──────────────────────────────────────────────
API_BASE = os.getenv("API_BASE_URL")
API_KEY = os.getenv("API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("API_KEY")
SUPABASE_REALTIME_KEY = os.getenv("SUPABASE_REALTIME_KEY", SUPABASE_KEY or "")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "5"))
REALTIME_RECONNECT_DELAY = float(os.getenv("REALTIME_RECONNECT_DELAY", "2"))
REALTIME_HEARTBEAT_INTERVAL = float(os.getenv("REALTIME_HEARTBEAT_INTERVAL", "20"))
BOT_HEARTBEAT_INTERVAL = float(os.getenv("BOT_HEARTBEAT_INTERVAL", "10"))
PENDING_TASKS_TIMEOUT = int(os.getenv("PENDING_TASKS_TIMEOUT", "8"))
def detect_clubgg_launcher_path():
    candidates = []
    env_value = os.getenv("CLUBGG_EXE_PATH")
    if env_value:
        if os.path.basename(env_value).lower() == "clubgg.exe":
            candidates.append(os.path.join(os.path.dirname(env_value), "launcher.exe"))
        candidates.append(env_value)
    candidates += [
        r"C:\Program Files\ClubGG\launcher.exe",
        r"C:\Program Files\ClubGG\ClubGG.exe",
        r"C:\Program Files (x86)\ClubGG\ClubGG.exe",
        r"C:\Program Files (x86)\ClubGG\launcher.exe",
        r"C:\ClubGG\ClubGG.exe",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return env_value or r"C:\Program Files\ClubGG\ClubGG.exe"


CLUBGG_EXE_PATH = detect_clubgg_launcher_path()
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
DEFAULT_PASSWORD_PREFIX = os.getenv("DEFAULT_PASSWORD_PREFIX", "Hero")

# CDP (WebView2 remote debugging)
CDP_PORT = int(os.getenv("CDP_PORT", "9222"))
CDP_HOST = os.getenv("CDP_HOST", "127.0.0.1")
CDP_CONNECT_TIMEOUT = int(os.getenv("CDP_CONNECT_TIMEOUT", "45"))
DISABLE_PYAUTOGUI_FALLBACK = os.getenv("DISABLE_PYAUTOGUI_FALLBACK", "0") == "1"
PROCESS_EXISTING_PENDING = os.getenv("PROCESS_EXISTING_PENDING", "1") == "1"
AUTO_JOIN_AFTER_REGISTRATION = os.getenv("AUTO_JOIN_AFTER_REGISTRATION", "1") == "1"
AUTO_JOIN_AFTER_LOGIN = os.getenv("AUTO_JOIN_AFTER_LOGIN", "1") == "1"
AUTO_LOGOUT_AFTER_JOIN = os.getenv("AUTO_LOGOUT_AFTER_JOIN", "0") == "1"
POST_REGISTRATION_FOLLOWUP_WAIT_SECONDS = int(os.getenv("POST_REGISTRATION_FOLLOWUP_WAIT_SECONDS", "60"))
RESET_WEBVIEW_PROFILE_ON_LOGOUT = os.getenv("RESET_WEBVIEW_PROFILE_ON_LOGOUT", "1") == "1"
# Clear any prior saved ClubGG session before a fresh login so the launch lands
# on Sign In instead of auto-resuming a previous account's home screen.
RESET_NATIVE_SESSION_BEFORE_LOGIN = os.getenv("RESET_NATIVE_SESSION_BEFORE_LOGIN", "1") == "1"
# Click login buttons by on-screen image match first (robust to a ClubGG update
# moving them), falling back to the recorded coordinate only if no image matches.
LOGIN_IMAGE_ANCHORED_CLICKS = os.getenv("LOGIN_IMAGE_ANCHORED_CLICKS", "1") == "1"
# Dismiss the post-login promo by matching its "Don't show today." row image
# first (robust to the reflowing web promo and any window size), falling back to
# the recorded coordinate only if the template does not match.
PROMO_IMAGE_ANCHORED = os.getenv("PROMO_IMAGE_ANCHORED", "1") == "1"
ENABLE_IMAP_CODE_POLLING = os.getenv("ENABLE_IMAP_CODE_POLLING", "0") == "1"
USE_DASHBOARD_PROXY = os.getenv("USE_DASHBOARD_PROXY", "1") == "1"
REQUIRE_DASHBOARD_PROXY = os.getenv("REQUIRE_DASHBOARD_PROXY", "0") == "1"
USE_LOCAL_PROXY_FORWARDER = os.getenv("USE_LOCAL_PROXY_FORWARDER", "1") == "1"
USE_MITM = os.getenv("USE_MITM", os.getenv("USE_MITMPROXY", "0")) == "1"
USE_MITMPROXY = USE_MITM
MITMPROXY_HOST = os.getenv("MITMPROXY_HOST", os.getenv("MITM_HOST", "127.0.0.1"))
MITMPROXY_PORT = int(os.getenv("MITMPROXY_PORT", os.getenv("MITM_PORT", "8080")))
_MITM_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
MITM_RESULT_PATH = os.getenv("MITM_RESULT_PATH", os.path.join(_MITM_PROJECT_ROOT, "registration_flow", "mitm_results.json"))
# On by default: the native socket decoder is the deterministic join signal (it
# reads the server's Club_Join_RES off the wire, distinguishing joined vs
# pending-approval vs rejected). It is best-effort — NativeCapture.start() refuses
# on an unsupported build or without admin, and perform_join_club falls back to
# lobby/MITM verification, so enabling it never blocks a join. Set to 0 to disable.
NATIVE_CAPTURE_ENABLED = os.getenv("NATIVE_CAPTURE_ENABLED", "1") == "1"
NATIVE_EVENTS_PATH = os.getenv("NATIVE_EVENTS_PATH", "")
if NATIVE_CAPTURE_ENABLED and not NATIVE_EVENTS_PATH:
    NATIVE_EVENTS_PATH = os.path.join(_MITM_PROJECT_ROOT, "registration_flow", "native_events.jsonl")
JOIN_VERIFICATION_TIMEOUT = float(os.getenv("JOIN_VERIFICATION_TIMEOUT", "15"))
if not math.isfinite(JOIN_VERIFICATION_TIMEOUT) or not 0 <= JOIN_VERIFICATION_TIMEOUT <= 120:
    raise ValueError("JOIN_VERIFICATION_TIMEOUT must be between 0 and 120 seconds")
NATIVE_SUCCESS_CODES = json.loads(os.getenv("NATIVE_SUCCESS_CODES", "[0]"))
if not isinstance(NATIVE_SUCCESS_CODES, list) or any(type(code) not in (str, int) for code in NATIVE_SUCCESS_CODES):
    raise ValueError("NATIVE_SUCCESS_CODES must be a JSON list of validated server success codes")
MITM_ADDON_PATH = os.getenv("MITM_ADDON_PATH", os.path.join(_MITM_PROJECT_ROOT, "registration_flow", "mitm_result_addon.py"))
MITM_CONF_DIR = os.getenv("MITM_CONF_DIR", os.path.expanduser("~/.mitmproxy"))
MANUAL_CODE_ENTRY = os.getenv("MANUAL_CODE_ENTRY", "0") == "1"
VERIFICATION_CODE_TIMEOUT_SECONDS = int(os.getenv("VERIFICATION_CODE_TIMEOUT_SECONDS", "60"))
CLICK_DONT_SHOW_AGAIN = os.getenv("CLICK_DONT_SHOW_AGAIN", "1") == "1"
CLICK_ME_AFTER_REGISTRATION = os.getenv("CLICK_ME_AFTER_REGISTRATION", "1") == "1"
CLICK_PROFILE_AFTER_ME = os.getenv("CLICK_PROFILE_AFTER_ME", "1") == "1"
SCRAPE_PLAYER_ID_AFTER_REGISTRATION = os.getenv("SCRAPE_PLAYER_ID_AFTER_REGISTRATION", "1") == "1"
PLAYER_ID_OCR_DEBUG = os.getenv("PLAYER_ID_OCR_DEBUG", "1") == "1"
PYAUTO_AFTER_JOIN_DELAY = float(os.getenv("PYAUTO_AFTER_JOIN_DELAY", "5"))
PYAUTO_AFTER_EMAIL_CLICK_DELAY = float(os.getenv("PYAUTO_AFTER_EMAIL_CLICK_DELAY", "5"))
PYAUTO_AFTER_EMAIL_PASTE_DELAY = float(os.getenv("PYAUTO_AFTER_EMAIL_PASTE_DELAY", "5"))
PYAUTO_AFTER_NEXT_DELAY = float(os.getenv("PYAUTO_AFTER_NEXT_DELAY", "5"))
PYAUTO_AFTER_MANUAL_CODE_DELAY = float(os.getenv("PYAUTO_AFTER_MANUAL_CODE_DELAY", "5"))
PYAUTO_AFTER_LOGIN_SIGNIN_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_SIGNIN_DELAY", "5"))
PYAUTO_AFTER_LOGIN_EMAIL_PASTE_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_EMAIL_PASTE_DELAY", "5"))
PYAUTO_AFTER_LOGIN_PASSWORD_PASTE_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_PASSWORD_PASTE_DELAY", "5"))
PYAUTO_AFTER_LOGIN_SUBMIT_DELAY = float(os.getenv("PYAUTO_AFTER_LOGIN_SUBMIT_DELAY", "5"))
PYAUTO_AFTER_CLUB_STEP_DELAY = float(os.getenv("PYAUTO_AFTER_CLUB_STEP_DELAY", "5"))
PYAUTO_AFTER_CLUB_FINAL_DELAY = float(os.getenv("PYAUTO_AFTER_CLUB_FINAL_DELAY", "5"))
PLAYER_ID_SCRAPE_DELAY = float(os.getenv("PLAYER_ID_SCRAPE_DELAY", "3"))
POST_REGISTRATION_HOLD_SECONDS = int(os.getenv("POST_REGISTRATION_HOLD_SECONDS", "60"))
PYAUTO_TEXT_METHOD = os.getenv("PYAUTO_TEXT_METHOD", "paste").lower()
PYAUTO_TYPE_INTERVAL = float(os.getenv("PYAUTO_TYPE_INTERVAL", "0.12"))

ELEVATION_MARKER_ARG = "--clubgg-admin-relaunch"

HEADERS = {
    "Content-Type": "application/json",
    "apikey": API_KEY,
    "Connection": "close",
}

# Stable per-process identity. The dashboard records claimed_by from the worker_id
# sent on claim-task and refuses complete/fail-task from a different worker_id
# (409 not_task_owner), so claim and complete/fail MUST send this same value.
WORKER_ID = os.getenv("WORKER_ID") or f"{socket.gethostname()}:{os.getpid()}"

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCREENSHOTS_DIR = os.path.join(SCRIPT_DIR, "screenshots")
LOGIN_SCREENSHOTS_DIR = os.path.join(SCREENSHOTS_DIR, "login")
CLUB_SCREENSHOTS_DIR = os.path.join(SCREENSHOTS_DIR, "club")
COORDINATES_FILE = os.path.join(SCRIPT_DIR, "coordinates.json")
USE_COORDINATES = os.getenv("USE_COORDINATES", "1") == "1"
LOGIN_EMAIL_NEXT_RETRIES = int(os.getenv("LOGIN_EMAIL_NEXT_RETRIES", "3"))
WORKER_MODE = os.getenv("WORKER_MODE", "all").strip().lower()
VALID_WORKER_MODES = {"all", "registration", "session"}

task_queue = queue.Queue()
stats = {"started": datetime.now().isoformat(), "registered": 0, "failed": 0, "total_attempts": 0}
PENDING_STATUSES = ("pending_email", "pending_verification")
BOT_TASK_PENDING_STATUSES = ("queued",)
STATE_LOCK = threading.Lock()
BOT_STARTED_AT = None
LOCAL_PROXY_SERVERS = []

if WORKER_MODE not in VALID_WORKER_MODES:
    log.warning(f"Unknown WORKER_MODE '{WORKER_MODE}'; defaulting to 'all'")
    WORKER_MODE = "all"

# Optional PyAutoGUI fallback
try:
    import pyautogui
    pyautogui.PAUSE = 0.4
    pyautogui.FAILSAFE = True
    PYAUTOGUI_OK = True
except Exception:
    PYAUTOGUI_OK = False
    log.warning("pyautogui unavailable — coordinate fallback disabled")

# Playwright (CDP)
try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    PLAYWRIGHT_OK = True
except Exception:
    PLAYWRIGHT_OK = False
    log.error("playwright not installed. Run: pip install playwright && playwright install chromium")


# ── Windows admin elevation ─────────────────────────────
def enable_windows_dpi_awareness():
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        log.info("✅ Windows DPI awareness enabled")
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
        log.info("✅ Bot running as Administrator")
        return
    if relaunched:
        log.error("❌ Admin relaunch marker present, but Windows did not confirm Administrator rights")
        log.error("   Start the terminal as Administrator or accept the UAC prompt, then rerun the bot")
        sys.exit(1)
    log.warning("⚠️ Restarting as Administrator...")
    try:
        import ctypes
        script_path = os.path.abspath(sys.argv[0])
        python_exe = sys.executable
        passthrough = [a for a in sys.argv[1:] if a != ELEVATION_MARKER_ARG]
        cmd = subprocess.list2cmdline([python_exe, script_path, *passthrough, ELEVATION_MARKER_ARG])
        params = '/k cd /d "{}" && set "CLUBGG_BOT_ELEVATED=1" && {}'.format(SCRIPT_DIR, cmd)
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", params, SCRIPT_DIR, 1)
        if ret <= 32:
            log.error("❌ Elevation cancelled. Run terminal as Administrator and retry.")
            sys.exit(1)
        log.info("🔄 Elevated bot launched in new admin terminal. Closing this window.")
        sys.exit(0)
    except Exception as e:
        log.error(f"❌ Elevation error: {e}")
        sys.exit(1)


# ── API helpers ─────────────────────────────────────────
def api_get(action, params=None, retries=3, timeout=30):
    query = {"action": action}
    if params:
        query.update(params)
    for attempt in range(retries):
        try:
            r = API_HTTP_SESSION.get(API_BASE, params=query, headers=HEADERS, timeout=timeout)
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
            r = API_HTTP_SESSION.post(url, json=data, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            response = getattr(e, "response", None)
            status = getattr(response, "status_code", None)
            # 4xx are deterministic answers, not transient faults. A 409 means
            # another worker owns the task or it is already finished; retrying
            # cannot change that. Surface the status and server error code so
            # callers (claim/complete/fail) can drop the task instead of looping.
            if isinstance(status, int) and 400 <= status < 500:
                body = {}
                try:
                    body = response.json()
                except Exception:
                    body = {}
                if not isinstance(body, dict):
                    body = {}
                if warn:
                    log.warning(f"API POST {action}: HTTP {status} {str(body)[:300]}")
                return {**body, "success": False, "status_code": status,
                        "error": body.get("error") or f"HTTP {status}"}
            if warn:
                detail = ""
                if response is not None:
                    try:
                        detail = f" | response={response.text[:500]}"
                    except Exception:
                        detail = ""
                log.warning(f"API POST {action} attempt {attempt+1}/{retries}: {e}{detail}")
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


def update_animator_fields(animator_id, **fields):
    payload = {"animator_id": animator_id}
    payload.update({k: v for k, v in fields.items() if v is not None})
    return api_post("update-status", payload, retries=2, timeout=10)


def update_login_status(animator_id, status, task_id=None):
    worker_status = {
        "logging_in": "logging_in",
        "logged_in": "logged_in",
        "login_failed": "failed",
        "logged_out": "idle",
        "unconfirmed": "failed",
    }.get(status)
    session_active = True if status == "logged_in" else False if status in ("logging_in", "login_failed", "logged_out", "unconfirmed") else None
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


def mark_animator_blocked(animator_id, task_id=None):
    now = datetime.now(timezone.utc).isoformat()
    common = {
        "session_active": False,
        "current_task": "login_animator",
        "updated_at": now,
        "last_seen_at": now,
    }
    if task_id:
        common["current_bot_task_id"] = task_id

    attempts = (
        {"login_status": "login_failed", "worker_status": "failed", "registration_status": "failed", **common},
        {"login_status": "login_failed", "worker_status": "failed", **common},
        {"worker_status": "failed", **common},
        {"registration_status": "failed", **common},
    )
    last_response = None
    for fields in attempts:
        last_response = update_animator_fields(animator_id, **fields)
        if last_response.get("success"):
            return last_response
    return last_response or {"success": False, "error": "Could not mark animator blocked"}


def mark_verification_timeout(animator, timeout_seconds=None):
    animator_id = (animator or {}).get("id")
    if not animator_id:
        return
    timeout_seconds = timeout_seconds or VERIFICATION_CODE_TIMEOUT_SECONDS
    update_registration_status(animator_id, "verification_timeout")
    update_animator_fields(
        animator_id,
        worker_status="idle",
        session_active=False,
        current_task="verification_timeout",
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )
    log.warning(f"{animator.get('name', animator_id)}: verification timed out after {timeout_seconds}s")


def is_pending_bot_task_status(status):
    return status in BOT_TASK_PENDING_STATUSES


def worker_handles_registration():
    return WORKER_MODE in ("all", "registration")


def worker_handles_sessions():
    return WORKER_MODE in ("all", "session")


def worker_handles_action(action):
    if action == "register_animator":
        return worker_handles_registration()
    if action in ("login_animator", "join_club", "enter_club", "logout_animator"):
        return worker_handles_sessions()
    return WORKER_MODE == "all"


def describe_worker_scope():
    if WORKER_MODE == "registration":
        return "registration tasks only"
    if WORKER_MODE == "session":
        return "session tasks only"
    return "all task types"


def build_worker_heartbeat_payload():
    return {
        "worker_id": WORKER_ID,
        "worker_mode": WORKER_MODE,
        "worker_scope": describe_worker_scope(),
        "handles_registration": worker_handles_registration(),
        "handles_sessions": worker_handles_sessions(),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "started_at": BOT_STARTED_AT.isoformat() if BOT_STARTED_AT else None,
    }


def send_worker_heartbeat(timeout=10):
    return api_post("heartbeat", build_worker_heartbeat_payload(), timeout=timeout)


def worker_heartbeat_loop():
    while True:
        time.sleep(BOT_HEARTBEAT_INTERVAL)
        try:
            send_worker_heartbeat(timeout=10)
        except Exception as e:
            log.warning(f"Background worker heartbeat error: {e}")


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
    return api_get("pending-tasks", retries=1, timeout=PENDING_TASKS_TIMEOUT)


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
    last = {"success": False, "error": "Could not claim bot task"}
    for action, data in (
        ("claim-task", {"task_id": task_id, "worker_id": WORKER_ID}),
        ("claim-task", {"id": task_id, "worker_id": WORKER_ID}),
        ("update-task", {"task_id": task_id, "status": "claimed", "worker_id": WORKER_ID}),
        ("update-task", {"id": task_id, "status": "claimed", "worker_id": WORKER_ID}),
    ):
        result = api_post(action, data, retries=2, timeout=10, warn=False)
        if result.get("success"):
            return result
        last = result
        # Another worker owns it or it is already finished: definitive, stop trying.
        if result.get("status_code") == 409:
            log.info(f"Bot task {task_id}: claim rejected ({result.get('error')}); not ours - dropping")
            return result
    return last


def update_bot_task_status(task_id, status, error_message=None, result=None):
    payload = {"status": status, "worker_id": WORKER_ID}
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
        if response.get("status_code") == 409:
            log.info(f"Bot task {task_id}: update rejected ({response.get('error')}); not ours - dropping")
            return response
    return {"success": False, "error": "Could not update bot task status"}


def complete_bot_task(task_id, result=None):
    log.info(f"Bot task {task_id}: completed")
    for action, data in (
        ("complete-task", {"task_id": task_id, "result": result or {}, "worker_id": WORKER_ID}),
        ("complete-task", {"id": task_id, "result": result or {}, "worker_id": WORKER_ID}),
    ):
        response = api_post(action, data, retries=2, timeout=10, warn=False)
        if response.get("success"):
            return response
        # Already finished or owned by another worker: never override that state.
        if response.get("status_code") == 409:
            log.warning(f"Bot task {task_id}: complete rejected ({response.get('error')}); leaving as-is")
            return response
    return update_bot_task_status(task_id, "completed", result=result or {})


def fail_bot_task(task_id, error_message, result=None):
    log.error(f"Bot task {task_id}: failed - {error_message}")
    for action, data in (
        ("fail-task", {"task_id": task_id, "error_message": error_message, "result": result or {}, "worker_id": WORKER_ID}),
        ("fail-task", {"id": task_id, "error_message": error_message, "result": result or {}, "worker_id": WORKER_ID}),
    ):
        response = api_post(action, data, retries=2, timeout=10, warn=False)
        if response.get("success"):
            return response
        # Do not flip a task we no longer own (or that already finished) to failed.
        if response.get("status_code") == 409:
            log.warning(f"Bot task {task_id}: fail rejected ({response.get('error')}); leaving as-is")
            return response
    return update_bot_task_status(task_id, "failed", error_message=error_message, result=result or {})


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
    normalized_target = {}
    for source in (payload, task):
        value = source.get("club_target") if isinstance(source, dict) else None
        if isinstance(value, dict):
            normalized_target = value
            break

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

    def first_value_from_sources(sources, *keys):
        for source in sources:
            if not isinstance(source, dict):
                continue
            for key in keys:
                value = source.get(key)
                if value is not None and str(value).strip():
                    return value
        return None

    def first_value(*keys):
        return first_value_from_sources((task, payload, club), *keys)

    def digits_only(value):
        if value is None:
            return None
        digits = re.sub(r"\D", "", str(value))
        return digits or None

    explicit_sources = (task, payload)
    normalized_sources = (normalized_target,)
    saved_sources = (club,)

    normalized_club_code = first_value_from_sources(normalized_sources, "club_code")
    normalized_club_id = first_value_from_sources(normalized_sources, "club_id")
    normalized_ref_id = first_value_from_sources(normalized_sources, "ref_id")
    normalized_invite_code = first_value_from_sources(normalized_sources, "invite_code")
    normalized_source = first_value_from_sources(normalized_sources, "source", "club_target_source")

    legacy_club_code = first_value_from_sources(
        explicit_sources,
        "club_code",
        "manual_club_code",
        "target_club_code",
        "override_club_code",
        "start_club_code",
        "club_number",
        "clubCode",
        "club_code_input",
    )
    legacy_manual_club_id = first_value_from_sources(
        explicit_sources,
        "manual_club_id",
        "target_club_id",
        "override_club_id",
        "start_club_id",
        "club_id_input",
    )
    legacy_ref_id = first_value_from_sources(
        explicit_sources,
        "ref_id",
        "manual_ref_id",
        "manual_ref_code",
        "target_ref_id",
        "target_ref_code",
        "override_ref_id",
        "override_ref_code",
        "start_ref_id",
        "start_ref_code",
        "ref_id",
        "ref_code",
        "reference_id",
        "reference_code",
        "referral_id",
        "referral_code",
    )
    legacy_invite_code = first_value_from_sources(
        explicit_sources,
        "invite_code",
        "invite_id",
        "manual_invite_code",
        "target_invite_code",
        "override_invite_code",
        "reference_code",
        "ref_code",
    )
    manual_club_override = flag_is_truthy(first_value_from_sources(
        explicit_sources,
        "manual_club_override",
        "club_override",
        "override_club",
        "use_manual_club",
    ))
    club_target_source = normalized_source or first_value_from_sources(explicit_sources, "club_target_source", "target_source")

    saved_club_code = first_value_from_sources(saved_sources, "club_code", "code")
    dashboard_club_id = first_value_from_sources(explicit_sources, "club_id", "dashboard_club_id") or normalized_club_id
    dashboard_club_record_id = first_value_from_sources(saved_sources, "id", "club_id", "dashboard_club_id")
    club_name = (
        first_value_from_sources(normalized_sources, "club_name", "name")
        or
        first_value_from_sources(explicit_sources, "club_name", "name")
        or first_value_from_sources(saved_sources, "club_name", "name")
    )

    explicit_club_id = normalized_club_code or legacy_club_code or legacy_manual_club_id
    explicit_ref_id = normalized_ref_id or legacy_ref_id
    explicit_invite_code = normalized_invite_code or legacy_invite_code

    club_code = explicit_club_id or saved_club_code
    club_id = explicit_club_id or saved_club_code or normalized_club_id or first_value_from_sources(explicit_sources, "club_id")
    ref_id = explicit_ref_id or first_value_from_sources(saved_sources, "ref_id", "reference_id", "referral_id")
    invite_code = explicit_invite_code or first_value_from_sources(saved_sources, "invite_code", "invite_id", "referral_code", "reference_code", "ref_code")

    if explicit_club_id:
        manual_club_override = True
        club_target_source = club_target_source or "manual_start_override"
    else:
        club_target_source = club_target_source or "saved_club"

    club_code = digits_only(club_code)
    club_id = digits_only(club_id)
    ref_id = digits_only(ref_id)
    invite_code = digits_only(invite_code)

    if not club_code:
        log.warning("saved club payload missing explicit club_code")
        return None

    return {
        "dashboard_club_id": dashboard_club_id,
        "dashboard_club_record_id": dashboard_club_record_id,
        "club_code": club_code,
        "club_id": club_id or club_code,
        "club_name": club_name,
        "manual_club_id": digits_only(explicit_club_id),
        "ref_id": ref_id,
        "invite_code": invite_code,
        "manual_club_override": manual_club_override,
        "club_target_source": club_target_source,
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
    target = extract_join_club_target(task)
    if target and target.get("manual_club_override") and target.get("manual_club_id"):
        return True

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


def is_loginable_status(status):
    status = str(status or "").strip().lower()
    return status in {"registered", "club_joined", "joined"}


def build_realtime_url():
    ws_url = SUPABASE_URL.replace("https://", "wss://").replace("http://", "ws://")
    api_key = quote(SUPABASE_REALTIME_KEY or SUPABASE_KEY or "")
    return f"{ws_url}/realtime/v1/websocket?apikey={api_key}&vsn=1.0.0"


def realtime_headers():
    api_key = SUPABASE_REALTIME_KEY or SUPABASE_KEY or ""
    if not api_key:
        return {}
    return {
        "x-api-key": api_key,
        "Authorization": f"Bearer {api_key}",
    }


# ── Realtime listener ───────────────────────────────────
def realtime_listener(known_ids, started_at):
    import websockets.sync.client as ws_client
    realtime_url = build_realtime_url()
    headers = realtime_headers()

    while True:
        try:
            log.info("🔌 Connecting to Realtime websocket...")
            with ws_client.connect(realtime_url, additional_headers=headers) as ws:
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
                log.info("✅ Realtime connected — listening for new animators")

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
                        log.info(f"⚡ Realtime: queued pending animator {record.get('name', aid)}")
                        task_queue.put(aid)
        except Exception as e:
            log.warning(f"Realtime disconnected: {e}. Reconnecting in {REALTIME_RECONNECT_DELAY:.0f}s...")
            time.sleep(REALTIME_RECONNECT_DELAY)


# ── IMAP code retrieval ─────────────────────────────────
CODE_PATTERNS = [
    r'verification\s*code\s*[:\-–]?\s*(\d{4,8})',
    r'your\s*code\s*[:\-–]?\s*(\d{4,8})',
    r'code\s*[:\-–]?\s*(\d{4,8})',
    r'\b(\d{4,6})\b',
]
PLAYER_ID_PATTERNS = (
    r'(?:player\s*id|member\s*id|user\s*id|id)\s*[:#]?\s*([A-Z0-9\-]{4,20})',
    r'\bID[:#\s]+([A-Z0-9\-]{4,20})\b',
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

FINGERPRINT_FIELDS = (
    "device_fingerprint",
    "fingerprint",
    "browser_fingerprint",
    "technical_fingerprint",
    "device_id",
)

NICKNAME_FIELDS = (
    "clubgg_username",
    "clubgg_nickname",
    "ggpass_nickname",
    "nickname",
    "username",
    "display_name",
)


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
    raw = re.sub(r"[^A-Za-z0-9_]", "", str(value or ""))
    if not raw:
        raw = "Player"
    if not raw[0].isalpha():
        raw = f"P{raw}"
    return raw[:15]


def get_dashboard_nickname(animator):
    for field in NICKNAME_FIELDS:
        value = animator.get(field)
        if value:
            return normalize_nickname(value)

    for nested_key in ("basic", "account", "credentials", "ggpass", "clubgg", "registration"):
        nested = parse_jsonish(animator.get(nested_key))
        if not nested:
            continue
        for field in NICKNAME_FIELDS:
            value = nested.get(field)
            if value:
                return normalize_nickname(value)
    return None


def generate_unique_nickname(animator):
    base = get_dashboard_nickname(animator) or normalize_nickname(animator.get("name") or "Player")
    suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=5))
    max_base = max(1, 15 - len(suffix))
    return f"{base[:max_base]}{suffix}"


def get_proxy_server(animator):
    for field in PROXY_FIELDS:
        value = animator.get(field)
        if value:
            return str(value).strip()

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
    return f"{scheme}://{auth}{host}:{port}"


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


def find_free_port(start_port=8080, host="127.0.0.1", max_tries=50):
    """Return the first local TCP port that is not currently bound."""
    candidate = int(start_port)
    for _ in range(max_tries):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((str(host), candidate))
                return candidate
        except OSError:
            candidate += 1
    raise RuntimeError(f"No free local port found starting at {start_port} on {host}")


def get_mitmproxy_server(host=None, port=None):
    host_value = host if host is not None else MITMPROXY_HOST
    port_value = port if port is not None else MITMPROXY_PORT
    if host_value is None or str(host_value).strip() == "":
        host_value = "127.0.0.1"
    if "http://" in str(host_value) or "https://" in str(host_value):
        return str(host_value).rstrip("/")
    return f"http://{host_value}:{port_value}"


def resolve_webview_proxy(animator=None, dashboard_proxy_enabled=None, mitmproxy_enabled=None, mitmproxy_host=None, mitmproxy_port=None):
    if dashboard_proxy_enabled is None:
        dashboard_proxy_enabled = USE_DASHBOARD_PROXY
    if mitmproxy_enabled is None:
        mitmproxy_enabled = USE_MITMPROXY

    if mitmproxy_enabled:
        host_value = mitmproxy_host if mitmproxy_host is not None else MITMPROXY_HOST
        port_value = mitmproxy_port if mitmproxy_port is not None else MITMPROXY_PORT
        if host_value is None or str(host_value).strip() == "":
            host_value = "127.0.0.1"
        if port_value is None:
            port_value = find_free_port(8080, host_value)
        else:
            try:
                port_int = int(port_value)
            except (TypeError, ValueError):
                port_int = None
            if port_int is not None:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                        sock.bind((str(host_value), port_int))
                except OSError:
                    port_value = find_free_port(port_int, host_value)
        return get_mitmproxy_server(host_value, port_value)

    raw_proxy = get_proxy_server(animator or {}) if animator is not None else None
    if raw_proxy and dashboard_proxy_enabled:
        if "://" not in raw_proxy:
            return f"http://{raw_proxy}"
        return raw_proxy
    return None


_mitm_process = None
_mitm_session_started = 0
_native_session_id = uuid.uuid4().hex
_session_animator_id = None
_authenticated_animator_id = None
_authenticated_process_id = None
_session_proxy_key = None
_session_checkpoint_path = os.path.join(SCRIPT_DIR, 'ops', 'authenticated_session.json')
_mitm_listener_port = None


def begin_verification_session():
    global _native_session_id, _mitm_session_started
    _native_session_id = uuid.uuid4().hex
    _mitm_session_started = time.time()
    if NATIVE_EVENTS_PATH:
        session_path = os.path.abspath(NATIVE_EVENTS_PATH) + ".session.json"
        directory = os.path.dirname(session_path)
        os.makedirs(directory, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump({"session_id":_native_session_id, "started_at":_mitm_session_started,
                           "wire_decoder_available":True}, output)
            os.replace(temporary, session_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def stop_mitm_forwarder():
    global _mitm_process
    if sys.platform == "win32":
        from mitm_system_proxy import restore
        restore()
    if _mitm_process is not None and _mitm_process.poll() is None:
        _mitm_process.terminate()
        try:
            _mitm_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _mitm_process.kill()
            _mitm_process.wait(timeout=5)
    _mitm_process = None


atexit.register(stop_mitm_forwarder)


def start_mitm_forwarder(proxy_server=None, listen_host="127.0.0.1", listen_port=8080, addon_path=None, result_path=None):
    """Start mitmdump and optionally route it through an upstream proxy.

    When no upstream proxy is provided, mitmdump runs in regular mode instead of self-looping
    through the browser-facing listener URL.
    """
    global _mitm_process, _mitm_listener_port
    stop_mitm_forwarder()
    upstream_proxy = None
    upstream_auth = None
    if proxy_server:
        try:
            config = parse_proxy_config(proxy_server)
        except (ValueError, TypeError):
            config = None
        if not config or config['scheme'] not in ('http', 'https'):
            return {"success": False, "error": "Dashboard proxy must be a valid HTTP or HTTPS upstream proxy"}
        from proxy_preflight import check_proxy
        readiness = check_proxy(config)
        if not readiness['success']:
            return readiness
        host = config['host']
        if ':' in host:
            host = '[' + host + ']'
        upstream_proxy = f"{config['scheme']}://{host}:{config['port']}"
        if config.get('username'):
            upstream_auth = f"{config['username']}:{config.get('password') or ''}"

    addon = addon_path or MITM_ADDON_PATH
    if not os.path.exists(addon):
        addon = os.path.join(SCRIPT_DIR, "registration_flow", "mitm_result_addon.py")

    result_file = result_path or MITM_RESULT_PATH
    os.makedirs(os.path.dirname(result_file) or ".", exist_ok=True)

    mitmdump = shutil.which("mitmdump") or os.path.join(SCRIPT_DIR, ".venv", "Scripts", "mitmdump.exe")
    if not os.path.exists(mitmdump):
        mitmdump = os.path.join(SCRIPT_DIR, ".venv", "Scripts", "mitmdump.exe")

    listen_host = str(listen_host or "127.0.0.1")
    try:
        listen_port = int(listen_port)
    except (TypeError, ValueError):
        listen_port = MITMPROXY_PORT
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((listen_host, listen_port))
    except OSError:
        listen_port = find_free_port(listen_port, listen_host)
        log.warning(f"   MITM listener port {listen_port} was in use; switched to free port {listen_port}")

    command = [
        mitmdump,
        "--listen-host",
        str(listen_host),
        "--listen-port",
        str(listen_port),
        "--mode",
        f"upstream:{upstream_proxy}" if upstream_proxy else "regular",
        "-s",
        addon,
        "--set",
        f"confdir={MITM_CONF_DIR}",
    ]

    env = os.environ.copy()
    env["MITM_RESULT_PATH"] = str(result_file)
    env["MITM_SESSION_ID"] = _native_session_id
    env.pop("MITM_UPSTREAM_AUTH", None)
    if upstream_auth:
        env["MITM_UPSTREAM_AUTH"] = upstream_auth
    env["MITM_UPSTREAM_PROXY"] = upstream_proxy or "direct"
    env["MITMPROXY_PORT"] = str(listen_port)

    try:
        process = subprocess.Popen(command, cwd=SCRIPT_DIR, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    except Exception as e:
        return {"success": False, "error": str(e), "command": command, "upstream_proxy": upstream_proxy}

    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return {"success": False, "error": "mitmdump exited before becoming ready"}
        try:
            with socket.create_connection((listen_host, listen_port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    else:
        process.terminate()
        process.wait(timeout=5)
        return {"success": False, "error": "mitmdump listener startup timed out"}

    _mitm_process = process
    _mitm_listener_port = listen_port
    if sys.platform == "win32":
        try:
            from mitm_system_proxy import enable
            enable(listen_host, listen_port)
        except Exception:
            stop_mitm_forwarder()
            return {"success": False, "error": "Could not configure Windows system proxy"}
    log.info(f"MITM ready upstream={mask_proxy(upstream_proxy) or 'direct'} listen={listen_host}:{listen_port}")
    return {
        "success": True,
        "command": command,
        "process": process,
        "listen_url": f"http://{listen_host}:{listen_port}",
        "upstream_proxy": upstream_proxy,
        "result_path": str(result_file),
        "addon_path": addon,
        "listen_port": listen_port,
    }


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


def parse_proxy_config(proxy_server):
    proxy = str(proxy_server or "").strip()
    if not proxy:
        return None

    if "://" not in proxy and "@" not in proxy:
        parts = proxy.split(":")
        if len(parts) >= 4 and parts[1].isdigit():
            return {
                "scheme": "http",
                "host": parts[0],
                "port": int(parts[1]),
                "username": parts[2],
                "password": ":".join(parts[3:]),
            }

    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    if not parsed.hostname or not parsed.port:
        return None
    return {
        "scheme": parsed.scheme or "http",
        "host": parsed.hostname,
        "port": parsed.port,
        "username": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
    }


def _proxy_payload_to_mapping(payload):
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
            return parsed if isinstance(parsed, dict) else {"raw": payload}
        except Exception:
            return {"raw": payload}
    return {}


def summarize_proxy_verification(records, kind="login", club_code=None):
    """Infer login/join success from proxy traffic without relying on screenshots.

    Supported record formats are dicts with url/method/status and optional nested
    response payloads, or JSON strings containing those fields.
    """
    if not records:
        return {"success": False, "status": "unknown", "signals": [], "evidence": []}

    if isinstance(records, str):
        try:
            records = [json.loads(records)]
        except Exception:
            records = [{"raw": records}]

    normalized = []
    for raw in records:
        if not isinstance(raw, dict):
            continue
        entry = dict(raw)
        if "request" in entry and isinstance(entry["request"], dict):
            entry["url"] = entry.get("url") or entry["request"].get("url")
            entry["method"] = entry.get("method") or entry["request"].get("method")
        if "response" in entry and isinstance(entry["response"], dict):
            response = entry["response"]
            entry["status_code"] = entry.get("status_code") or response.get("status_code") or response.get("status")
            entry["body"] = response.get("body") or response.get("text") or response.get("content")
        normalized.append(entry)

    evidence = []
    failures = []
    last_outcome = None
    for entry in normalized:
        url = str(entry.get("url") or "").lower()
        relevant = entry.get("payload", {}).get("rule_kind") == kind if isinstance(entry.get("payload"), dict) and entry["payload"].get("rule_kind") else any(word in url for word in (
            ("login", "signin", "auth", "session") if kind == "login"
            else ("join", "club", "membership", "member")
        ))
        if not relevant:
            continue
        try:
            status = int(entry.get("status_code") or entry.get("status") or 0)
        except (TypeError, ValueError):
            continue
        payload = _proxy_payload_to_mapping(entry.get("body") or entry.get("response_body") or entry.get("content") or entry.get("payload") or {})
        if not isinstance(payload, dict):
            continue
        if kind == "join" and club_code:
            target = str(club_code).casefold()
            matches_target = str(payload.get("club_code", "")).casefold() == target or target in url.split("?", 1)[0].split("/")
            if not matches_target:
                continue
        if status >= 400 or payload.get("success") is False or payload.get("authenticated") is False or payload.get("joined") is False:
            failures.append(f"Rejected response on {url}")
            last_outcome = "failed"
            continue
        if not 200 <= status < 300:
            continue
        if kind == "login":
            confirmed = payload.get("authenticated") is True or payload.get("logged_in") is True
        else:
            confirmed = payload.get("joined") is True
            if club_code:
                confirmed = confirmed and (str(payload.get("club_id", "")).lower() == str(club_code).lower() or str(payload.get("club_code", "")).lower() == str(club_code).lower() or str(club_code).lower() in url.split("?", 1)[0].split("/"))
        if confirmed:
            evidence.append({"url": url, "status": status})
            last_outcome = "verified"
    if evidence and last_outcome == "verified":
        return {"success": True, "status": "verified", "signals": ["Explicit confirmation in response"], "evidence": evidence}
    return {"success": False, "status": "failed" if failures else "unknown", "signals": failures, "evidence": []}


def read_proxy_verification(kind="login", club_code=None, since=0):
    if not USE_MITMPROXY:
        return {"success": False, "status": "unknown"}
    try:
        with open(MITM_RESULT_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
        records = data.get("records", []) if isinstance(data, dict) else data
        return summarize_proxy_verification(
            [record for record in records if isinstance(record, dict)
             and record.get("session_id") == _native_session_id
             and (kind != "login" or (isinstance(record.get("payload"), dict) and record["payload"].get("rule_kind") == "login"))
             and type(record.get("captured_at")) in (int, float)
             and math.isfinite(record["captured_at"])
             and max(since, _mitm_session_started) <= record["captured_at"] <= time.time()+5],
            kind=kind, club_code=club_code,
        )
    except (OSError, ValueError, TypeError, AttributeError):
        return {"success": False, "status": "unknown"}


def read_promo_signal(since=0):
    """Deterministic 'post-login promo pop-up is showing' signal.

    The promo is a Wix web page embedded in ClubGG; the MITM addon records a
    {'rule_kind':'promotion','promotion_shown':True,'page':...} entry when that
    page loads (~30s after login). Returns {'shown': bool, 'page': str|None}.
    """
    if not USE_MITMPROXY:
        return {"shown": False, "page": None}
    try:
        with open(MITM_RESULT_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
        records = data.get("records", []) if isinstance(data, dict) else data
        lo = max(since, _mitm_session_started)
        for record in records:
            if not isinstance(record, dict) or record.get("session_id") != _native_session_id:
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("rule_kind") != "promotion":
                continue
            ts = record.get("captured_at")
            if type(ts) in (int, float) and math.isfinite(ts) and lo <= ts <= time.time() + 5:
                return {"shown": True, "page": payload.get("page")}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {"shown": False, "page": None}


def read_login_verification_state(since=0):
    from login_verification import summarize
    try:
        with open(MITM_RESULT_PATH, encoding='utf-8') as handle:
            data = json.load(handle)
        records = data.get('records', []) if isinstance(data, dict) else data
        return summarize(records, _native_session_id, max(since, _mitm_session_started), time.time())
    except (OSError, ValueError, TypeError):
        return {'state': 'unknown'}


def verified_login_result(result=None, timeout=0):
    """Only current-attempt authentication evidence can authorize logged_in."""
    global _authenticated_animator_id, _authenticated_process_id
    evidence = wait_for_proxy_verification("login", since=_mitm_session_started, timeout=timeout)
    if evidence.get("success"):
        _authenticated_animator_id = _session_animator_id
        _authenticated_process_id = clubgg_window_process_id()
        save_authenticated_session()
        return {**(result or {}), "success": True, "verified": True,
                "verification_status": "confirmed", "login_status": "logged_in",
                "session_id": _native_session_id,
                "login_verification": {"source": "mitmproxy", "status": "confirmed",
                                       "evidence": evidence.get("evidence", [])},
                "message": "Login confirmed by current application authentication response"}
    return {"success": False, "verified": False, "verification_status": "unconfirmed",
            "login_status": "unconfirmed", "error_code": "login_unconfirmed",
            "error": "No current application authentication response; login remains unconfirmed",
            "session_id": _native_session_id}


def save_authenticated_session():
    from session_checkpoint import process_birth, save
    birth = process_birth(_authenticated_process_id)
    if not birth or not _authenticated_animator_id or not _session_proxy_key:
        return
    try:
        save(_session_checkpoint_path, {
            'animator_id': _authenticated_animator_id, 'proxy_key': _session_proxy_key,
            'pid': _authenticated_process_id, 'process_birth': birth,
            'session_id': _native_session_id, 'started_at': _mitm_session_started,
            'mitm_pid': getattr(_mitm_process, 'pid', None),
            'mitm_birth': process_birth(getattr(_mitm_process, 'pid', None)),
            'listen_port': _mitm_listener_port,
        })
    except OSError:
        log.warning('Could not save authenticated session ownership checkpoint')


def restore_authenticated_session(animator):
    global _authenticated_animator_id, _authenticated_process_id, _session_animator_id
    global _session_proxy_key, _native_session_id, _mitm_session_started, _mitm_listener_port
    from session_checkpoint import load_matching, process_birth
    pid = clubgg_window_process_id()
    data = load_matching(_session_checkpoint_path, animator.get('id'), proxy_identity(animator), pid)
    if not data:
        return False
    previous = (_native_session_id, _mitm_session_started)
    _native_session_id, _mitm_session_started = data['session_id'], data['started_at']
    if not read_proxy_verification('login').get('success'):
        _native_session_id, _mitm_session_started = previous
        return False
    # Preserve the exact listener inherited by WebView2. Never move it to a
    # different port behind a running account, or silently relaunch ClubGG.
    port = data.get('listen_port')
    try:
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError('Missing original listener')
        original_alive = bool(data.get('mitm_birth') and
                              process_birth(data.get('mitm_pid')) == data['mitm_birth'])
        if original_alive:
            with socket.create_connection((MITMPROXY_HOST, port), timeout=1):
                pass
        else:
            # A clean worker shutdown stops MITM, but leaves the account open.
            # Recreate its route on the same port, retaining session evidence.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((MITMPROXY_HOST, port))
            route = start_mitm_forwarder(
                proxy_server=get_proxy_server(animator), listen_host=MITMPROXY_HOST,
                listen_port=port, addon_path=MITM_ADDON_PATH, result_path=MITM_RESULT_PATH)
            if not route.get('success') or route.get('listen_port') != port:
                if route.get('success'):
                    stop_mitm_forwarder()
                raise ValueError('Could not restore the original proxy listener')
        from mitm_system_proxy import enable
        enable(MITMPROXY_HOST, port)
    except (OSError, ValueError):
        _native_session_id, _mitm_session_started = previous
        log.warning('Saved account matched, but its proxy listener needs a fresh controlled login')
        return False
    _session_animator_id = _authenticated_animator_id = animator['id']
    _authenticated_process_id = pid
    _session_proxy_key = data['proxy_key']
    _mitm_listener_port = port
    if not original_alive:
        save_authenticated_session()
    log.info('Restored verified ownership of the existing ClubGG process; no relaunch')
    return True


def session_belongs_to(animator):
    return bool((animator or {}).get("id") and _authenticated_animator_id == animator["id"]
                and _session_animator_id == animator["id"] and _authenticated_process_id
                and _authenticated_process_id == clubgg_window_process_id()
                and _session_proxy_key == proxy_identity(animator))


def proxy_identity(animator):
    return hashlib.sha256(str(get_proxy_server(animator or {}) or '').encode('utf-8')).hexdigest()


def animator_for_task(animator, task):
    """Apply an explicit task proxy snapshot to the account without mixing credentials."""
    result = dict(animator)
    keys = set(PROXY_FIELDS) | {'proxy_host', 'proxy_ip', 'proxy_port', 'proxy_scheme', 'proxy_type',
                                'proxy_username', 'proxy_user', 'proxy_password', 'proxy_pass'}
    for source in ((task or {}).get('payload'), task):
        if not isinstance(source, dict) or not keys.intersection(source):
            continue
        for key in keys:
            result.pop(key, None)
        result.update({key: source[key] for key in keys if key in source})
    return result


def clubgg_window_process_id():
    try:
        import ctypes
        import pygetwindow as gw
        for window in clubgg_windows():
            if window.width > 100 and window.height > 100:
                pid = ctypes.c_ulong()
                ctypes.windll.user32.GetWindowThreadProcessId(window._hWnd, ctypes.byref(pid))
                return pid.value or None
    except Exception:
        pass
    return None


def wait_for_proxy_verification(kind, club_code=None, since=0, timeout=15):
    deadline = time.monotonic() + (timeout if USE_MITMPROXY else 0)
    while True:
        result = read_proxy_verification(kind, club_code, since)
        if result.get("success") or time.monotonic() >= deadline:
            return result
        time.sleep(0.25)


def wait_for_join_evidence(club_code, since, club_no=None):
    deadline = time.monotonic() + (JOIN_VERIFICATION_TIMEOUT if USE_MITMPROXY or NATIVE_EVENTS_PATH else 0)
    while True:
        native = verify_events(NATIVE_EVENTS_PATH, club_code, _native_session_id,
                               max(since, _mitm_session_started), NATIVE_SUCCESS_CODES, club_no)
        if native["verification_status"] in ("confirmed", "rejected"):
            return native
        proxy = read_proxy_verification("join", club_code=club_code, since=since)
        if proxy.get("success"):
            return {**proxy, "verified": True, "verification_status": "confirmed", "reason": "Matching application API confirmation"}
        if time.monotonic() >= deadline:
            return native
        time.sleep(0.25)


def apply_join_verification(click_result, evidence):
    status = evidence.get("verification_status", "unconfirmed")
    if evidence.get("success") and evidence.get("verified") and status == "confirmed":
        return {**click_result, "success": True, "verified": True,
                "verification_status": status, "club_join_status": "joined",
                "message": evidence.get("reason", "Membership confirmed by server"),
                "join_verification": {"status": status, "evidence": evidence.get("evidence", [])}}
    pending = status == "pending"
    rejected = status == "rejected"
    code = "join_rejected" if rejected else "join_pending_confirmation" if pending else "join_unconfirmed"
    return {"success": False, "verified": False, "verification_status": status,
            "club_join_status": "rejected" if rejected else "pending" if pending else "unconfirmed",
            "error_code": code, "error": evidence.get("reason", "No decoded membership confirmation"),
            "join_verification": {"status": status, "evidence": evidence.get("evidence", [])},
            "clicks_completed": bool(click_result.get("success")), "click_error": click_result.get("error")}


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
                if b" 200 " not in response[:32]:
                    return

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
    log.info(f"   Bright Data authenticated proxy bridged through local proxy: {local_proxy}")
    return local_proxy


def prepare_proxy_for_webview(proxy_server):
    if not proxy_server:
        return None
    if USE_LOCAL_PROXY_FORWARDER:
        return start_local_proxy_forwarder(proxy_server)
    return proxy_server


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
    log.info(f"📧 Waiting for code from {server} ({addr})...")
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
                            log.info(f"✅ Code found: {code}")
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
    log.info("🧑‍💻 Waiting for verification code from dashboard...")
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
                        log.info('Fresh verification code received from dashboard')
                        return code
            except Exception:
                pass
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


# ── ClubGG launch with CDP enabled ──────────────────────
def kill_clubgg():
    global _authenticated_animator_id, _session_animator_id, _authenticated_process_id
    _authenticated_animator_id = None
    _session_animator_id = None
    _authenticated_process_id = None
    try:
        os.unlink(_session_checkpoint_path)
    except FileNotFoundError:
        pass
    if sys.platform == "win32":
        os.system("taskkill /f /im ClubGG.exe /im launcher.exe /im msedgewebview2.exe >nul 2>nul")
        # Vuplex CEF browser helpers have image name "Vuplex WebView.vuplex" (NO .exe) and are not
        # matched above. taskkill ignores a wildcard /im when combined with other /im names, so kill
        # them in a separate call; the PowerShell fallback is an exact process-name match.
        os.system('taskkill /f /im "Vuplex WebView*" >nul 2>nul')
        os.system('powershell -NoProfile -Command "Get-Process \'Vuplex WebView.vuplex\' -ErrorAction SilentlyContinue | Stop-Process -Force" >nul 2>nul')
    else:
        os.system("pkill -f ClubGG 2>/dev/null")
    time.sleep(2)


def wait_for_clubgg_window_closed(timeout=8):
    start = time.time()
    while time.time() - start < timeout:
        if get_clubgg_region() is None:
            return True
        time.sleep(0.5)
    return False


def launch_clubgg_with_cdp(animator=None):
    """Launch the installed launcher; name retained for worker compatibility."""
    global _session_animator_id, _session_proxy_key
    if not os.path.isfile(CLUBGG_EXE_PATH):
        log.error(f"❌ ClubGG not found at: {CLUBGG_EXE_PATH}")
        return False

    log.info("Launching ClubGG from %s", CLUBGG_EXE_PATH)
    raw_proxy = get_proxy_server(animator or {})
    if REQUIRE_DASHBOARD_PROXY and (not raw_proxy or not USE_DASHBOARD_PROXY):
        log.error("Dashboard proxy is required; refusing a direct session")
        return False
    # Close the previous account before creating evidence for the next account.
    kill_clubgg()
    begin_verification_session()
    _session_animator_id = (animator or {}).get("id")
    _session_proxy_key = proxy_identity(animator)
    if USE_MITMPROXY:
        mitm_forwarder = start_mitm_forwarder(
            proxy_server=raw_proxy if USE_DASHBOARD_PROXY else None,
            listen_host=MITMPROXY_HOST,
            listen_port=MITMPROXY_PORT,
            addon_path=MITM_ADDON_PATH,
            result_path=MITM_RESULT_PATH,
        )
        if not mitm_forwarder.get("success"):
            log.error(f"❌ Failed to start mitmdump: {mitm_forwarder.get('error', 'unknown error')}")
            return False
        proxy_server = mitm_forwarder["listen_url"]
        log.info(f"   Using mitmproxy listener: {proxy_server}")
    else:
        proxy_server = raw_proxy if USE_DASHBOARD_PROXY else None
        if raw_proxy and not USE_DASHBOARD_PROXY:
            log.warning("   Dashboard proxy present but disabled by USE_DASHBOARD_PROXY=0")
        if proxy_server:
            log.info(f"   Using dashboard proxy: {mask_proxy(proxy_server)}")
            if "@" in proxy_server:
                log.info("   Proxy has username/password; using local auth forwarder for WebView2")
            proxy_server = prepare_proxy_for_webview(proxy_server)
    profile_dir = get_webview_profile_dir(animator or {})
    if get_device_fingerprint(animator or {}):
        log.info(f"   Using dashboard device fingerprint profile: {os.path.basename(profile_dir)}")
    env = os.environ.copy()
    # Enable Chromium remote debugging inside WebView2
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
        f"--remote-debugging-port={CDP_PORT} "
        f"--remote-allow-origins=* "
        f"--disable-features=msSmartScreenProtection"
        f"{proxy_browser_arg(proxy_server)}"
    )
    # Optional: dedicated user-data-folder so debug session is isolated
    os.makedirs(profile_dir, exist_ok=True)
    env["WEBVIEW2_USER_DATA_FOLDER"] = profile_dir

    try:
        if sys.platform == "win32" and not is_windows_admin():
            import ctypes
            ret = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", CLUBGG_EXE_PATH, None, os.path.dirname(CLUBGG_EXE_PATH), 1)
            if ret <= 32:
                log.error("❌ ClubGG launch elevation cancelled")
                return False
        else:
            subprocess.Popen([CLUBGG_EXE_PATH], env=env, cwd=os.path.dirname(CLUBGG_EXE_PATH))
        log.info("ClubGG launcher started")
        return True
    except Exception as e:
        log.error(f"❌ Launch failed: {e}")
        if USE_MITMPROXY:
            stop_mitm_forwarder()
        return False


def wait_for_cdp_endpoint(timeout=None):
    """Poll http://127.0.0.1:9222/json/version until WebView2 responds."""
    timeout = timeout or CDP_CONNECT_TIMEOUT
    log.info(f"⏳ Waiting up to {timeout}s for CDP endpoint at http://{CDP_HOST}:{CDP_PORT}/json/version")
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = requests.get(f"http://{CDP_HOST}:{CDP_PORT}/json/version", timeout=2)
            if r.status_code == 200:
                data = r.json()
                log.info(f"✅ CDP ready: {data.get('Browser', 'WebView2')}")
                return True
        except Exception:
            pass
        time.sleep(1)
    log.error(f"❌ CDP endpoint did not appear within {timeout}s")
    log.error("   Likely cause: this WebView2 build ignores --remote-debugging-port,")
    log.error("   or another security policy is blocking it. Falling back to PyAutoGUI.")
    return False


# ── CDP-based registration (PRIMARY) ────────────────────
def register_via_cdp(animator):
    """
    Drive ClubGG by attaching to its WebView2 Chromium engine via CDP.
    Clicks DOM elements directly — bypasses synthetic-input blocking.
    """
    if not PLAYWRIGHT_OK:
        return {"success": False, "error": "playwright not installed"}

    email_addr = animator["email"]
    email_pass = animator.get("email_password")
    nickname = generate_unique_nickname(animator)
    password = get_account_password(animator)
    if not password:
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    log.info("=" * 50)
    log.info(f"🎯 CDP registration: {animator['name']} ({email_addr})")
    log.info("   Using dashboard password: ***")
    log.info("=" * 50)

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://{CDP_HOST}:{CDP_PORT}")
            contexts = browser.contexts
            if not contexts:
                return {"success": False, "error": "No CDP context — ClubGG may not have loaded"}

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

            log.info(f"📄 Connected to page: {page.url}")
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
                            log.info(f"   ✅ Clicked '{text}' via {sel}")
                            return True
                    except Exception:
                        continue
                log.warning(f"   ⚠️ Could not click '{text}' via DOM")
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
                            log.info(f"   ✅ Filled '{placeholder_or_label}' = {shown}")
                            return True
                    except Exception:
                        continue
                # Last-resort: focus first visible empty input and type
                try:
                    inputs = page.locator("input:visible").all()
                    for inp in inputs:
                        if not inp.input_value():
                            inp.fill(value)
                            log.info(f"   ✅ Filled first empty input with '{placeholder_or_label}'")
                            return True
                except Exception:
                    pass
                log.warning(f"   ⚠️ Could not fill '{placeholder_or_label}'")
                return False

            # ── Step 1: Join ──────────────────────────────
            log.info("Step 1/9: Click 'Join'")
            if not (click_text("Join") or click_text("Sign Up") or click_text("Sign up")):
                return {"success": False, "error": "Join button not found in DOM"}
            page.wait_for_timeout(2000)

            # ── Step 2: Email ─────────────────────────────
            log.info(f"Step 2/9: Enter email")
            fill_input("email", email_addr) or fill_input("Email", email_addr)
            page.wait_for_timeout(500)

            # ── Step 3: Next ──────────────────────────────
            log.info("Step 3/9: Click 'Next'")
            click_text("Next")
            page.wait_for_timeout(2000)

            # ── Step 4: Wait for code ─────────────────────
            log.info("Step 4/9: Wait for verification code")
            update_registration_status(animator["id"], "pending_verification")
            code = wait_for_code_any_source(animator["id"], email_addr, email_pass, timeout=VERIFICATION_CODE_TIMEOUT_SECONDS)
            if not code:
                mark_verification_timeout(animator, VERIFICATION_CODE_TIMEOUT_SECONDS)
                return {
                    "success": False,
                    "error": f"No verification code received within {VERIFICATION_CODE_TIMEOUT_SECONDS}s",
                    "error_code": "verification_timeout",
                }

            # ── Step 5: Code ──────────────────────────────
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

            # ── Step 6: Use password ──────────────────────
            log.info("Step 6/9: Click 'Use password'")
            click_text("Use password") or click_text("Password")
            page.wait_for_timeout(1500)

            # ── Step 7: Password ──────────────────────────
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

            # ── Step 8: Nickname ──────────────────────────
            log.info(f"Step 8/9: Set nickname '{nickname}'")
            fill_input("nickname", nickname) or fill_input("name", nickname)
            page.wait_for_timeout(500)
            click_text("Next")
            page.wait_for_timeout(2000)

            # Skip survey
            click_text("Skip")
            page.wait_for_timeout(2000)

            # ── Step 9: Terms + Confirm ───────────────────
            log.info("Step 9/9: Accept terms & confirm")
            try:
                cb = page.locator('input[type="checkbox"]:visible').first
                if cb.count() > 0:
                    cb.check()
            except Exception:
                pass
            page.wait_for_timeout(500)
            click_text("Confirm") or click_text("Agree") or click_text("Done")
            page.wait_for_timeout(4000)
            click_dont_show_again_if_visible()
            player_id = None
            if click_me_button_if_visible():
                player_id = scrape_player_id_from_me_screen()

            log.info(f"🎉 CDP registration complete for {animator['name']}")
            return {
                "success": True,
                "clubgg_username": nickname,
                "clubgg_password": password,
                "clubgg_player_id": player_id,
            }
    except Exception as e:
        log.error(f"CDP registration error: {e}")
        log.error(traceback.format_exc())
        return {"success": False, "error": str(e)}


# ── PyAutoGUI fallback (kept for emergencies) ───────────
def resolve_screenshot_path(image_name, base_dir=None):
    base_dir = base_dir or SCREENSHOTS_DIR
    return os.path.join(base_dir, image_name)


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
                    pyautogui.moveTo(c.x, c.y, duration=0.1)
                    pyautogui.click(c.x, c.y)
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


def clubgg_windows():
    """Exclude editors and terminals whose project title contains ClubGG."""
    import pygetwindow as gw
    return [w for w in gw.getWindowsWithTitle('ClubGG')
            if w.title.strip().casefold() == 'clubgg' and w.width > 100 and w.height > 100]


def get_clubgg_region():
    try:
        import pygetwindow as gw
        wins = clubgg_windows()
        if not wins:
            return None
        win = wins[0]
        return (max(0, int(win.left)), max(0, int(win.top)), int(win.width), int(win.height))
    except Exception:
        return None


def force_foreground_window(hwnd):
    """Bring hwnd to the foreground even from a background process.

    Windows blocks a background process from stealing the foreground unless it
    shares the input queue of the current foreground thread. Attaching to that
    thread (and the target's) lifts the lock long enough to raise ClubGG. Needed
    because pygetwindow's activate() silently fails when another app (e.g. an
    IDE) holds the foreground. Returns True if ClubGG ended up foreground."""
    if not hwnd:
        return False
    import ctypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    SW_RESTORE = 9
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        this_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
        target_tid = user32.GetWindowThreadProcessId(hwnd, None)
        attached = []
        for tid in {fg_tid, target_tid}:
            if tid and tid != this_tid and user32.AttachThreadInput(this_tid, tid, True):
                attached.append(tid)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
        for tid in attached:
            user32.AttachThreadInput(this_tid, tid, False)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def focus_clubgg_window():
    if not PYAUTOGUI_OK:
        return
    try:
        import pygetwindow as gw
        for win in clubgg_windows():
            if win.isMinimized:
                win.restore()
            # pygetwindow's activate() RAISES when it cannot take the foreground
            # (exactly when another window holds it). Swallow that here so it
            # does not skip the force-foreground fallback below.
            try:
                win.activate()
            except Exception:
                pass
            time.sleep(0.3)
            break
    except Exception:
        pass
    # activate() silently no-ops or raises when another window holds the
    # foreground; force ClubGG forward so screen capture is not blind on a
    # shared desktop. This runs regardless of the activate() outcome.
    if not clubgg_is_focused():
        force_foreground_window(find_clubgg_hwnd())
        time.sleep(0.2)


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


def click_login_target(step, images, label, confidence=0.7, timeout=6):
    """Click a login control by matching its on-screen image first, falling back
    to the recorded coordinate only if no image matches.

    Image matching finds the button wherever a ClubGG update moved it (and at any
    window size), so a mere reposition no longer needs a coordinate re-capture.
    The recorded coordinate stays as a backstop for when the artwork itself
    changes enough that the template no longer matches."""
    if LOGIN_IMAGE_ANCHORED_CLICKS and images:
        name, loc = find_and_click_any_image(
            images, timeout=timeout, confidence=confidence, base_dir=LOGIN_SCREENSHOTS_DIR)
        if loc:
            log.info(f"   Clicked {label} by image match ({name})")
            return True
        log.info(f"   {label}: no image match; using recorded coordinate login.{step}")
    click_coord("login", step)
    return True


def click_left_side_of_box(loc):
    x = int(loc.left + min(max(loc.width * 0.18, 24), loc.width - 8))
    y = int(loc.top + loc.height * 0.5)
    focus_clubgg_window()
    pyautogui.click(x, y)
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
    pyautogui.click(x, y)
    time.sleep(0.4)
    log.info(f"   PyAutoGUI clicked {label} by window position")
    return True


# ── Recorded coordinate clicks ──────────────────────────
# Points come from coordinates.json (recorded with tools/record_coords.py) and
# are pixels inside ClubGG's client area at the recorded window size.
WDA_EXCLUDEFROMCAPTURE = 0x11
PROMO_DIM_RGB = (77, 77, 77)
PROMO_DIM_SAMPLE_POINTS = ((380, 100), (300, 60), (60, 110))
_coordinates_cache = None


def load_coordinates():
    global _coordinates_cache
    if _coordinates_cache is None:
        try:
            with open(COORDINATES_FILE, encoding="utf-8") as f:
                _coordinates_cache = json.load(f)
        except FileNotFoundError:
            log.warning(f"coordinates.json not found at {COORDINATES_FILE}; coordinate clicks unavailable")
            _coordinates_cache = {}
        except Exception as e:
            log.warning(f"Could not read coordinates.json: {e}")
            _coordinates_cache = {}
    return _coordinates_cache


def has_coordinates(flow, steps):
    points = load_coordinates().get(flow) or {}
    return all(step in points for step in steps)


def find_clubgg_hwnd():
    import ctypes
    user32 = ctypes.windll.user32
    return user32.FindWindowW("UnityWndClass", "ClubGG") or user32.FindWindowW(None, "ClubGG")


def get_clubgg_client_area():
    import ctypes
    import ctypes.wintypes as wt
    hwnd = find_clubgg_hwnd()
    if not hwnd:
        return None
    rect = wt.RECT()
    ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rect))
    origin = wt.POINT(0, 0)
    ctypes.windll.user32.ClientToScreen(hwnd, ctypes.byref(origin))
    return origin.x, origin.y, rect.right - rect.left, rect.bottom - rect.top


def ensure_clubgg_window_size():
    """Move ClubGG fully on-screen (top-left 0,0) WITHOUT resizing it.

    ClubGG launches at an inconsistent position (seen at top=903 on a 1080 screen)
    which pushes its content off the bottom edge, so screen capture and clicks see
    nothing -- that is what makes the Sign In wait time out with a blank band.
    Moving it to (0,0) guarantees the whole window is visible.

    We deliberately do NOT resize: the 2026-10-31 build locks a new window aspect
    ratio and renders the login + promo as reflowing CEF web pages, so forcing the
    old recorded client size (418x780) does not reproduce the recorded layout --
    and shrinking the window reflows the web pages and pushes buttons (e.g. the
    email 'Next') off their recorded spots, breaking a login that works fine at the
    native size. Keeping the native size preserves the proportional scaling the
    login flow relies on. (coordinates for the reflowing promo still need a
    re-record for this build -- see the window-aspect memory.) Idempotent; uses
    SWP_NOACTIVATE so it never steals the foreground / re-blacks the overlay."""
    try:
        import ctypes
        import ctypes.wintypes as wt
    except Exception:
        return False
    hwnd = find_clubgg_hwnd()
    if not hwnd:
        return False
    user32 = ctypes.windll.user32
    wrect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(wrect))
    if wrect.left == 0 and wrect.top == 0:
        return True  # already anchored on-screen
    SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
    time.sleep(0.3)
    log.info("   Moved ClubGG window from (%s,%s) to (0,0) on-screen (size unchanged)",
             wrect.left, wrect.top)
    return True


def clubgg_capture_blocked():
    """ClubGG hides its window from screen capture once past the login screens."""
    import ctypes
    import ctypes.wintypes as wt
    hwnd = find_clubgg_hwnd()
    if not hwnd:
        return False
    affinity = wt.DWORD()
    if not ctypes.windll.user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity)):
        return False
    return affinity.value == WDA_EXCLUDEFROMCAPTURE


def coord_to_screen(point, area):
    window = load_coordinates().get("window") or {}
    rec_w = window.get("client_width") or area[2]
    rec_h = window.get("client_height") or area[3]
    left, top, width, height = area
    if (width, height) != (rec_w, rec_h):
        log.warning(f"   ClubGG window is {width}x{height}, coordinates were recorded at {rec_w}x{rec_h}; scaling")
    return int(left + point["x"] * width / rec_w), int(top + point["y"] * height / rec_h)


def click_coord(flow, step):
    point = (load_coordinates().get(flow) or {}).get(step)
    if not point:
        raise RuntimeError(f"No recorded coordinate for {flow}.{step} in coordinates.json")
    area = get_clubgg_client_area()
    if not area:
        raise RuntimeError(f"Cannot click {flow}.{step}; ClubGG window not found")
    x, y = coord_to_screen(point, area)
    focus_clubgg_window()
    pyautogui.click(x, y)
    time.sleep(0.4)
    log.info(f"   Clicked {flow}.{step} at ({point['x']}, {point['y']})")


def promo_popup_state():
    """True/False when the post-login promotion pop-up can be checked, None when ClubGG blocks capture."""
    if clubgg_capture_blocked():
        return None
    focus_clubgg_window()
    if not clubgg_is_focused():
        return None
    area = get_clubgg_client_area()
    if not area:
        return None
    try:
        from PIL import ImageGrab
        left, top, width, height = area
        image = ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True).convert("RGB")
    except Exception as e:
        log.debug(f"Promo pop-up check failed: {e}")
        return None
    dim_matches = True
    for x, y in PROMO_DIM_SAMPLE_POINTS:
        pixel = image.getpixel((min(round(x * width / 418), width - 1), min(round(y * height / 780), height - 1)))
        if any(abs(c - d) > 12 for c, d in zip(pixel, PROMO_DIM_RGB)):
            dim_matches = False
    # A dim background alone may belong to another modal. Require this
    # promotion's visible marker before any dismissal coordinate is used.
    text = run_windows_ocr_on_pil_image(image.crop((0, 0, width, round(height * 0.26)))) or ''
    normalized = re.sub(r'[^a-z]', '', text.lower())
    if 'dontshowtoday' in normalized:
        return True
    return None if dim_matches else False


_promo_confirm_observation = None


def promo_confirm_visible():
    """Confirm exists only on the last carousel page, unlike promotion links."""
    global _promo_confirm_observation
    _promo_confirm_observation = None
    if clubgg_capture_blocked():
        return False
    image = capture_clubgg_window_image()
    if image is None:
        return False
    point = (load_coordinates().get('login') or {}).get('promo_confirm')
    if not point:
        return False
    window = load_coordinates().get('window') or {}
    sx = image.width / (window.get('client_width') or image.width)
    sy = image.height / (window.get('client_height') or image.height)
    x, y = round(point['x'] * sx), round(point['y'] * sy)
    button = image.crop((max(0, x - round(150 * sx)), max(0, y - round(20 * sy)),
                         min(image.width, x + round(150 * sx)), min(image.height, y + round(20 * sy))))
    text = run_windows_ocr_on_pil_image(button.resize((button.width * 2, button.height * 2))) or ''
    # The counter is too small for reliable OCR. Confirm itself is exclusive
    # to the final page; inspect only its recorded button area, not advert text.
    confirmed = re.sub(r'[^a-z]', '', text.lower()) == 'confirm'
    if confirmed:
        _promo_confirm_observation = {'image': button.copy(),
            'box': (max(0, x - round(150 * sx)), max(0, y - round(20 * sy)),
                    min(image.width, x + round(150 * sx)), min(image.height, y + round(20 * sy))),
            'region': get_clubgg_region()}
    return confirmed


def click_promo_confirm_if_current():
    """Revalidate the button pixels after slow OCR, then click without refocusing."""
    global _promo_confirm_observation
    observation = _promo_confirm_observation
    _promo_confirm_observation = None
    if not observation or not clubgg_is_focused():
        return False
    region = get_clubgg_region()
    if not region or region != observation['region']:
        return False
    from PIL import ImageGrab, ImageChops
    left, top, _, _ = region
    x1, y1, x2, y2 = observation['box']
    reference = observation['image'].convert('RGB')
    audit = os.path.join(SCRIPT_DIR, 'ops', 'promo_click_audit')
    os.makedirs(audit, exist_ok=True)
    reference.save(os.path.join(audit, 'ocr_confirm_button.png'))
    for _ in range(2):
        current = ImageGrab.grab(bbox=(left+x1, top+y1, left+x2, top+y2), all_screens=True).convert('RGB')
        if current.size != reference.size:
            return False
        difference = ImageChops.difference(current, reference).convert('L')
        changed = sum(count for level, count in enumerate(difference.histogram()) if level > 15)
        if changed > current.width * current.height * 0.005:
            current.save(os.path.join(audit, 'withheld_button.png'))
            log.info('Promotion button changed after OCR; Confirm click withheld')
            return False
        if not clubgg_is_focused():
            return False
    point = (load_coordinates().get('login') or {}).get('promo_confirm')
    area = get_clubgg_client_area()
    if not point or not area:
        return False
    x, y = coord_to_screen(point, area)
    # No focus call or deliberate delay between the last pixel check and click.
    pyautogui.click(x, y)
    current.save(os.path.join(audit, 'clicked_button.png'))
    log.info('Clicked promo Confirm after fresh button-image validation')
    return True


def refocus_after_promotion(timeout=15):
    """A Confirm action may foreground a browser; validate ClubGG afterward."""
    deadline = time.monotonic() + timeout
    clear_frames = 0
    while time.monotonic() < deadline:
        focus_clubgg_window()
        if clubgg_is_focused() and promo_popup_state() is False:
            clear_frames += 1
            if clear_frames >= 2:
                return True
        else:
            clear_frames = 0
        time.sleep(1)
    return False


def _dismiss_promo_neutral():
    """Close the promotion the way the operator does by hand: tick 'Don't show
    today', then click the blank dimmed area ABOVE the promotion (promo_dismiss).

    The Confirm button is a Wix web link that navigates ClubGG out to a website,
    and the window 'X' closes the whole app, so neither is ever clicked here."""
    # Coordinate-capture mode: when set, the promotion is LEFT ON SCREEN (no click
    # sent) so its true checkbox / dismiss pixels can be measured on the current
    # build. The promo waits for user action, so it stays up until manually closed.
    if os.environ.get('CAPTURE_PROMO_COORDS'):
        log.info('CAPTURE_PROMO_COORDS set: promotion LEFT ON SCREEN for coordinate '
                 'capture — no click sent, screen will not be touched')
        return False
    # Preferred path: image-anchored dismissal, size-independent exactly like the
    # login button clicks. Match the 'Don't show today.' row by its picture
    # wherever the reflowing Wix/carousel promo placed it and tick its checkbox,
    # then dismiss by clicking the TOP-CENTRE dark band just below the title bar.
    # Why top-centre: on the big (540x990) window the old neutral spot fell onto
    # the home Search field once the popup closed (the reported bug). The top band
    # has nothing clickable under it — it is clear of the window 'X' (top-right),
    # the back arrow (top-left) and sits well ABOVE the Search field — so whether
    # the popup is still open or already closed, this click cannot hit anything
    # harmful. NEVER the green Confirm web-link, and NEVER the window 'X'.
    if PROMO_IMAGE_ANCHORED and PYAUTOGUI_OK:
        loc = locate_image('promo_dont_show.png', timeout=4, confidence=0.62,
                           base_dir=LOGIN_SCREENSHOTS_DIR)
        if loc:
            try:
                focus_clubgg_window()
                cx = int(loc.left + 14)              # the circle, left of the label
                cy = int(loc.top + loc.height / 2)
                pyautogui.click(cx, cy)              # tick 'Don't show today.'
                time.sleep(0.6)
                region = get_clubgg_region()
                if region:
                    wl, wt, ww, wh = region
                    dx = int(wl + ww * 0.5)          # top-centre of the window
                    dy = int(wt + 58)                # just below the ~45px title bar
                    focus_clubgg_window()
                    pyautogui.click(dx, dy)
                    time.sleep(0.8)
                    log.info("Promotion dismissed: ticked Don't-show (%d,%d) + "
                             "top-centre neutral click (%d,%d); window X never "
                             "touched", cx, cy, dx, dy)
                    return True
                log.info("   ticked Don't-show (%d,%d); window region unavailable "
                         "for top-centre dismiss, falling back to coordinates",
                         cx, cy)
            except Exception as e:
                log.warning('   image-anchored promo dismiss failed (%s); falling '
                            'back to recorded coordinates', e)
        else:
            log.info('   promo checkbox image not matched; using recorded coordinates')
    if not has_coordinates('login', ['promo_dismiss']):
        log.warning('   promo_dismiss coordinate missing; promotion left untouched')
        return False
    # Fallback (image match unavailable): pin the window to the recorded size so
    # 'Don't show today' lands, then dismiss at the SAME top-centre safe band as
    # the image path — NOT the recorded promo_dismiss pixel, which scaled onto the
    # home Search field on the big window. Never the window 'X'.
    ensure_clubgg_window_size()
    try:
        if has_coordinates('login', ['promo_dont_show_today']):
            click_coord('login', 'promo_dont_show_today')
            time.sleep(0.6)
        region = get_clubgg_region()
        if region:
            wl, wt, ww, wh = region
            focus_clubgg_window()
            pyautogui.click(int(wl + ww * 0.5), int(wt + 58))  # top-centre band
            time.sleep(0.8)
        else:
            click_coord('login', 'promo_dismiss')  # last resort when no region
            time.sleep(0.8)
    except RuntimeError as e:
        log.warning(f'   Could not dismiss promotion pop-up: {e}')
        return False
    log.info("Promotion dismissed via Don't-show + top-centre neutral click "
             "(Confirm never pressed, window X never touched)")
    return True


def dismiss_promo_popup(when_unsure=False, timeout=45):
    """Pixel-gated dismiss used by the club-join path. Only acts when the
    promotion is positively visible; dismisses without pressing Confirm."""
    if not has_coordinates("login", ["promo_dismiss"]):
        return False
    state = promo_popup_state()
    if state is False:
        log.info("   No promotion pop-up visible")
        return False
    if state is not True:
        log.info('Promotion visibility could not be confirmed; no click sent')
        return False
    return _dismiss_promo_neutral()


def settle_post_login_promotion(timeout=50):
    """Dismiss the delayed post-login promotion without ever pressing Confirm.

    Detection uses TWO independent signals so no promo variant is missed:
      1. MITM page-load (read_promo_signal) - fires for the Wix web promo.
      2. On-screen vision (promo_popup_state) - its 'Don't show today' text is a
         marker the lobby never has. This catches the banner-carousel promo
         (e.g. the WSOP popup) that loads as /banner/*.png images, NOT a Wix
         page, so signal 1 alone stays silent and the popup would be left
         covering the lobby (blocking Search Club on a join).
    We act ONLY when one of these positively fires, so a login that shows no
    promotion is never blind-clicked. When it fires we tick 'Don't show today'
    and dismiss via the neutral area above (never Confirm, never the window X)."""
    # Defence in depth: if the passkey upsell rendered late (after login detection
    # returned), skip it here too so it doesn't sit in front of the promo/lobby.
    skip_passkey_prompt_if_visible(attempts=2, delay=1.0)
    log.info('Watching for the delayed post-login promotion (MITM signal + on-screen marker)')
    deadline = time.monotonic() + timeout
    page = None
    detected_by = None
    while time.monotonic() < deadline:
        signal = read_promo_signal(since=_mitm_session_started)
        if signal.get('shown'):
            page = signal.get('page')
            detected_by = 'mitm'
            break
        if promo_popup_state() is True:
            detected_by = 'vision'
            break
        time.sleep(1)
    else:
        log.info('No post-login promotion detected during the observation window')
        return {'status': 'not_shown', 'verified': True, 'shown': False}

    log.info('Post-login promotion detected (via %s, page=%s); dismissing without Confirm',
             detected_by, page)
    time.sleep(2)  # let the carousel paint before the checkbox/neutral clicks
    dismissed = _dismiss_promo_neutral()
    return {'status': 'dismissed' if dismissed else 'shown_undismissed',
            'verified': dismissed, 'shown': True, 'page': page,
            'detected_by': detected_by}


def capture_clubgg_window_image(skip_focus=False):
    # skip_focus: when the caller has already settled ClubGG in the foreground,
    # do NOT re-activate it here. focus_clubgg_window() calls pygetwindow's
    # activate(), and re-activating an already-foreground CEF window forces a
    # repaint that re-blacks its GPU overlay, so a capture taken right after it
    # grabs the black mid-repaint frame. Leaving a settled window alone lets the
    # overlay stay composited (and GDI-readable). See the CEF-overlay memory.
    if not PYAUTOGUI_OK:
        return None
    region = get_clubgg_region()
    if not region:
        return None
    if not skip_focus:
        focus_clubgg_window()
        time.sleep(0.3)
    try:
        return pyautogui.screenshot(region=region)
    except Exception as e:
        log.warning(f"Could not capture ClubGG window image: {e}")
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


def run_windows_ocr_words_on_image_path(image_path):
    """Like run_windows_ocr_on_image_path but returns each recognized word with
    its bounding box: a list of {'text', 'x', 'y', 'w', 'h'} in image pixels.
    Used to click a specific button label (e.g. Skip) by its exact location."""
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
$words = New-Object System.Collections.ArrayList
foreach ($line in $result.Lines) {{
    foreach ($w in $line.Words) {{
        $r = $w.BoundingRect
        $null = $words.Add([pscustomobject]@{{ text=$w.Text; x=$r.X; y=$r.Y; w=$r.Width; h=$r.Height }})
    }}
}}
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Write-Output ($words | ConvertTo-Json -Compress)
"""
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            timeout=40,
        )
    except Exception as e:
        log.warning(f"Windows OCR (words) process failed: {e}")
        return []
    if completed.returncode != 0:
        stderr = (completed.stderr or completed.stdout or "").strip()
        log.warning(f"Windows OCR (words) failed: {stderr[:200]}")
        return []
    raw = (completed.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    words = []
    for item in data:
        try:
            words.append({"text": item["text"], "x": float(item["x"]), "y": float(item["y"]),
                          "w": float(item["w"]), "h": float(item["h"])})
        except (KeyError, TypeError, ValueError):
            continue
    return words


def run_windows_ocr_words_on_pil_image(image):
    fd, temp_path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        image.save(temp_path)
        return run_windows_ocr_words_on_image_path(temp_path)
    finally:
        try:
            os.remove(temp_path)
        except Exception:
            pass


_PASSKEY_MARKERS = ("passkey", "signinfaster", "facefingerprint", "fingerprintorpin")
_HOME_OR_PROMO_MARKERS = ("searchclub", "createclub", "getmembership", "dontshowtoday")


def skip_passkey_prompt_if_visible(attempts=4, delay=1.5):
    """GGPass may show a "Sign in faster with face, fingerprint, or PIN / Create a
    passkey" upsell right after a password login, in front of the code screen or
    the home lobby. Click SKIP (never Next — Next starts passkey creation and
    changes the account's login method) so the flow reaches the real next screen.

    Returns True if a passkey prompt was found and skipped; False if the screen is
    already the home/code screen (no passkey) or none appeared within the window."""
    for _ in range(attempts):
        force_foreground_window(find_clubgg_hwnd())
        time.sleep(0.4)
        image = capture_clubgg_window_image()
        if image is None:
            time.sleep(delay)
            continue
        normalized = re.sub(r"[^a-z]", "", (run_windows_ocr_on_pil_image(image) or "").lower())
        if any(marker in normalized for marker in _PASSKEY_MARKERS):
            if _click_passkey_skip(image):
                log.info("   Skipped GGPass passkey upsell (clicked Skip)")
                time.sleep(2)
                return True
            time.sleep(delay)
            continue
        if any(marker in normalized for marker in _HOME_OR_PROMO_MARKERS):
            return False  # already past any passkey prompt (home or home+promo)
        # Blank/transitional frame: the prompt may not have rendered yet. Retry.
        time.sleep(delay)
    return False


def _click_passkey_skip(image):
    """Click the Skip button on the passkey screen by locating the word 'Skip'.
    Falls back to the left-of-two-buttons position only if the word isn't found."""
    width, height = image.size
    for word in run_windows_ocr_words_on_pil_image(image):
        if re.sub(r"[^a-z]", "", word["text"].lower()) == "skip":
            fx = (word["x"] + word["w"] / 2) / width
            fy = (word["y"] + word["h"] / 2) / height
            return click_relative_to_clubgg(fx, fy, "passkey Skip")
    log.warning("   Passkey 'Skip' word not located by OCR; clicking left-button position")
    # Skip is the LEFT of the two bottom buttons on the passkey screen.
    return click_relative_to_clubgg(0.27, 0.73, "passkey Skip (fallback position)")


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
    if not PYAUTOGUI_OK:
        log.warning("Player ID scrape skipped: PyAutoGUI unavailable")
        return None

    focus_clubgg_window()
    click_profile_header_after_me()
    time.sleep(PLAYER_ID_SCRAPE_DELAY)
    image = capture_clubgg_window_image()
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
        import ctypes
        hwnd = find_clubgg_hwnd()
        return bool(hwnd and ctypes.windll.user32.GetForegroundWindow() == hwnd)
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


def type_direct(text, sensitive=False):
    focus_clubgg_window()
    pyautogui.typewrite(str(text), interval=max(0.16, PYAUTO_TYPE_INTERVAL))
    shown = "***" if sensitive else text
    log.info(f"   PyAutoGUI typed {shown} using keyboard")


def normalize_login_email(value):
    # Copying addresses from formatted text can add invisible direction marks.
    # They are not part of the address. Never apply this to account passwords.
    return ''.join(ch for ch in str(value) if unicodedata.category(ch) != 'Cf').strip()


def enter_email(email_addr):
    email_input = find_and_click_image("input_email.png", timeout=5)
    if email_input:
        log.info("   PyAutoGUI clicked email input (input_email.png)")
        time.sleep(PYAUTO_AFTER_EMAIL_CLICK_DELAY)
        click_left_side_of_box(email_input)
    else:
        log.warning("Email input image not found; typing into current focused field after Join")

    paste_or_type(email_addr, clear=False)
    time.sleep(1)

    if image_visible("input_email.png", confidence=0.65):
        log.warning("Email field still looks empty after paste; retrying with a left-side field click")
        email_input = find_and_click_image("input_email.png", timeout=5, confidence=0.65)
        if not email_input:
            raise RuntimeError("Email field still appears empty and input image could not be reacquired")
        click_left_side_of_box(email_input)
        paste_or_type(email_addr, clear=False)


def enter_password_fields(password):
    password_input = locate_image("input_password.png", timeout=3, confidence=0.65)
    if password_input:
        log.info("   PyAutoGUI located password input (input_password.png); using expected field position")
    else:
        log.warning("Password input image not found; using expected password field position")
    click_relative_to_clubgg(0.50, 0.38, "password input")
    paste_or_type(password, sensitive=True, clear=False)
    time.sleep(0.8)

    confirm_input = locate_image("confirminput_password.png", timeout=5, confidence=0.65)
    if confirm_input:
        log.info("   PyAutoGUI located confirm-password input")
        click_left_side_of_box(confirm_input)
    else:
        log.warning("Confirm-password image not found; clicking expected confirm-password field position")
        if not click_relative_to_clubgg(0.50, 0.48, "confirm-password input"):
            pyautogui.press("tab")
            time.sleep(0.4)
    paste_or_type(password, sensitive=True, clear=False)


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

    if not wait_for_login_start_screen():
        return {"success": False, "error_code": "client_startup_timeout",
                "error": "ClubGG startup did not reach the Sign In screen; no credentials were entered"}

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

    return finish_login_after_submit(animator)


LOGIN_COORD_STEPS = [
    "signin_button",
    "login_email_next",
    "login_password_next",
]


def login_password_screen_reached():
    if read_login_verification_state().get('state') == 'password_entry_available':
        return True
    image = capture_clubgg_window_image()
    if image is not None:
        text = run_windows_ocr_on_pil_image(image) or ''
        if 'password' in text.lower():
            return True
    if not os.path.isfile(resolve_screenshot_path("input_login_password.png", base_dir=LOGIN_SCREENSHOTS_DIR)):
        return False
    return image_visible("input_login_password.png", confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)


def email_captcha_retry_visible():
    image = capture_clubgg_window_image()
    if image is None:
        return False
    text = (run_windows_ocr_on_pil_image(image) or '').lower()
    # GGPass shows "Captcha verification failed. Please try again." on the EMAIL
    # screen. The literal word "email" is NOT on that screen (only the address),
    # so keying on it missed the real message. Retry on the captcha error, but
    # never on the password screen (guard against an unrelated screen).
    if 'captcha' not in text or 'password' in text:
        return False
    return any(marker in text for marker in ('failed', 'required', 'needed', 'try again', 'retry'))


def advance_login_email(timeout=30):
    """Repeat Next only for the observed email captcha error, never an unknown screen."""
    for attempt in range(1, LOGIN_EMAIL_NEXT_RETRIES + 1):
        click_login_target('login_email_next', ['btn_login_next.png'], 'Next after email')
        time.sleep(PYAUTO_AFTER_NEXT_DELAY)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if login_password_screen_reached() is True:
                return True
            if email_captcha_retry_visible():
                if attempt >= LOGIN_EMAIL_NEXT_RETRIES:
                    return False
                log.info('Email captcha message detected; retrying Next (%s/%s)',
                         attempt, LOGIN_EMAIL_NEXT_RETRIES)
                time.sleep(3)
                # The page can advance while the captcha message settles.
                if login_password_screen_reached() is True:
                    return True
                break
            time.sleep(1)
        else:
            image = capture_clubgg_window_image()
            screen_text = (run_windows_ocr_on_pil_image(image) or '') if image is not None else ''
            log.warning('Email transition unconfirmed; screen OCR=%r; no further Next click sent',
                        screen_text.strip()[:200])
            return False
    return False


def wait_for_login_email_screen(timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        image = capture_clubgg_window_image()
        if image is not None:
            text = (run_windows_ocr_on_pil_image(image) or '').lower()
            if 'email' in text and 'sign in' in text:
                return True
        time.sleep(1)
    return False


def wait_for_login_start_screen(timeout=90):
    log.info('Waiting for ClubGG startup to reach the Sign In screen')
    deadline = time.monotonic() + timeout
    # ClubGG can self-update on launch ("Downloading update file..."), which
    # delays the Sign In screen and can falsely trip the timeout as a "blank
    # band". While an update is visibly in progress we hold the deadline open
    # (bounded by MAX_TOTAL) so a slow update is not mistaken for a render fail.
    start = time.monotonic()
    MAX_TOTAL = timeout + 240
    blocked_streak = 0
    last_diag = 0.0
    pinned = False
    while time.monotonic() < deadline:
        region = get_clubgg_region()
        blocked = clubgg_capture_blocked()
        focused = clubgg_is_focused()

        # Never wait blind: report the gate state periodically so a failure
        # tells us WHY (window missing, capture-protected, or not focused)
        # instead of a silent 90s timeout.
        now = time.monotonic()
        if now - last_diag >= 10:
            log.info('Sign In wait: region=%s capture_blocked=%s focused=%s',
                     bool(region), blocked, focused)
            last_diag = now

        # ClubGG only sets EXCLUDEFROMCAPTURE once it is PAST the sign-in
        # screens (i.e. already on the logged-in UI). If that persists, a Sign
        # In screen is never going to appear - fail fast with a clear reason
        # rather than burning the whole timeout.
        if blocked:
            blocked_streak += 1
            if blocked_streak >= 8:
                log.warning('ClubGG is capture-protected (past sign-in); Sign In '
                            'screen will not appear - session is likely already logged in')
                return False
            time.sleep(1)
            continue
        blocked_streak = 0

        if region:
            # CEF paints its UI to a GPU overlay that a desktop screenshot only
            # captures while ClubGG is the actively-rendered foreground. BUT
            # re-activating an already-foreground CEF window re-blacks that
            # overlay (SetForegroundWindow/BringWindowToTop force a repaint), so
            # forcing the foreground every poll means we only ever grab the
            # black mid-repaint frame and never see the composited Sign In
            # screen. Force it ONLY when focus is actually lost; once ClubGG is
            # settled in the foreground, leave it alone so the overlay can
            # finish compositing before we capture. (Regression surfaced after
            # the 2026-10-31 ClubGG build changed the landing-screen render.)
            # Pin the window to the recorded client size ONCE, as soon as it
            # exists, so every coordinate (login, promo, join) is exact with no
            # proportional rescale drift. The resize re-blacks the overlay, but
            # the poll loop below settles and re-captures.
            if not pinned:
                ensure_clubgg_window_size()
                pinned = True
                focused = clubgg_is_focused()
            if not focused:
                force_foreground_window(find_clubgg_hwnd())
                time.sleep(0.5)
            # skip_focus=True: we already handle the foreground explicitly above,
            # so the capture must NOT re-activate the window (that re-blacks the
            # overlay). A settled, already-foreground window stays composited.
            image = capture_clubgg_window_image(skip_focus=True)
            if image is None:
                log.info('Sign In wait: capture returned no image (window hidden?)')
            elif not clubgg_is_focused():
                log.info('Sign In wait: lost foreground before OCR; retrying')
            else:
                # OCR tolerates Windows DPI/window scaling. Limit recognition
                # to the startup button, excluding the email/password pages.
                button_area = image.crop((0, round(image.height * .78),
                                          image.width, round(image.height * .95)))
                text = run_windows_ocr_on_pil_image(button_area) or ''
                normalized = re.sub(r'[^a-z]', '', text.lower())
                # Accept a contains-match ("signin"), not exact equality: OCR
                # often returns the label plus stray glyphs.
                if 'signin' in normalized:
                    log.info('Sign In screen confirmed by its visible button label')
                    return True
                if image_visible('btn_signin.png', confidence=0.7, base_dir=LOGIN_SCREENSHOTS_DIR):
                    return True
                if normalized:
                    if any(k in normalized for k in ('download', 'updat', 'upgate')):
                        # Updater in progress: keep ~30s of runway while it shows,
                        # capped so we never exceed MAX_TOTAL overall.
                        if (time.monotonic() - start) < MAX_TOTAL:
                            deadline = max(deadline, time.monotonic() + 30.0)
                        log.info('Sign In wait: ClubGG self-updating (%r); holding for the updater',
                                 text.strip()[:60])
                    else:
                        log.info('Sign In wait: button-band OCR=%r (no sign-in match yet)',
                                 text.strip()[:80])
                else:
                    # Empty OCR while focused == black/unpainted CEF overlay. Say
                    # so explicitly so a timeout is never a silent mystery again.
                    lo, hi = image.convert('L').getextrema()
                    log.info('Sign In wait: button-band OCR empty (lum %s-%s, %s)',
                             lo, hi, 'black frame' if hi < 16 else 'blank band')
        time.sleep(1)
    log.warning('Sign In screen not detected within %ss', timeout)
    return False


def login_via_coordinates(animator):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}

    email_addr = normalize_login_email(animator["email"])
    password = get_account_password(animator)
    if not password:
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    if not wait_for_login_start_screen():
        return {"success": False, "error_code": "client_startup_timeout",
                "error": "ClubGG startup did not reach the Sign In screen; no credentials were entered"}

    try:
        click_login_target("signin_button", ["btn_signin.png"], "Sign In")
        time.sleep(PYAUTO_AFTER_LOGIN_SIGNIN_DELAY)
        if not wait_for_login_email_screen():
            return {'success': False, 'error_code': 'email_screen_unconfirmed',
                    'error': 'Email screen is not ready; no account details were typed'}

        # GGPass focuses the email field when Sign In opens. Preserve that
        # focus and use keyboard input; clicking/pasting can disrupt this view.
        type_direct(email_addr, sensitive=True)
        time.sleep(PYAUTO_AFTER_LOGIN_EMAIL_PASTE_DELAY)

        if not advance_login_email():
            return {"success": False, "error": "Password screen did not appear after clicking Next on the email screen"}

        # The password screen also focuses its input automatically.
        type_direct(password, sensitive=True)
        time.sleep(PYAUTO_AFTER_LOGIN_PASSWORD_PASTE_DELAY)
        click_login_target("login_password_next", ["btn_login_next.png"], "Next after password")
        time.sleep(PYAUTO_AFTER_LOGIN_SUBMIT_DELAY)
    except RuntimeError as e:
        return {"success": False, "error": str(e)}

    return finish_login_after_submit(animator)


def finish_login_after_submit(animator):
    traffic_since = _mitm_session_started
    # GGPass may interpose a "create a passkey / sign in faster" upsell before the
    # code screen or the home lobby. Skip it first so the detections below see the
    # real next screen (never click Next — that would create a passkey).
    skip_passkey_prompt_if_visible()
    challenge = read_login_verification_state(since=traffic_since)
    if challenge.get('state') in ('verification_required', 'code_sent'):
        return {'success': False, 'error': 'GGPass requires email verification',
                'error_code': 'login_verification_required', 'verification': challenge}
    if inactive_account_status_visible():
        return account_banned_result()

    success, message = detect_logged_in_home(timeout=8)
    if success:
        return verified_login_result()

    if inactive_account_status_visible():
        return account_banned_result()

    verification_required, verification_message = detect_login_verification_required(timeout=8)
    if verification_required:
        log.info(f"{animator['name']}: login verification checkpoint detected ({verification_message})")
        return {
            "success": False,
            "error": "Login requires verification code",
            "error_code": "login_verification_required",
        }

    if inactive_account_status_visible():
        return account_banned_result()

    success, message = detect_logged_in_home(timeout=12)
    traffic = read_proxy_verification("login", since=traffic_since)
    if success or traffic.get("success"):
        return verified_login_result()
    return {**verified_login_result(), "error": message}


def complete_login_verification(animator, task_id=None):
    from verification_flow import complete
    return complete(sys.modules[__name__], animator, task_id)


CLUB_HOME_SEARCH_IMAGES = ["input_search_club.png", "secg.png"]
CLUB_ID_FIELD_IMAGES = ["enter_club_id_field.png"]
CLUB_REF_ID_FIELD_IMAGES = ["enter_ref_id_field.png"]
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


def click_any_if_visible(image_names, label, timeout=3, confidence=0.65, base_dir=None):
    image_name, loc = find_and_click_any_image(
        image_names,
        timeout=timeout,
        confidence=confidence,
        base_dir=base_dir,
    )
    if loc:
        log.info(f"   PyAutoGUI clicked {label} ({image_name})")
        return True
    return False


def enter_numeric_club_value(value, label, field_images=None, ready_images=None, allow_keypad_fallback=True):
    log.info(f"   Entering {label}: {value}")
    type_direct(value)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    ready_images = ready_images or (CLUB_ID_CONFIRM_IMAGES + CLUB_SEARCH_IMAGES)
    if any_image_visible(ready_images, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR):
        return

    if not allow_keypad_fallback:
        log.info(f"   {label} field appearance changed after typing; continuing with confirm")
        log.info(f"   keypad fallback skipped because {label} confirm remained available or will be tried directly")
        return

    if club_digit_images_available(value):
        log.warning(f"{label} field did not advance after keyboard typing; retrying with on-screen keypad digits")
        if field_images:
            click_any_required(field_images, f"{label} field", timeout=5, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
        for digit in value:
            click_required(f"key_{digit}.png", f"{label} keypad digit {digit}", timeout=5, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
            time.sleep(0.2)
        time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)


def enter_club_code(code):
    log.info(f"   entering club id: {code}")
    enter_numeric_club_value(code, "club ID", CLUB_ID_FIELD_IMAGES, ready_images=CLUB_ID_CONFIRM_IMAGES + CLUB_SEARCH_IMAGES + CLUB_REF_ID_FIELD_IMAGES)


def enter_ref_id(ref_id):
    log.info(f"   entering ref id: {ref_id}")
    enter_numeric_club_value(
        ref_id,
        "ref ID",
        CLUB_REF_ID_FIELD_IMAGES,
        ready_images=CLUB_ID_CONFIRM_IMAGES + CLUB_SEARCH_IMAGES,
        allow_keypad_fallback=False,
    )


def confirm_club_search_field(label):
    log.info(f"   confirming {label}")
    click_any_required(CLUB_ID_CONFIRM_IMAGES, f"{label} confirm button", timeout=10, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)
    return True


def open_search_club_from_home():
    image_name, loc = find_and_click_any_image(
        CLUB_HOME_SEARCH_IMAGES,
        timeout=10,
        confidence=0.65,
        base_dir=CLUB_SCREENSHOTS_DIR,
    )
    if loc:
        log.info(f"   PyAutoGUI clicked Search Club field ({image_name})")
        return True

    log.warning("   Search Club image not found; trying fallback home-screen position")
    focus_clubgg_window()
    if click_relative_to_clubgg(0.50, 0.18, "Search Club field fallback"):
        log.info("   clicked Search Club by fallback position")
        return True
    return False


def focus_club_id_field_on_search_page():
    loc = find_and_click_image(
        "enter_club_id_field.png",
        timeout=10,
        confidence=0.65,
        base_dir=CLUB_SCREENSHOTS_DIR,
    )
    if loc:
        log.info("   Club ID field matched successfully")
        log.info("   PyAutoGUI clicked club ID entry field (enter_club_id_field.png)")
        return True

    log.warning("   Club ID field image not found; trying fallback search-page position")
    focus_clubgg_window()
    if click_relative_to_clubgg(0.42, 0.32, "Club ID field fallback"):
        log.info("   clicked Club ID field by fallback position")
        return True

    log.warning("   Club ID field not found; not proceeding to Ref ID")
    return False


def fill_and_confirm_club_id(club_code):
    log.info("   starting Club ID step")
    if not focus_club_id_field_on_search_page():
        return {"success": False, "error": "Club ID field not found; not proceeding to Ref ID"}
    time.sleep(0.5)
    enter_club_code(club_code)
    confirm_club_search_field("club id")
    log.info("   Club ID confirmed successfully")
    return {"success": True}


def fill_and_confirm_ref_id(ref_id):
    log.info("   starting Ref ID step")
    if not click_any_if_visible(CLUB_REF_ID_FIELD_IMAGES, "referrer ID entry field", timeout=8, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR):
        log.info("   Ref ID supplied, but referrer ID field is not visible; continuing with club ID only")
        return {"success": True, "skipped": True}
    time.sleep(0.5)
    enter_ref_id(ref_id)
    log.info("   ref ID typed; attempting confirm directly")
    confirm_club_search_field("ref id")
    log.info("   Ref ID confirmed successfully")
    return {"success": True}


def open_club_search_by_code(club_code, ref_id=None):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}

    if not open_search_club_from_home():
        return {"success": False, "error": "Could not find/click Search Club field using image match or fallback position"}
    time.sleep(max(PYAUTO_AFTER_CLUB_STEP_DELAY, 6))

    club_step = fill_and_confirm_club_id(club_code)
    if not club_step.get("success"):
        return club_step

    if ref_id:
        ref_step = fill_and_confirm_ref_id(ref_id)
        if not ref_step.get("success"):
            return ref_step
    else:
        log.info("   no ref_id provided; leaving ref field empty")

    log.info("   Search click after both steps")
    click_any_required(CLUB_SEARCH_IMAGES, "Search button after field confirmations", timeout=10, confidence=0.65, base_dir=CLUB_SCREENSHOTS_DIR)
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    return {"success": True}


def join_club_via_pyautogui(club_code, ref_id=None):
    if not prepare_join_screen():
        return promotion_blocks_join_result()
    open_result = open_club_search_by_code(club_code, ref_id=ref_id)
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


CLUB_COORD_STEPS = [
    "search_club_field",
    "club_id_field",
    "club_id_confirm",
    "search_button",
    "join_club_button",
    "join_final_confirm",
]
CLUB_REF_COORD_STEPS = ["ref_id_field", "ref_id_confirm"]


def promotion_blocks_join_result():
    return {'success': False, 'verified': False, 'verification_status': 'unconfirmed',
            'club_join_status': 'unconfirmed', 'clicks_completed': False,
            'error_code': 'promotion_visibility_unconfirmed',
            'error': 'Join paused: promotion dismissal or clear screen could not be confirmed'}


def _promo_state_stable(attempts=5, delay=1.2):
    """promo_popup_state(), but retries through transient CEF capture glitches.

    A freshly reused session often yields one unreadable frame (the GPU overlay
    is not yet capturable right after foregrounding), which returns None. That is
    a capture problem, not a promotion, so re-foreground and re-read instead of
    giving up. Returns True (promo visible), False (screen clear), or None only
    if the capture stayed unreadable across every attempt."""
    for _ in range(attempts):
        force_foreground_window(find_clubgg_hwnd())
        state = promo_popup_state()
        if state is not None:
            return state
        time.sleep(delay)
    return None


def prepare_join_screen():
    # Determine the promotion state reliably before any blind click. A single
    # unreadable frame must NOT block the join (it just means "read again"); only
    # a promotion that is positively still up, or a capture that never clears,
    # should pause it.
    state = _promo_state_stable()
    if state is False:
        return True
    if state is True:
        if not dismiss_promo_popup():
            log.warning('Join blocked: promotion is visible but dismissal was not sent')
            return False
        if _promo_state_stable() is False:
            return True
        log.warning('Join blocked: promotion still visible after dismissal')
        return False
    log.warning('Join blocked: promotion visibility stayed unknown after retries; no join clicks sent')
    return False


def join_club_via_coordinates(club_code, ref_id=None):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}
    if ref_id and not has_coordinates("club", CLUB_REF_COORD_STEPS):
        return {"success": False, "error": "Ref ID given but ref_id_field/ref_id_confirm are not in coordinates.json"}
    if not prepare_join_screen():
        return promotion_blocks_join_result()

    try:
        click_coord("club", "search_club_field")
        time.sleep(max(PYAUTO_AFTER_CLUB_STEP_DELAY, 6))

        click_coord("club", "club_id_field")
        time.sleep(0.5)
        type_direct(club_code)
        time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)
        click_coord("club", "club_id_confirm")
        time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

        if ref_id:
            click_coord("club", "ref_id_field")
            time.sleep(0.5)
            type_direct(ref_id)
            time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)
            click_coord("club", "ref_id_confirm")
            time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)
        else:
            log.info("   no ref_id provided; leaving ref field empty")

        click_coord("club", "search_button")
        time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)
        click_coord("club", "join_club_button")
        time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)
        click_coord("club", "join_final_confirm")
        time.sleep(PYAUTO_AFTER_CLUB_FINAL_DELAY)
    except RuntimeError as e:
        return {"success": False, "error": str(e)}

    # ClubGG blocks screen capture on these screens, so the result can't be
    # checked from the screen; report the clicks as done but unverified.
    return {
        "success": True,
        "message": "Join club clicks completed (not verified: ClubGG blocks screen capture after login)",
        "verified": False,
    }


# ── Native-UI (Unity) club join ─────────────────────────
# The Search Club screen is Unity-native UI, NOT the CEF/web login page. Two
# facts verified live on the current build drove this routine:
#   * Unity ignores pyautogui's synthetic virtual-key events, so digits must be
#     sent as hardware SCANCODES via SendInput (a real keyboard works for the
#     same reason; the web login page does accept pyautogui typing, which is why
#     email/password still use type_direct). The SendInput INPUT struct must be
#     the full 40-byte size or Windows silently sends nothing.
#   * The old club-flow image templates no longer match the updated build, so
#     each element is clicked by image match when it matches and otherwise by a
#     window-relative position (which scales with the window).
# Verified screen flow (one bottom button, relabelled per screen):
#   Search Club -> Club ID field -> Confirm(commit) -> [Ref field -> Confirm] ->
#   Search -> club result -> Join -> optional final Confirm.
_CLUBGG_DIGIT_SCANCODES = {"0": 0x0B, "1": 0x02, "2": 0x03, "3": 0x04, "4": 0x05,
                           "5": 0x06, "6": 0x07, "7": 0x08, "8": 0x09, "9": 0x0A}
CLUB_ID_FIELD_FRAC = (0.50, 0.195)
CLUB_REF_FIELD_FRAC = (0.50, 0.317)
CLUB_BOTTOM_BUTTON_FRAC = (0.50, 0.948)


def type_clubgg_digits_scancode(digits):
    """Type digits into a focused Unity field using hardware scancodes."""
    import ctypes
    from ctypes import wintypes
    digits = re.sub(r"\D", "", str(digits))
    if not digits:
        return False
    ulong_ptr = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ulong_ptr)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ulong_ptr)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    KEYEVENTF_SCANCODE, KEYEVENTF_KEYUP, INPUT_KEYBOARD = 0x0008, 0x0002, 1

    def send(scan, up):
        flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0)
        event = _INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=_KEYBDINPUT(0, scan, flags, 0, 0)))
        return ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))

    ok = True
    for ch in digits:
        scan = _CLUBGG_DIGIT_SCANCODES[ch]
        ok = bool(send(scan, False)) and ok
        time.sleep(0.04)
        ok = bool(send(scan, True)) and ok
        time.sleep(0.13)
    return ok


def _club_field_text(center_frac):
    """OCR the one-line field band centred on center_frac; '' if capture fails."""
    force_foreground_window(find_clubgg_hwnd())
    time.sleep(0.3)
    image = capture_clubgg_window_image()
    if image is None:
        return ""
    cy = center_frac[1]
    band = image.crop((0, int(image.height * (cy - 0.035)), image.width,
                       int(image.height * (cy + 0.035))))
    return re.sub(r"\s+", "", run_windows_ocr_on_pil_image(band) or "")


def _click_club_bottom(images, label, timeout=8):
    """Click a bottom action button (Confirm/Search/Join) by image, else by its
    window-relative position (the button sits at the same spot each screen)."""
    name, loc = find_and_click_any_image(images, timeout=timeout, confidence=0.65,
                                         base_dir=CLUB_SCREENSHOTS_DIR)
    if loc:
        log.info("   clicked %s by image (%s)", label, name)
        return True
    return click_relative_to_clubgg(*CLUB_BOTTOM_BUTTON_FRAC, label)


def enter_club_number_native(center_frac, field_images, digits, label):
    """Focus a Unity numeric field and scancode-type digits, verifying by OCR.

    Clicking the field toggles its on-screen keypad, so the focus state is not
    always known up front; verify the value landed and retry (re-click + retype)
    if it did not."""
    digits = re.sub(r"\D", "", str(digits))
    if not digits:
        return False
    for attempt in range(1, 4):
        name, loc = find_and_click_any_image(field_images, timeout=4, confidence=0.65,
                                             base_dir=CLUB_SCREENSHOTS_DIR)
        if loc:
            log.info("   focused %s by image (%s)", label, name)
        else:
            click_relative_to_clubgg(center_frac[0], center_frac[1], label + " field")
        time.sleep(0.8)
        force_foreground_window(find_clubgg_hwnd())
        time.sleep(0.2)
        type_clubgg_digits_scancode(digits)
        time.sleep(0.6)
        seen = _club_field_text(center_frac)
        # ClubGG auto-formats the Ref ID in the field with a dash (62060428 ->
        # "6206-0428"), so compare on DIGITS ONLY — a raw substring check fails on
        # the dash and wrongly wipes a correctly-entered field, then the whole
        # join aborts before Confirm. Club ID has no dash so this is a no-op there.
        if digits in re.sub(r"\D", "", seen):
            log.info("   %s entered and verified (%s)", label, digits)
            return True
        log.warning("   %s not confirmed in field (OCR=%r); retry %d/3",
                    label, seen[:40], attempt)
    return False


def join_club_native_ui(club_code, ref_id=None):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}
    # Defensive, idempotent re-pin: the native Club ID / Ref / Search fields are
    # small targets where coordinate drift misses. A no-op if already pinned.
    ensure_clubgg_window_size()
    if not prepare_join_screen():
        return promotion_blocks_join_result()
    club_code = re.sub(r"\D", "", str(club_code))
    ref_digits = re.sub(r"\D", "", str(ref_id or ""))

    if not open_search_club_from_home():
        return {"success": False, "error": "Could not open Search Club from home",
                "clicks_completed": False}
    time.sleep(max(PYAUTO_AFTER_CLUB_STEP_DELAY, 4))

    if not enter_club_number_native(CLUB_ID_FIELD_FRAC, CLUB_ID_FIELD_IMAGES, club_code, "Club ID"):
        return {"success": False, "error": "Club ID could not be entered/verified",
                "clicks_completed": False}
    # Commit the Club ID first — touching the Ref field before confirming clears it.
    _click_club_bottom(CLUB_ID_CONFIRM_IMAGES, "Confirm Club ID")
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    if ref_digits:
        if not enter_club_number_native(CLUB_REF_FIELD_FRAC, CLUB_REF_ID_FIELD_IMAGES, ref_digits, "Ref ID"):
            return {"success": False, "error": "Ref ID could not be entered/verified",
                    "clicks_completed": False}
        _click_club_bottom(CLUB_ID_CONFIRM_IMAGES, "Confirm Ref ID")
        time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)
    else:
        log.info("   no ref_id provided; leaving ref field empty")

    _click_club_bottom(CLUB_SEARCH_IMAGES, "Search")
    time.sleep(max(PYAUTO_AFTER_CLUB_STEP_DELAY, 3))

    _click_club_bottom(CLUB_JOIN_IMAGES, "Join")
    time.sleep(PYAUTO_AFTER_CLUB_STEP_DELAY)

    # A final confirmation dialog may or may not appear depending on the club.
    _click_club_bottom(CLUB_FINAL_CONFIRM_IMAGES, "final confirm")
    time.sleep(PYAUTO_AFTER_CLUB_FINAL_DELAY)

    return {"success": True, "verified": False,
            "message": "Join club clicks completed via native UI (scancode entry)"}


def _lobby_shows_club_code(club_code):
    """True if the home lobby's current view shows this club_code (OCR)."""
    code = re.sub(r"\D", "", str(club_code))
    if not code:
        return False
    force_foreground_window(find_clubgg_hwnd())
    time.sleep(0.35)
    image = capture_clubgg_window_image()
    if image is None:
        return False
    return code in re.sub(r"\D", "", run_windows_ocr_on_pil_image(image) or "")


def swipe_lobby_carousel():
    """Swipe the home club carousel left to bring the next club card into view."""
    region = get_clubgg_region()
    if not region:
        return False
    left, top, width, height = region
    y = int(top + height * 0.40)
    focus_clubgg_window()
    pyautogui.moveTo(int(left + width * 0.80), y)
    time.sleep(0.1)
    pyautogui.dragTo(int(left + width * 0.20), y, duration=0.45)
    time.sleep(0.8)
    return True


def confirm_join_in_lobby(club_code, max_swipes=8):
    """Confirm a join by finding the club_code on a lobby club card.

    The join rides a persistent socket that neither MITM (HTTP-only) nor the
    update-broken native decoder can read, so the club's presence in the
    account's OWN lobby is the membership signal. The check is club_code-specific
    (not "something changed"), and the carousel is swiped to find the card so the
    number of joined clubs does not matter. A freshly joined club shows first, so
    this usually confirms with zero swipes."""
    code = re.sub(r"\D", "", str(club_code))
    if not code:
        return {"confirmed": False, "reason": "no club_code"}
    for i in range(max_swipes + 1):
        if _lobby_shows_club_code(code):
            return {"confirmed": True, "swipes": i,
                    "message": f"Club {code} present on a lobby card (after {i} swipe(s))",
                    "evidence": [{"source": "lobby_vision", "club_code": code, "swipes": i}]}
        if i < max_swipes:
            swipe_lobby_carousel()
    return {"confirmed": False, "swipes": max_swipes,
            "reason": f"Club {code} not found on any lobby card after {max_swipes} swipes"}


def enter_existing_club_via_pyautogui(club_code, ref_id=None):
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}
    if not any_screenshot_exists(CLUB_ENTER_IMAGES, base_dir=CLUB_SCREENSHOTS_DIR):
        return {"success": False, "error": "Enter Club screenshot missing (capture screenshots/club/btn_enter_club.png)"}

    open_result = open_club_search_by_code(club_code, ref_id=ref_id)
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
        log.warning("Nickname input image not found; clicking expected nickname field position")
        click_relative_to_clubgg(0.50, 0.38, "nickname input")
    paste_or_type(nickname, clear=False)


def enter_verification_code(code):
    if clubgg_is_focused():
        log.info("   ClubGG is focused; typing verification code into current field")
        for d in code:
            pyautogui.typewrite(d)
            time.sleep(0.2)
        time.sleep(2)
        if image_visible("btn_use-password.png", confidence=0.65):
            log.info("   Verification auto-advanced after focused typing")
            return
        log.warning("   Focused typing did not advance; clicking first code box and retrying")

    code_input = locate_image("input_code.png", timeout=5, confidence=0.65)
    if code_input:
        click_left_side_of_box(code_input)
        log.info("   PyAutoGUI clicked left side of first verification-code box (input_code.png)")
        time.sleep(0.4)
    else:
        log.warning("Verification-code input image not found; clicking expected code box position")
        if not click_relative_to_clubgg(0.41, 0.31, "first verification-code box"):
            focus_clubgg_window()

    for d in code:
        pyautogui.typewrite(d)
        time.sleep(0.2)


def enter_login_verification_code(code, force_refocus=False):
    if clubgg_is_focused() and not force_refocus:
        log.info("   ClubGG is focused; typing login verification code into current field")
        for d in code:
            pyautogui.typewrite(d)
            time.sleep(0.2)
        return

    if focus_first_login_verification_code_box():
        time.sleep(0.4)
    else:
        focus_clubgg_window()

    for d in code:
        pyautogui.typewrite(d)
        time.sleep(0.2)


def focus_first_login_verification_code_box():
    if USE_COORDINATES and has_coordinates('login', ['login_code_first_box']):
        click_coord('login', 'login_code_first_box')
        return True
    code_input = None
    if os.path.isfile(resolve_screenshot_path("input_code_login.png", base_dir=LOGIN_SCREENSHOTS_DIR)):
        code_input = locate_image("input_code_login.png", timeout=5, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
    if not code_input:
        code_input = locate_image("input_code.png", timeout=5, confidence=0.65)
    if code_input:
        click_left_side_of_box(code_input)
        log.info("   PyAutoGUI clicked left side of first login verification-code box (input_code.png)")
        return True
    else:
        log.warning("Login verification-code input image not found; clicking expected code box position")
        if not click_relative_to_clubgg(0.41, 0.31, "first login verification-code box"):
            focus_clubgg_window()
            return False
        return True


def click_verify_button():
    if USE_COORDINATES and has_coordinates('login', ['login_verify_button']):
        click_coord('login', 'login_verify_button')
        return True
    if find_and_click_image("btn_verify.png", timeout=8):
        log.info("   PyAutoGUI clicked Verify button (btn_verify.png)")
        return True
    log.warning("Verify button image not found; clicking expected Verify button position")
    if click_relative_to_clubgg(0.50, 0.47, "Verify button"):
        return True
    pyautogui.press("enter")
    log.warning("Verify button fallback position unavailable; pressed Enter")
    return False


def click_dont_show_again_if_visible():
    if not CLICK_DONT_SHOW_AGAIN:
        return False
    time.sleep(2)
    if find_and_click_image("dont_show_again.png", timeout=4, confidence=0.82):
        log.info("   PyAutoGUI clicked Don't show this again")
        return True
    else:
        log.info("   Don't show this again prompt not visible")
        return False


def click_dont_ask_again_on_device_if_visible():
    if not CLICK_DONT_SHOW_AGAIN:
        return False
    if USE_COORDINATES and has_coordinates('login', ['dont_ask_again_checkbox']):
        click_coord('login', 'dont_ask_again_checkbox')
        return True
    if find_and_click_image(
        "checkbox_dont_ask_again_device.png",
        timeout=4,
        confidence=0.72,
        base_dir=LOGIN_SCREENSHOTS_DIR,
    ):
        log.info("   clicked Don't ask again on this device before waiting for login code")
        return True
    log.info("   checkbox not visible before login code wait")
    return False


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
            pyautogui.click(x, y)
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


def register_via_pyautogui(animator):
    """Last-resort fallback when CDP isn't reachable."""
    if not PYAUTOGUI_OK:
        return {"success": False, "error": "pyautogui unavailable"}

    log.warning("⚠️ Falling back to PyAutoGUI image clicks (likely blocked by WebView2)")
    email_addr = animator["email"]
    email_pass = animator.get("email_password")
    nickname = generate_unique_nickname(animator)
    password = get_account_password(animator)
    if not password:
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    try:
        click_required("btn_join.png", "Join button", timeout=15)
        wait_for_image_gone("btn_join.png", "Join screen", timeout=6)
        log.info(f"   Waiting {PYAUTO_AFTER_JOIN_DELAY:.1f}s for email page to settle")
        time.sleep(PYAUTO_AFTER_JOIN_DELAY)
        enter_email(email_addr)
        log.info(f"   Waiting {PYAUTO_AFTER_EMAIL_PASTE_DELAY:.1f}s before clicking Next")
        time.sleep(PYAUTO_AFTER_EMAIL_PASTE_DELAY)
        click_required("btn_next.png", "Next button after email", timeout=8)
        time.sleep(PYAUTO_AFTER_NEXT_DELAY)

        status_result = update_registration_status(animator["id"], "pending_verification")
        if not status_result.get("success"):
            log.warning(f"Dashboard status update failed: {status_result.get('error', status_result)}")
        code = wait_for_code_any_source(animator["id"], email_addr, email_pass, timeout=VERIFICATION_CODE_TIMEOUT_SECONDS)
        if not code:
            mark_verification_timeout(animator, VERIFICATION_CODE_TIMEOUT_SECONDS)
            return {
                "success": False,
                "error": f"No verification code received within {VERIFICATION_CODE_TIMEOUT_SECONDS}s",
                "error_code": "verification_timeout",
            }

        if MANUAL_CODE_ENTRY:
            wait_for_manual_code_entry(code)
            log.info(f"   Manual code entered; waiting {PYAUTO_AFTER_MANUAL_CODE_DELAY:.1f}s before Use password")
            time.sleep(PYAUTO_AFTER_MANUAL_CODE_DELAY)
        else:
            enter_verification_code(code)
            if image_visible("btn_use-password.png", confidence=0.65):
                log.info("   Use password button visible after code entry; skipping Verify click")
            else:
                click_verify_button()
            time.sleep(3)
        click_required("btn_use-password.png", "Use password button", timeout=8)
        time.sleep(1)
        enter_password_fields(password)
        click_required("btn_next.png", "Next button after password", timeout=8)
        time.sleep(3)
        enter_nickname(nickname)
        click_required("btn_next.png", "Next button after nickname", timeout=8)
        time.sleep(2)
        click_required("btn_skip.png", "Skip button", timeout=8)
        time.sleep(2)
        click_required("checkbox_terms.png", "terms checkbox", timeout=8)
        click_required("btn_confirm.png", "Confirm button", timeout=8)
        time.sleep(3)
        click_dont_show_again_if_visible()
        player_id = None
        if click_me_button_if_visible():
            player_id = scrape_player_id_from_me_screen()

        return {
            "success": True,
            "clubgg_username": nickname,
            "clubgg_password": password,
            "clubgg_player_id": player_id,
        }
    except Exception as e:
        log.error(f"PyAutoGUI fallback error: {e}")
        return {"success": False, "error": str(e)}


# ── Process one animator ────────────────────────────────
def process_animator(animator_id):
    detail = api_get("get-task", {"id": animator_id})
    if not detail.get("success"):
        log.error(f"Could not fetch animator {animator_id}")
        return
    animator = detail["task"]
    created_at = parse_timestamp(animator.get("created_at"))
    if not PROCESS_EXISTING_PENDING and BOT_STARTED_AT and created_at and created_at <= BOT_STARTED_AT:
        log.info(f"⏩ Skipping {animator['name']} — created before this bot session")
        return
    if not is_pending_status(animator.get("registration_status", "")):
        log.info(f"⏩ Skipping {animator['name']} — not pending")
        return
    if not animator.get("email"):
        log.warning(f"{animator['name']}: missing email address")
        return
    if not get_account_password(animator):
        log.warning(f"{animator['name']}: missing required dashboard ClubGG/GGPass password")
        log_missing_password_context(animator)
        return

    stats["total_attempts"] += 1

    for attempt in range(1, MAX_RETRIES + 1):
        log.info(f"━━ Attempt {attempt}/{MAX_RETRIES} for {animator['name']} ━━")

        if not launch_clubgg_with_cdp(animator):
            log.error("Cannot launch ClubGG — aborting")
            break

        cdp_ready = wait_for_cdp_endpoint()
        result = None

        if cdp_ready:
            result = register_via_cdp(animator)
        elif not DISABLE_PYAUTOGUI_FALLBACK:
            time.sleep(5)  # let UI render
            result = register_via_pyautogui(animator)
        else:
            result = {"success": False, "error": "CDP not reachable and fallback disabled"}

        if result and result.get("success"):
            complete_result = api_post("complete-registration", {
                "animator_id": animator["id"],
                "clubgg_username": result.get("clubgg_username"),
                "clubgg_password": result.get("clubgg_password"),
                "clubgg_player_id": result.get("clubgg_player_id"),
            })
            if not complete_result.get("success"):
                log.warning(f"Dashboard complete-registration failed: {complete_result.get('error', complete_result)}")
                update_registration_status(animator["id"], "registered")
            post_join_result = maybe_join_club_after_registration(animator)
            post_session_result = handle_post_registration_session(animator, post_join_result)
            final_join_result = post_session_result.get("club_result", post_join_result)
            logout_result = post_session_result.get("logout_result", {})
            stats["registered"] += 1
            log.info(f"✅ {animator['name']}: registered (total: {stats['registered']})")
            if final_join_result.get("attempted"):
                log.info(
                    f"{animator['name']}: post-registration club action finished with status "
                    f"{final_join_result.get('club_join_status', 'unknown')}"
                )
            else:
                log.info(f"{animator['name']}: no join trigger arrived during the post-registration wait window")
            if logout_result.get("success"):
                log.info(f"{animator['name']}: session closed after registration flow")
            else:
                log.warning(f"{animator['name']}: session close reported an issue ({logout_result.get('error', 'unknown error')})")
            log.info("Waiting for next pending animator...")
            return
        if result and result.get("error_code") == "verification_timeout":
            log.warning(f"{animator['name']}: registration stopped after verification timeout; waiting for dashboard retry")
            kill_clubgg()
            time.sleep(3)
            return
        else:
            log.error(f"❌ {animator['name']}: {result.get('error') if result else 'unknown'}")
            kill_clubgg()
            time.sleep(5)

    stats["failed"] += 1
    log.error(f"💀 {animator['name']}: all {MAX_RETRIES} attempts failed")


# ── Polling fallback ────────────────────────────────────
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
                    log.info(f"🔄 Poll: {len(new_tasks)} NEW pending task(s)")
                for t in new_tasks:
                    task_queue.put(t["id"])
        except Exception as e:
            log.warning(f"Poll error: {e}")
        time.sleep(POLL_INTERVAL)


# ── Main ────────────────────────────────────────────────
def main():
    global BOT_STARTED_AT
    enable_windows_dpi_awareness()
    ensure_windows_admin()

    log.info("=" * 60)
    log.info("🤖 ClubGG Registration Bot — CDP Edition")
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
        log.error("❌ Missing API_BASE_URL or API_KEY in .env")
        sys.exit(1)
    if not PLAYWRIGHT_OK:
        log.error("❌ Playwright is required. Run: pip install playwright && playwright install chromium")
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
                log.info(f"📋 Queued {len(existing_tasks)} pre-existing pending animator(s) for processing")
            else:
                for t in existing_tasks:
                    known_ids.add(t["id"])
                log.info(f"📋 Ignoring {len(known_ids)} pre-existing animator(s) — only NEW ones will be processed")
    except Exception:
        pass

    send_worker_heartbeat()
    log.info("💓 Heartbeat sent")
    threading.Thread(target=worker_heartbeat_loop, daemon=True).start()
    log.info(f"Worker heartbeat loop started ({BOT_HEARTBEAT_INTERVAL:g}s)")

    if SUPABASE_URL:
        threading.Thread(target=realtime_listener, args=(known_ids, started_at), daemon=True).start()
        log.info("⚡ Realtime listener started")
    threading.Thread(target=poll_fallback, args=(known_ids, started_at), daemon=True).start()
    log.info("🔄 Poll fallback started")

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
            log.info("👋 Stopped by user")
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


def perform_registration(animator, registration_context=None):
    if not animator:
        return {"success": False, "error": "Missing animator data"}
    if not animator.get("email"):
        return {"success": False, "error": "Missing email address"}
    if not get_account_password(animator):
        log_missing_password_context(animator)
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    stats["total_attempts"] += 1

    for attempt in range(1, MAX_RETRIES + 1):
        log.info(f"â”â” Attempt {attempt}/{MAX_RETRIES} for {animator['name']} â”â”")
        if not launch_clubgg_with_cdp(animator):
            return {"success": False, "error": "Cannot launch ClubGG"}

        cdp_ready = wait_for_cdp_endpoint()
        result = None
        if cdp_ready:
            result = register_via_cdp(animator)
        elif not DISABLE_PYAUTOGUI_FALLBACK:
            time.sleep(5)
            result = register_via_pyautogui(animator)
        else:
            result = {"success": False, "error": "CDP not reachable and fallback disabled"}

        if result and result.get("success"):
            complete_result = api_post("complete-registration", {
                "animator_id": animator["id"],
                "clubgg_username": result.get("clubgg_username"),
                "clubgg_password": result.get("clubgg_password"),
                "clubgg_player_id": result.get("clubgg_player_id"),
            })
            if not complete_result.get("success"):
                log.warning(f"Dashboard complete-registration failed: {complete_result.get('error', complete_result)}")
                update_registration_status(animator["id"], "registered")
            post_join_result = maybe_join_club_after_registration(animator, registration_context)
            post_session_result = handle_post_registration_session(animator, post_join_result)
            final_join_result = post_session_result.get("club_result", post_join_result)
            logout_result = post_session_result.get("logout_result", {})
            stats["registered"] += 1
            log.info(f"âœ… {animator['name']}: registered (total: {stats['registered']})")
            if final_join_result.get("attempted"):
                log.info(
                    f"{animator['name']}: post-registration club action finished with status "
                    f"{final_join_result.get('club_join_status', 'unknown')}"
                )
            else:
                log.info(f"{animator['name']}: no join trigger arrived during the post-registration wait window")
            if logout_result.get("success"):
                log.info(f"{animator['name']}: session closed after registration flow")
            else:
                log.warning(f"{animator['name']}: session close reported an issue ({logout_result.get('error', 'unknown error')})")
            log.info("Waiting for next pending task...")
            return {
                "success": True,
                "clubgg_username": result.get("clubgg_username"),
                "clubgg_password": result.get("clubgg_password"),
                "clubgg_player_id": result.get("clubgg_player_id"),
                "club_join_attempted": final_join_result.get("attempted", False),
                "club_join_status": final_join_result.get("club_join_status"),
                "club_join_error": final_join_result.get("club_join_error"),
                "club_id": final_join_result.get("club_id"),
                "club_code": final_join_result.get("club_code"),
                "club_name": final_join_result.get("club_name"),
                "session_active": logout_result.get("session_active", False),
                "worker_status": logout_result.get("worker_status", "idle"),
                "login_status": logout_result.get("login_status", "logged_out"),
                "logout_success": logout_result.get("success", False),
                "logout_reason": logout_result.get("logout_reason"),
                "followup_action": post_session_result.get("followup_action"),
            }

        log.error(f"âŒ {animator['name']}: {result.get('error') if result else 'unknown'}")
        kill_clubgg()
        time.sleep(5)
        if result and result.get("error_code") == "verification_timeout":
            log.warning(f"{animator['name']}: registration stopped after verification timeout; waiting for dashboard retry")
            kill_clubgg()
            time.sleep(3)
            return result

    stats["failed"] += 1
    return {"success": False, "error": f"All {MAX_RETRIES} registration attempts failed"}


def login_form_still_visible():
    return any(
        image_visible(name, confidence=0.65, base_dir=LOGIN_SCREENSHOTS_DIR)
        for name in ("btn_signin.png", "input_login_email.png", "input_login_password.png")
    )


def login_verification_image_visible(login_name, generic_name, confidence=0.80):
    login_path = os.path.join(LOGIN_SCREENSHOTS_DIR, login_name)
    if os.path.isfile(login_path):
        return image_visible(login_name, confidence=confidence, base_dir=LOGIN_SCREENSHOTS_DIR)
    return image_visible(generic_name, confidence=confidence)


def login_verification_screen_visible(confidence=0.80):
    code_visible = login_verification_image_visible("input_code_login.png", "input_code.png", confidence=confidence)
    verify_visible = login_verification_image_visible("btn_verify_login.png", "btn_verify.png", confidence=confidence)
    return code_visible and verify_visible


def inactive_account_status_visible():
    return image_visible(
        "inactive_account_status.png",
        confidence=0.75,
        base_dir=LOGIN_SCREENSHOTS_DIR,
    )


def dismiss_inactive_account_status_if_visible():
    if find_and_click_image(
        "btn_inactive_account_ok.png",
        timeout=3,
        confidence=0.72,
        base_dir=LOGIN_SCREENSHOTS_DIR,
    ):
        log.info("   Dismissed inactive account status prompt")
        return True
    log.info("   Inactive account OK button not visible")
    return False


def account_banned_result():
    log.warning("Inactive account status detected")
    dismiss_inactive_account_status_if_visible()
    return {
        "success": False,
        "error": "Account is inactive or suspended",
        "error_code": "account_banned",
    }


def login_verification_prompt_visible():
    code_confidence = 0.72
    if not os.path.isfile(resolve_screenshot_path("input_code_login.png", base_dir=LOGIN_SCREENSHOTS_DIR)):
        code_confidence = 0.82
    code_visible = login_verification_image_visible("input_code_login.png", "input_code.png", confidence=code_confidence)
    if not code_visible:
        return False

    if login_form_still_visible():
        return False

    verify_visible = login_verification_image_visible("btn_verify_login.png", "btn_verify.png", confidence=0.72)
    if verify_visible:
        log.info("   Login verification prompt visible by code input and verify button")
    else:
        log.info("   Login verification prompt visible by code input")
    return True


def login_verification_screen_still_visible(timeout=3):
    start = time.time()
    stable_hits = 0
    while time.time() - start < timeout:
        if login_verification_screen_visible(confidence=0.80):
            stable_hits += 1
            if stable_hits >= 2:
                return True
        else:
            stable_hits = 0
        time.sleep(0.8)
    return False


def detect_login_verification_required(timeout=10):
    start = time.time()
    stable_hits = 0
    while time.time() - start < timeout:
        if clubgg_capture_blocked():
            log.info("   ClubGG is blocking screen capture (past the login screens) before verification was confirmed")
            return False, "ClubGG moved past the login screens"
        me_visible = image_visible("btn_me.png", confidence=0.65)
        membership_visible = image_visible("get_membership.png", confidence=0.65)
        if me_visible and membership_visible:
            log.info("   logged-in home indicators became visible before verification was confirmed")
            return False, "Logged-in home indicators became visible"

        if login_form_still_visible():
            stable_hits = 0
            time.sleep(1)
            continue

        if login_verification_prompt_visible():
            stable_hits += 1
            if stable_hits >= 3:
                log.info("   Login verification prompt stable, requesting dashboard code")
                return True, "Login requires verification code"
            log.info("   verification prompt not stable yet")
        else:
            stable_hits = 0
        time.sleep(1)
    return False, "No login verification checkpoint detected"


def logged_in_home_on_screen():
    """OCR check for the ClubGG home lobby, used only as a fallback for a
    RESUMED/auto-login session, which emits no fresh auth handshake so MITM
    cannot confirm it. Requires two strong, unique lobby markers (the Search
    Club entry and the Create Club card) that the sign-in page never shows and a
    centred promo pop-up cannot both cover, so a stale/partial frame or a promo
    cannot false-positive."""
    force_foreground_window(find_clubgg_hwnd())
    time.sleep(0.3)
    image = capture_clubgg_window_image()
    if image is None:
        return False
    text = re.sub(r"[^a-z]", "", (run_windows_ocr_on_pil_image(image) or "").lower())
    return "searchclub" in text and "createclub" in text


def detect_logged_in_home(timeout=15):
    start = time.time()
    stable_hits = 0
    while time.time() - start < timeout:
        if USE_MITMPROXY:
            result = read_proxy_verification("login")
            if result.get("success"):
                return True, "Login confirmed by application API"
            time.sleep(0.25)
            continue
        # Capture protection alone says nothing about authentication.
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
        else:
            stable_hits = 0

        if image_visible("btn_join.png", confidence=0.65):
            return False, "Join button visible; session is not logged in automatically"
        log.info("   home not confirmed yet; continuing wait")
        time.sleep(1)
    # Fallback for a resumed/auto-login session: no fresh MITM auth handshake is
    # emitted on resume, so accept a confident on-screen home lobby instead.
    if USE_MITMPROXY and logged_in_home_on_screen():
        return True, "Logged-in home lobby confirmed on screen (resumed session)"
    return False, "Could not confirm logged-in home screen"


def current_clubgg_session_ready(timeout=4):
    focus_clubgg_window()

    success, message = detect_logged_in_home(timeout=timeout)
    if success:
        return True, message

    if USE_MITMPROXY:
        return False, "Login unconfirmed: no application API confirmation"

    return False, message or "No explicit live session confirmation"


def perform_login(animator):
    if not animator:
        return {"success": False, "error": "Missing animator data"}
    if not animator.get("email"):
        return {"success": False, "error": "Missing email address"}
    if not get_account_password(animator):
        log_missing_password_context(animator)
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    for attempt in range(1, MAX_RETRIES + 1):
        log.info(f"â”â” Login attempt {attempt}/{MAX_RETRIES} for {animator['name']} â”â”")
        if not launch_clubgg_with_cdp(animator):
            return {"success": False, "error": "Cannot launch ClubGG"}

        if not USE_MITMPROXY:
            wait_for_cdp_endpoint()
        time.sleep(8)
        success, message = detect_logged_in_home(timeout=12)
        if success:
            log.info(f"âœ… {animator['name']}: login confirmed ({message})")
            kill_clubgg()
            time.sleep(3)
            return {"success": True, "message": message}

        log.warning(f"{animator['name']}: login not confirmed ({message})")
        kill_clubgg()
        time.sleep(5)

    return {"success": False, "error": "Session did not reach logged-in home screen"}


def ensure_clean_native_login_state(animator):
    """Clear any prior saved ClubGG session before a fresh login.

    ClubGG persists a Vuplex auto-login session; if a previous account is still
    saved, the next launch auto-resumes that account's home screen and the Sign
    In screen never appears, so the login hangs waiting for it. Wiping the native
    auto-login state first guarantees the launch lands on Sign In. This runs only
    once we have already decided to log in fresh - the reuse-active-session path
    in the task handler short-circuits before perform_login_v2 is ever called."""
    if find_clubgg_hwnd() or clubgg_window_process_id():
        log.info(f"{animator.get('name')}: closing an existing ClubGG before fresh login")
        kill_clubgg()
        wait_for_clubgg_window_closed(timeout=8)
    from native_logout import reset as reset_native_login
    result = reset_native_login(os.path.join(SCRIPT_DIR, 'ops', 'native_logout_archive'))
    if result.get('success'):
        log.info(f"{animator.get('name')}: cleared prior ClubGG session; login will start at Sign In")
    else:
        log.warning(f"{animator.get('name')}: prior ClubGG session not cleared ({result.get('error')})")
    return result


def perform_login_v2(animator):
    if not animator:
        return {"success": False, "error": "Missing animator data"}
    if not animator.get("email"):
        return {"success": False, "error": "Missing email address"}
    if not get_account_password(animator):
        log_missing_password_context(animator)
        return {"success": False, "error": "Missing dashboard ClubGG/GGPass password"}

    if RESET_NATIVE_SESSION_BEFORE_LOGIN:
        ensure_clean_native_login_state(animator)

    for attempt in range(1, MAX_RETRIES + 1):
        log.info(f"Login attempt {attempt}/{MAX_RETRIES} for {animator['name']}")
        if not launch_clubgg_with_cdp(animator):
            return {"success": False, "error": "Cannot launch ClubGG"}

        if not USE_MITMPROXY:
            wait_for_cdp_endpoint()
        time.sleep(5)
        success, message = detect_logged_in_home(timeout=8)
        if success:
            log.info(f"{animator['name']}: login confirmed ({message})")
            promotion = settle_post_login_promotion()
            return {**verified_login_result(), 'promotion': promotion, 'ui_ready': promotion['verified']}
        if inactive_account_status_visible():
            log.warning(f"{animator['name']}: stopping login without retry")
            return account_banned_result()

        log.info(f"{animator['name']}: auto-login not confirmed ({message}); attempting sign-in flow")
        if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
            kill_clubgg()
            time.sleep(5)
            return {"success": False, "error": "Login screenshots required but PyAutoGUI fallback is unavailable"}

        if USE_COORDINATES and has_coordinates("login", LOGIN_COORD_STEPS):
            result = login_via_coordinates(animator)
        else:
            result = login_via_pyautogui(animator)
        if result.get("success"):
            result = verified_login_result(result)
        if result.get("success"):
            log.info(f"{animator['name']}: login confirmed ({result.get('message')})")
            result['promotion'] = settle_post_login_promotion()
            result['ui_ready'] = result['promotion']['verified']
            return result
        if result.get("error_code") == "account_banned":
            log.warning(f"{animator['name']}: stopping login without retry")
            kill_clubgg()
            time.sleep(3)
            return result
        if result.get("error_code") == "login_verification_required":
            log.info(
                f"{animator['name']}: verification required detected; "
                "returning to dashboard flow without retry"
            )
            log.info(f"{animator['name']}: verification required; keeping ClubGG open for dashboard code entry")
            return result
        if result.get("error_code") in ("login_verification_timeout", "login_verification_failed"):
            log.warning(f"{animator['name']}: login not confirmed ({result.get('error')})")
            kill_clubgg()
            time.sleep(5)
            return result

        if inactive_account_status_visible():
            log.warning(f"{animator['name']}: stopping login without retry")
            result = account_banned_result()
            kill_clubgg()
            time.sleep(3)
            return result

        log.warning(f"{animator['name']}: login not confirmed ({result.get('error')})")
        log.info('Keeping ClubGG open for inspection; no automatic login restart')
        return result

    return {**verified_login_result(), "error": "Login attempts ended without current authentication evidence"}


def animator_session_expected_active(animator):
    return (
        str(animator.get("login_status") or "").strip().lower() == "logged_in"
        or bool(animator.get("session_active"))
        or str(animator.get("worker_status") or "").strip().lower() in {"logged_in", "joining_club", "in_club"}
    )


def ensure_session_for_club_task(animator, action_label):
    if not session_belongs_to(animator):
        restore_authenticated_session(animator)
    if not session_belongs_to(animator):
        if clubgg_window_process_id():
            return {'success': False, 'error_code': 'session_owner_unconfirmed',
                    'error': 'Open ClubGG session could not be linked to this account. Run a fresh dashboard login before joining; the open application was preserved.'}
        log.info("Session ownership is not confirmed for this animator; starting its login")
        return perform_login_v2(animator)
    ready, message = current_clubgg_session_ready(timeout=4)
    if ready:
        log.info(f"{animator['name']}: reusing existing session for {action_label} ({message})")
        return {"success": True, "reused": True, "message": message}

    verification_blocking = login_verification_screen_still_visible(timeout=2)
    if animator_session_expected_active(animator):
        log.warning(
            f"{animator['name']}: dashboard says session is active, but live session was not confidently detected "
            f"before {action_label}; preserving the application for inspection"
        )

    if verification_blocking:
        return {
            "success": False,
            "error": f"ClubGG is waiting on a verification prompt before {action_label}",
            "error_code": "session_verification_required",
        }

    return {'success': False, 'error_code': 'session_not_ready',
            'error': f'Existing account session is not ready for {action_label}; no automatic relaunch was performed'}


def perform_join_club(animator, task):
    target = extract_join_club_target(task)
    if not target:
        return {"success": False, "error": "Missing explicit club_code in saved club payload"}

    session_result = ensure_session_for_club_task(animator, "join_club")
    if not session_result.get("success"):
        return {"success": False, "verified": False, "verification_status": "unconfirmed",
                "club_join_status": "unconfirmed", "session_active": False,
                "login_status": session_result.get("login_status", "unconfirmed"),
                "error_code": session_result.get("error_code", "session_unconfirmed"),
                "error": f"Could not prepare session before join_club: {session_result.get('error')}"}

    if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
        return {"success": False, "error": "join_club currently requires PyAutoGUI screenshots"}

    target_kind = "manual" if target.get("manual_club_override") and target.get("manual_club_id") else "saved"
    log.info(
        f"{animator['name']}: using {target_kind} club target "
        f"club_code={target.get('club_code')} ref_id={target.get('ref_id') or ''}"
    )
    if target.get("manual_club_override") and target.get("manual_club_id"):
        log.info(
            f"{animator['name']}: using manual club override "
            f"club_code={target.get('club_code')} ref_id={target.get('ref_id') or ''}"
        )

    traffic_since = time.time()
    capture = None
    capture_result = None
    if NATIVE_CAPTURE_ENABLED:
        capture = NativeCapture(target["club_code"], _native_session_id, traffic_since, NATIVE_EVENTS_PATH)
        ready = capture.start()
        if not ready.get("success"):
            # Native netsh capture is a *redundant* evidence source that only runs
            # on one validated ClubGG build; a client auto-update breaks it. It must
            # never block the join itself, because MITM-decrypted traffic
            # (wait_for_join_evidence -> read_proxy_verification("join")) verifies
            # the join independently of the native decoder. So drop to best-effort:
            # log the reason, skip native capture, and proceed to click + verify.
            log.warning(
                "Native capture unavailable (%s); continuing with MITM-only join verification",
                ready.get("error", "unknown"),
            )
            capture = None
    try:
        # Drive the join by IMAGE DETECTION (locate each element, focus it,
        # click), the same approach proven on login. The fixed-coordinate path
        # is abandoned for the join: its search/join/final steps all shared one
        # stale point (147,735) and the club-id field coordinate missed, so the
        # field never got focused and the typed Club ID was lost ("it doesn't
        # enter the club id and jumps to confirm"). Image match finds the Club
        # ID field and focuses it before typing, keeps the operator-confirmed
        # order (club id -> confirm/save -> ref id -> its confirm -> search ->
        # join -> final confirm), and falls back to window-relative positions
        # (which scale with the window) rather than absolute pixels. The Search
        # Club screen is Unity-native, so digits go in as hardware scancodes
        # (join_club_native_ui), not pyautogui virtual-key typing.
        join_result = join_club_native_ui(target["club_code"], ref_id=target.get("ref_id"))
        if capture is not None:
            # Keep collecting delayed server replies before flushing the trace.
            time.sleep(JOIN_VERIFICATION_TIMEOUT)
    except Exception as exc:
        join_result = {"success": False, "error": str(exc)}
    finally:
        if capture is not None:
            capture_result = capture.stop()
    # Verify the join. It rides a persistent socket that neither MITM (HTTP-only)
    # nor the update-broken native decoder can read, so the PRIMARY signal is the
    # target club appearing on one of the account's own lobby cards
    # (confirm_join_in_lobby, which swipes the carousel to find the specific
    # club_code regardless of how many clubs the account is in). Traffic evidence
    # is kept only as a fallback for if the native decoder is ever remapped.
    if join_result.get("success"):
        lobby = confirm_join_in_lobby(target["club_code"])
        if lobby.get("confirmed"):
            log.info(f"{animator['name']}: join confirmed by lobby ({lobby.get('message')})")
            join_result = {**join_result, "success": True, "verified": True,
                           "verification_status": "confirmed", "club_join_status": "joined",
                           "message": lobby.get("message", "Club present in lobby after join"),
                           "join_verification": {"status": "confirmed", "source": "lobby_vision",
                                                 "evidence": lobby.get("evidence", [])}}
        else:
            log.warning(f"{animator['name']}: join not confirmed in lobby ({lobby.get('reason')})")
            traffic = wait_for_join_evidence(target["club_code"], traffic_since, target.get("club_no"))
            join_result = apply_join_verification(join_result, traffic)
            join_result.setdefault("error", f"Join not confirmed in lobby: {lobby.get('reason')}")
    else:
        traffic = wait_for_join_evidence(target["club_code"], traffic_since, target.get("club_no"))
        join_result = apply_join_verification(join_result, traffic)
    if capture_result is not None:
        join_result["capture"] = capture_result
    # An admin-approval club never lands in the lobby at join time: the server
    # accepts the request (Club_Join_RES err_cd=0) but is_auto_approve=False, which
    # the verifier reports as "pending". That is a SUCCESSFUL terminal outcome (the
    # request was submitted and is awaiting an admin), not a failure, so report it
    # as its own pending_approval state instead of letting it fall through to the
    # failure return below.
    if join_result.get("verification_status") == "pending":
        return {
            "success": True,
            "pending_approval": True,
            "verified": False,
            "verification_status": "pending",
            "club_join_status": "pending_approval",
            "message": join_result.get("message") or "Join request submitted; awaiting club admin approval",
            "join_verification": join_result.get("join_verification"),
            "session_id": _native_session_id,
            "capture": capture_result,
            "club_id": target.get("club_id"),
            "dashboard_club_id": target.get("dashboard_club_id"),
            "club_code": target.get("club_code"),
            "club_name": target.get("club_name"),
            "ref_id": target.get("ref_id"),
            "session_active": True,
            "login_status": "logged_in",
        }
    if not join_result.get("success"):
        return {**join_result, "club_code": target.get("club_code"),
                "club_id": target.get("club_id"), "session_active": True, "login_status": "logged_in"}

    return {
        "success": True,
        "message": join_result.get("message", "Join club flow completed"),
        "verified": bool(join_result.get("verified")),
        "verification_status": join_result.get("verification_status"),
        "join_verification": join_result.get("join_verification"),
        "session_id": _native_session_id,
        "capture": capture_result,
        "club_id": target.get("club_id"),
        "dashboard_club_id": target.get("dashboard_club_id"),
        "club_code": target.get("club_code"),
        "club_name": target.get("club_name"),
        "manual_club_id": target.get("manual_club_id"),
        "ref_id": target.get("ref_id"),
        "invite_code": target.get("invite_code"),
        "club_target_source": target.get("club_target_source"),
        "manual_club_override": target.get("manual_club_override"),
        "club_join_status": "joined",
        "session_active": True,
        "login_status": "logged_in",
        "joined_at": datetime.now(timezone.utc).isoformat(),
    }


def perform_enter_club(animator, task):
    target = extract_join_club_target(task)
    if not target:
        return {"success": False, "error": "Missing explicit club_code in saved club payload"}
    if USE_COORDINATES and not has_coordinates("club", ["enter_club_button"]):
        # Not recorded yet, and the old image matching can't see ClubGG after login.
        return {"success": False, "error": "Enter club is not set up yet (enter_club_button not in coordinates.json)"}

    session_result = ensure_session_for_club_task(animator, "enter_club")
    if not session_result.get("success"):
        return {"success": False, "error": f"Could not prepare session before enter_club: {session_result.get('error')}"}

    if DISABLE_PYAUTOGUI_FALLBACK or not PYAUTOGUI_OK:
        return {"success": False, "error": "enter_club currently requires PyAutoGUI screenshots"}

    target_kind = "manual" if target.get("manual_club_override") and target.get("manual_club_id") else "saved"
    log.info(
        f"{animator['name']}: using {target_kind} club target "
        f"club_code={target.get('club_code')} ref_id={target.get('ref_id') or ''}"
    )
    if target.get("manual_club_override") and target.get("manual_club_id"):
        log.info(
            f"{animator['name']}: using manual club override "
            f"club_code={target.get('club_code')} ref_id={target.get('ref_id') or ''}"
        )

    enter_result = enter_existing_club_via_pyautogui(target["club_code"], ref_id=target.get("ref_id"))
    if not enter_result.get("success"):
        return enter_result
    if not enter_result.get("verified"):
        return {"success": False, "verified": False, "error_code": "club_access_unconfirmed",
                "verification_status": "unconfirmed", "error": "Club entry clicks completed without membership confirmation"}

    return {
        "success": True,
        "message": enter_result.get("message", "Enter club flow completed"),
        "verified": bool(enter_result.get("verified")),
        "club_id": target.get("club_id"),
        "dashboard_club_id": target.get("dashboard_club_id"),
        "club_code": target.get("club_code"),
        "club_name": target.get("club_name"),
        "manual_club_id": target.get("manual_club_id"),
        "ref_id": target.get("ref_id"),
        "invite_code": target.get("invite_code"),
        "club_target_source": target.get("club_target_source"),
        "manual_club_override": target.get("manual_club_override"),
        "club_join_status": "joined",
        "session_active": True,
        "login_status": "logged_in",
        "joined_at": animator.get("joined_at") or datetime.now(timezone.utc).isoformat(),
        "club_action": "enter_club",
    }


def perform_club_access(animator, task):
    action = str((task or {}).get("action") or "").strip().lower()
    if action == "enter_club" or (action != "join_club" and animator_has_joined_club(animator)):
        return perform_enter_club(animator, task)
    return perform_join_club(animator, task)


def update_animator_for_club_access_success(animator_id, result, task_id=None, current_task="join_club"):
    # "in_club" (actually inside a club room) is session-bound and set ONLY by the
    # enter_club action; a plain join makes the account a MEMBER, which the dashboard
    # shows as "Club Joined". perform_enter_club tags its result club_action="enter_club".
    entered = result.get("club_action") == "enter_club" or current_task == "enter_club"
    update_animator_fields(
        animator_id,
        club_join_status="joined",
        club_id=result.get("club_id"),
        club_code=result.get("club_code"),
        club_name=result.get("club_name"),
        joined_at=result.get("joined_at"),
        worker_status="in_club" if entered else "joined",
        current_bot_task_id=task_id,
        current_task=current_task,
        session_active=True,
        login_status="logged_in",
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )


def update_animator_for_club_access_pending(animator_id, result, task_id=None, current_task="join_club"):
    # The join request was submitted to an admin-approval club and is awaiting an
    # admin. This is terminal and NOT a failure: the dashboard should show
    # "Awaiting approval", and nothing should re-trigger the join (re-requesting an
    # already-pending club returns an "already requested" error, not a new join).
    # The dashboard stores "pending" as worker_status=logged_in with the club state
    # carried in club_join_status (which drives the amber "Awaiting approval" badge).
    # worker_status stays logged_in because the account IS logged in — pending is a
    # club state, not a login state — and club_join_status="pending_approval" is
    # accepted by the live bot-api today, so this needs no edge-function redeploy.
    update_animator_fields(
        animator_id,
        club_join_status="pending_approval",
        club_id=result.get("club_id"),
        club_code=result.get("club_code"),
        club_name=result.get("club_name"),
        worker_status="logged_in",
        current_bot_task_id=task_id,
        current_task=current_task,
        session_active=True,
        login_status="logged_in",
        updated_at=datetime.now(timezone.utc).isoformat(),
        last_seen_at=datetime.now(timezone.utc).isoformat(),
    )


def update_animator_for_club_access_failure(animator_id, task_id=None, current_task="join_club", result=None):
    result = result or {}
    update_animator_fields(
        animator_id,
        club_join_status=result.get("club_join_status", "unconfirmed"),
        worker_status="failed",
        current_bot_task_id=task_id,
        current_task=current_task,
        session_active=result.get("session_active", False),
        login_status=result.get("login_status", "unconfirmed"),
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
    closed = wait_for_clubgg_window_closed(timeout=8)
    if not closed:
        log.warning(f"{animator['name']}: ClubGG window still visible after logout; retrying shutdown")
        kill_clubgg()
        closed = wait_for_clubgg_window_closed(timeout=5)

    if not closed:
        return {'success': False, 'error': 'ClubGG did not close; logout remains unconfirmed',
                'login_status': 'unconfirmed', 'verification_status': 'unconfirmed'}
    from native_logout import reset as reset_native_login
    native_result = reset_native_login(os.path.join(SCRIPT_DIR, 'ops', 'native_logout_archive'))
    if not native_result.get('success'):
        return {**native_result, 'login_status': 'unconfirmed', 'verification_status': 'unconfirmed'}
    profile_result = clear_webview_profile(animator)
    success = profile_result.get("success", False)

    animator_id = animator.get("id")
    if animator_id and success:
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
        "login_status": "logged_out" if success else "unconfirmed",
        "worker_status": "idle",
        "profile_cleared": profile_result.get("cleared", False),
        "native_login_cleared": native_result.get('native_login_cleared', False),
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
                club_code=result.get("club_code"),
                club_name=result.get("club_name"),
                joined_at=result.get("joined_at"),
                # Auto-join after registration makes the account a member, not
                # "in_club" (that is enter_club only) — dashboard shows "Club Joined".
                worker_status="joined",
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
        "club_join_status": result.get("club_join_status", "failed"),
        "verification_status": result.get("verification_status"),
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

    if result.get("pending_approval"):
        if animator_id:
            update_animator_for_club_access_pending(animator_id, result, task_id=task_id, current_task="login_animator")
        return {"attempted": True, "joined": False, "pending_approval": True, **result}

    if result.get("success"):
        if animator_id:
            update_animator_for_club_access_success(animator_id, result, task_id=task_id, current_task="login_animator")
        return {"attempted": True, "joined": True, **result}

    if animator_id:
        update_animator_for_club_access_failure(animator_id, task_id=task_id, current_task="login_animator", result=result)
    log.warning(f"{animator['name']}: automatic club join after login failed ({result.get('error', 'unknown error')})")
    return {
        **result,
        "attempted": True,
        "joined": False,
        "club_join_status": result.get("club_join_status", "failed"),
        "verification_status": result.get("verification_status"),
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
                if access_result.get("pending_approval"):
                    update_animator_for_club_access_pending(animator.get("id"), access_result, task_id=task_id, current_task=followup_action)
                    complete_bot_task(task_id, access_result)
                    join_result = {"attempted": True, "joined": False, "pending_approval": True, **access_result}
                elif access_result.get("success"):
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


def process_bot_task_item(item):
    task_id = item.get("id")
    if not task_id:
        return

    task_detail = get_bot_task_detail(task_id)
    task = extract_bot_task(task_detail) or item.get("record") or {}
    action = task.get("action")
    animator = extract_animator_from_task(task)
    animator_id = task.get("animator_id") or (animator or {}).get("id")

    log.info(
        f"Bot task {task_id}: starting action={action or 'unknown'} "
        f"animator_id={animator_id or 'unknown'}"
    )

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

    if action == "register_animator":
        current_status = animator.get("registration_status", "")
        if current_status == "registered":
            complete_bot_task(task_id, {"message": "Animator is already registered"})
            return
        if not is_pending_status(current_status):
            fail_bot_task(task_id, f"Animator is not in a registerable state ({current_status or 'unknown'})")
            return
        result = perform_registration(animator, task)
        if result.get("success"):
            complete_bot_task(task_id, result)
        else:
            fail_bot_task(task_id, result.get("error", "Registration failed"))
        return

    if action == "login_animator":
        current_status = animator.get("registration_status", "")
        if not is_loginable_status(current_status):
            fail_bot_task(
                task_id,
                f"Animator must be login-ready before login "
                f"(current status: {current_status or 'unknown'})"
            )
            return
        latest_animator = fetch_animator(animator_id) or animator
        animator = animator_for_task(latest_animator, task)
        latest_animator = animator
        if session_belongs_to(latest_animator) and not is_join_club_requested(task):
            already_ready, ready_message = current_clubgg_session_ready(timeout=4)
            if already_ready:
                log.info(f"{animator['name']}: duplicate login task detected; reusing active session ({ready_message})")
                update_animator_fields(
                    animator_id,
                    login_status="logged_in",
                    worker_status="logged_in",
                    session_active=True,
                    current_bot_task_id=task_id,
                    current_task="login_animator",
                    updated_at=datetime.now(timezone.utc).isoformat(),
                    last_seen_at=datetime.now(timezone.utc).isoformat(),
                )
                complete_bot_task(task_id, {
                    **verified_login_result(),
                    "success": True,
                    "message": f"Animator already had an active session ({ready_message})",
                    "session_active": True,
                    "worker_status": "logged_in",
                    "login_status": "logged_in",
                    "reused_existing_session": True,
                })
                return
        update_login_status(animator_id, "logging_in", task_id=task_id)
        result = perform_login_v2(animator)
        if result.get('success') and result.get('ui_ready') is False:
            fail_bot_task(task_id, 'Authenticated, but ClubGG focus/promotion clearance is unconfirmed',
                          result={**result, 'success': False, 'error_code': 'post_login_ui_unconfirmed'})
            return
        if result.get("success"):
            update_login_status(animator_id, "logged_in", task_id=task_id)
            post_join_result = maybe_join_club_after_login(animator, task, task_id=task_id)
            if post_join_result.get("attempted") and not post_join_result.get("joined"):
                fail_bot_task(task_id, post_join_result.get("club_join_error", "Join club failed"),
                              result={**result, "success": False, "login_status": "logged_in", "join": post_join_result})
                return
            complete_bot_task(task_id, {
                **result,
                "session_active": True,
                "worker_status": "joined" if post_join_result.get("joined") else "logged_in",
                "login_status": "logged_in",
                "club_join_attempted": post_join_result.get("attempted", False),
                "club_join_status": post_join_result.get("club_join_status"),
                "club_join_error": post_join_result.get("club_join_error"),
                "club_id": post_join_result.get("club_id"),
                "club_code": post_join_result.get("club_code"),
                "club_name": post_join_result.get("club_name"),
                "join": post_join_result if post_join_result.get("attempted") else None,
            })
        else:
            if result.get("error_code") == "login_verification_required":
                update_animator_fields(
                    animator_id,
                    login_status="verification_required",
                    worker_status="verification_required",
                    session_active=False,
                    current_bot_task_id=task_id,
                    current_task="login_animator",
                    updated_at=datetime.now(timezone.utc).isoformat(),
                    last_seen_at=datetime.now(timezone.utc).isoformat(),
                )
                log.info(f"{animator['name']}: dashboard status set to verification_required for login code entry")
                log.info(f"{animator['name']}: verification required; waiting for login code in current task")
                result = complete_login_verification(animator, task_id=task_id)
                if result.get("success"):
                    result['promotion'] = settle_post_login_promotion()
                    result['ui_ready'] = result['promotion']['verified']
                    if not result['ui_ready']:
                        fail_bot_task(task_id, 'Authenticated, but ClubGG focus/promotion clearance is unconfirmed',
                                      result={**result, 'success': False, 'error_code': 'post_login_ui_unconfirmed'})
                        return
                    update_login_status(animator_id, "logged_in", task_id=task_id)
                    post_join_result = maybe_join_club_after_login(animator, task, task_id=task_id)
                    if post_join_result.get("attempted") and not post_join_result.get("joined"):
                        fail_bot_task(task_id, post_join_result.get("club_join_error", "Join club failed"),
                                      result={**result, "success": False, "login_status": "logged_in", "join": post_join_result})
                        return
                    complete_bot_task(task_id, {
                        **result,
                        "session_active": True,
                        "worker_status": "joined" if post_join_result.get("joined") else "logged_in",
                        "login_status": "logged_in",
                        "club_join_attempted": post_join_result.get("attempted", False),
                        "club_join_status": post_join_result.get("club_join_status"),
                        "club_join_error": post_join_result.get("club_join_error"),
                        "club_id": post_join_result.get("club_id"),
                        "club_code": post_join_result.get("club_code"),
                        "club_name": post_join_result.get("club_name"),
                        "join": post_join_result if post_join_result.get("attempted") else None,
                    })
                    return
                if result.get("error_code") == "login_verification_failed":
                    update_login_status(animator_id, "login_failed", task_id=task_id)
            elif result.get("error_code") == "account_banned":
                log.warning(f"{animator['name']}: marking animator as blocked")
                blocked_update = mark_animator_blocked(animator_id, task_id=task_id)
                if not blocked_update.get("success"):
                    log.warning(f"{animator['name']}: dashboard blocked status update failed: {blocked_update.get('error')}")
            elif result.get("error_code") == "login_verification_timeout":
                update_animator_fields(
                    animator_id,
                    login_status="verification_timeout",
                    worker_status="verification_timeout",
                    session_active=False,
                    current_bot_task_id=task_id,
                    current_task="login_animator",
                    updated_at=datetime.now(timezone.utc).isoformat(),
                    last_seen_at=datetime.now(timezone.utc).isoformat(),
                )
            elif result.get("verification_status") == "unconfirmed":
                update_login_status(animator_id, "unconfirmed", task_id=task_id)
            else:
                update_login_status(animator_id, "login_failed", task_id=task_id)
            fail_bot_task(task_id, result.get("error", "Login failed"), result=result)
        return

    if action in ("join_club", "enter_club"):
        animator = animator_for_task(fetch_animator(animator_id) or animator, task)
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
        if result.get("pending_approval"):
            # Admin-approval club: request submitted, awaiting admin. Terminal success.
            update_animator_for_club_access_pending(animator_id, result, task_id=task_id, current_task=action)
            complete_bot_task(task_id, result)
        elif result.get("success"):
            update_animator_for_club_access_success(animator_id, result, task_id=task_id, current_task=action)
            complete_bot_task(task_id, result)
        else:
            update_animator_for_club_access_failure(animator_id, task_id=task_id, current_task=action, result=result)
            fail_bot_task(task_id, result.get("error", "Join club failed"), result=result)
        return

    if action == "logout_animator":
        result = perform_logout(animator, reason="Logout task triggered", task_id=task_id)
        if result.get("success"):
            complete_bot_task(task_id, result)
        else:
            fail_bot_task(task_id, result.get("error") or "Logout failed")
        return

    fail_bot_task(task_id, f"Unsupported bot task action: {action}")


def task_poll_fallback(known_ids):
    while True:
        try:
            queued = 0
            result = pending_bot_tasks()
            if result.get("success"):
                for task in result.get("tasks", []):
                    if enqueue_bot_task_record(task, known_ids):
                        queued += 1
            else:
                legacy = api_get("pending")
                if legacy.get("success"):
                    for animator in legacy.get("tasks", []):
                        if enqueue_animator_record(animator, known_ids):
                            queued += 1
            if queued:
                log.info(f"ðŸ”„ Poll: {queued} NEW pending task(s)")
        except Exception as e:
            log.warning(f"Poll error: {e}")
        time.sleep(POLL_INTERVAL)


def realtime_listener_v2(known_ids, started_at):
    import websockets.sync.client as ws_client

    realtime_url = build_realtime_url()
    headers = realtime_headers()

    while True:
        try:
            log.info("ðŸ”Œ Connecting to Realtime websocket...")
            with ws_client.connect(realtime_url, additional_headers=headers) as ws:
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
                log.info("âœ… Realtime connected â€” listening for new work")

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
                            log.info(f"âš¡ Realtime: queued bot task {record.get('action')} ({record.get('id')})")
                        continue
                    if record.get("id") and is_pending_status(record.get("registration_status", "")):
                        if enqueue_animator_record(record, known_ids):
                            log.info(f"âš¡ Realtime: queued pending animator {record.get('name', record.get('id'))}")
        except Exception as e:
            log.warning(f"Realtime disconnected: {e}. Reconnecting in {REALTIME_RECONNECT_DELAY:.0f}s...")
            time.sleep(REALTIME_RECONNECT_DELAY)


def main_task_worker():
    global BOT_STARTED_AT

    enable_windows_dpi_awareness()
    ensure_windows_admin()

    if worker_handles_sessions():
        from session_preflight import check_setup
        report = check_setup()
        # A native-decoder build mismatch only disables native club-join evidence
        # decoding (NDIS) - it happens when ClubGG auto-updates to a build the
        # decoder has not been mapped to yet. Login and other MITM-verified flows
        # do not use the native decoder, so treat it as a warning, not a startup
        # blocker. Every other failed check remains fatal.
        fatal = [c for c in report['failed_checks'] if c != 'native_decoder_build_matches']
        if 'native_decoder_build_matches' in report['failed_checks']:
            log.warning("ClubGG build does not match the native decoder: native club-join "
                        "evidence decoding is unavailable until the decoder is mapped to this "
                        "build. Login and MITM-verified flows are unaffected.")
        if fatal:
            log.error("Session worker setup failed: %s", ', '.join(fatal))
            log.error("Run ops/check_session_setup.py for details before triggering a dashboard task")
            return
        from mitm_system_proxy import recover_stale_proxy
        if recover_stale_proxy():
            log.warning('Disabled an unreachable leftover local bot proxy before startup')

    log.info("=" * 60)
    log.info("ðŸ¤– ClubGG Task Worker â€” CDP Edition")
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
        log.error("âŒ Missing API_BASE_URL or API_KEY in .env")
        sys.exit(1)
    if not PLAYWRIGHT_OK:
        log.error("âŒ Playwright is required. Run: pip install playwright && playwright install chromium")
        sys.exit(1)

    known_ids = set()
    started_at = datetime.now(timezone.utc)
    BOT_STARTED_AT = started_at
    try:
        queued = 0
        result = pending_bot_tasks()
        if result.get("success"):
            for task in result.get("tasks", []):
                if enqueue_bot_task_record(task, known_ids):
                    queued += 1
        elif PROCESS_EXISTING_PENDING:
            legacy = api_get("pending")
            if legacy.get("success"):
                for animator in legacy.get("tasks", []):
                    if enqueue_animator_record(animator, known_ids):
                        queued += 1
        log.info(f"ðŸ“‹ Queued {queued} pre-existing pending task(s) for processing")
    except Exception:
        pass

    send_worker_heartbeat(timeout=10)
    log.info("ðŸ’“ Heartbeat sent")
    threading.Thread(target=worker_heartbeat_loop, daemon=True).start()
    log.info(f"Worker heartbeat loop started ({BOT_HEARTBEAT_INTERVAL:g}s)")

    if SUPABASE_URL:
        threading.Thread(target=realtime_listener_v2, args=(known_ids, started_at), daemon=True).start()
        log.info("âš¡ Realtime listener started")
    threading.Thread(target=task_poll_fallback, args=(known_ids,), daemon=True).start()
    log.info("ðŸ”„ Poll fallback started")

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
            else:
                animator = fetch_animator(item.get("id"))
                perform_registration(animator)
            send_worker_heartbeat(timeout=10)
        except KeyboardInterrupt:
            log.info("ðŸ‘‹ Stopped by user")
            log.info(f"Stats: {stats}")
            break
        except Exception as e:
            log.error(f"Unexpected: {e}")
            log.error(traceback.format_exc())


if __name__ == "__main__":
    main_task_worker()
