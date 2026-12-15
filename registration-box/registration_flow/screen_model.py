r"""
Centralized visual screen model for ClubGG registration.

This is an ADDITIVE framework. It does not replace the existing registration
actions; it provides one authoritative, image-based classifier plus tooling
(stable detection, transition map, diagnostics, offline replay, failure
bundles). It reuses the existing template PNGs (screenshots/) via OpenCV and the
existing Windows-OCR helper -- crucially it classifies a PASSED image (not the
live screen), so the same classifier runs live and against saved screenshots.

Nothing here touches proxy, dashboard API, email typing, OTP retrieval, or the
proxy_country_code / preferred_flag_code semantics.
"""
from __future__ import annotations

import os
import sys
import time
import json
import glob
import csv
import math
from enum import Enum
from dataclasses import dataclass, field, asdict
from typing import Optional

import numpy as np
import cv2
from PIL import Image, ImageOps, ImageFilter

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import clubgg_bot as bot  # reused for OCR + live capture only

SCREENSHOTS_DIR = os.path.join(ROOT_DIR, "screenshots")
SCREEN_SAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "screen_samples")
DEBUG_BUNDLES_DIR = os.path.join(ROOT_DIR, "debug_screens")

# Canonical resolution every image is normalized to before detection. Templates
# were captured at roughly the live ClubGG window size, so 1:1 matching holds.
CANON_W, CANON_H = 540, 990

# Confidence thresholds (spec section 6).
CONF_ACT = 0.85          # >= this: safe to act
CONF_REASSESS = 0.65     # 0.65-0.84: recapture and reassess
# < CONF_REASSESS: treat as UNKNOWN


class RegistrationScreen(str, Enum):
    WELCOME = "welcome"
    EMAIL_ENTRY = "email_entry"
    EMAIL_ERROR = "email_error"
    EMAIL_ALREADY_REGISTERED = "email_already_registered"
    CAPTCHA_OR_CHALLENGE = "captcha_or_challenge"
    VERIFICATION_CODE = "verification_code"
    PASSKEY_PROMPT = "passkey_prompt"
    PASSWORD_SETUP = "password_setup"
    COMPLETE_SIGNUP = "complete_signup"
    COUNTRY_DROPDOWN = "country_dropdown"
    PROFILE_SETUP = "profile_setup"
    USERNAME_UNAVAILABLE = "username_unavailable"
    PROMO = "promo"
    COMPLETED = "completed"
    LOADING = "loading"
    MANUAL_INTERVENTION_REQUIRED = "manual_intervention_required"
    UNKNOWN = "unknown"


@dataclass
class ScreenDetectionResult:
    state: RegistrationScreen
    confidence: float
    evidence: list = field(default_factory=list)
    raw_ocr_text: str = ""
    screenshot_path: Optional[str] = None
    state_scores: dict = field(default_factory=dict)
    ocr_regions: dict = field(default_factory=dict)
    anchors: dict = field(default_factory=dict)
    # runner-up screens as (state_value, confidence) for explainability / logs
    alternatives: list = field(default_factory=list)
    # named signals that fired (anchor/heading/text/layout/button/history)
    signals: dict = field(default_factory=dict)

    def band(self) -> str:
        if self.confidence >= CONF_ACT:
            return "act"
        if self.confidence >= CONF_REASSESS:
            return "reassess"
        return "retry"


# ── image helpers ─────────────────────────────────────────────────────────────
_TEMPLATE_CACHE: dict = {}


OCR_REGION_SPECS = {
    # Name: x1, y1, x2, y2.  These are intentionally broad, stable regions of
    # the ClubGG registration window, not single-pixel coordinates.
    "header": (0.06, 0.06, 0.94, 0.24),
    "title": (0.06, 0.20, 0.94, 0.38),
    "form": (0.05, 0.33, 0.95, 0.66),
    "action": (0.05, 0.62, 0.95, 0.84),
    "footer": (0.05, 0.80, 0.95, 0.98),
}


class ScreenHistory:
    """Small in-memory history used only to bias ambiguous screen decisions."""

    def __init__(self, limit=6):
        self.limit = limit
        self.states = []

    @property
    def previous(self):
        return self.states[-1] if self.states else None

    def add(self, state):
        if state in (RegistrationScreen.UNKNOWN, RegistrationScreen.LOADING):
            return
        self.states.append(state)
        if len(self.states) > self.limit:
            self.states = self.states[-self.limit:]


SCREEN_HISTORY = ScreenHistory()


def _load_template_gray(name):
    if name in _TEMPLATE_CACHE:
        return _TEMPLATE_CACHE[name]
    path = os.path.join(SCREENSHOTS_DIR, name)
    tpl = cv2.imread(path, cv2.IMREAD_GRAYSCALE) if os.path.isfile(path) else None
    _TEMPLATE_CACHE[name] = tpl
    return tpl


def _pil_to_gray(pil_image):
    arr = np.array(pil_image.convert("RGB"))
    return cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)


def normalize_image(pil_image):
    """Resize to the canonical resolution for stable anchor matching."""
    return pil_image.convert("RGB").resize((CANON_W, CANON_H))


def anchor_match(gray, name):
    """Best normalized-correlation score of a template within the image, tried at
    a few scales for robustness. Returns (score, box)."""
    tpl = _load_template_gray(name)
    if tpl is None:
        return 0.0, None
    best = 0.0
    best_box = None
    for scale in (1.0, 0.9, 1.1, 0.8):
        th, tw = int(tpl.shape[0] * scale), int(tpl.shape[1] * scale)
        if th < 6 or tw < 6 or th > gray.shape[0] or tw > gray.shape[1]:
            continue
        t = cv2.resize(tpl, (tw, th)) if scale != 1.0 else tpl
        try:
            res = cv2.matchTemplate(gray, t, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if float(max_val) > best:
                best = float(max_val)
                best_box = (int(max_loc[0]), int(max_loc[1]), int(tw), int(th))
        except cv2.error:
            continue
    return best, best_box


def anchor_score(gray, name):
    return anchor_match(gray, name)[0]


def _crop_region(pil_image, spec):
    w, h = pil_image.size
    x1, y1, x2, y2 = spec
    return pil_image.crop((int(w * x1), int(h * y1), int(w * x2), int(h * y2)))


def _preprocess_ocr_crop(crop):
    # Windows OCR is much better on high-contrast 2-3x crops than on RDP-softened
    # full-window screenshots. Keep the processing conservative so flags/avatar
    # art do not become text-like noise.
    gray = crop.convert("L")
    gray = ImageOps.autocontrast(gray)
    gray = gray.filter(ImageFilter.MedianFilter(size=3))
    gray = gray.resize((gray.width * 2, gray.height * 2), Image.Resampling.LANCZOS)
    arr = np.array(gray)
    # Otsu threshold with a soft fallback; preserve dark text on pale UI.
    try:
        _, thresh = cv2.threshold(arr, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        gray = Image.fromarray(thresh)
    except Exception:
        gray = ImageOps.autocontrast(gray)
    return gray.convert("RGB")


def _build_ocr_panel(pil_image):
    norm = normalize_image(pil_image)
    crops = []
    region_sizes = {}
    max_w = 0
    total_h = 0
    for name, spec in OCR_REGION_SPECS.items():
        crop = _preprocess_ocr_crop(_crop_region(norm, spec))
        crops.append((name, crop))
        region_sizes[name] = crop.size
        max_w = max(max_w, crop.width)
        total_h += crop.height + 12
    panel = Image.new("RGB", (max_w, max(1, total_h)), "white")
    y = 0
    for _name, crop in crops:
        panel.paste(crop, (0, y))
        y += crop.height + 12
    return panel, region_sizes


def _ocr_text(pil_image):
    try:
        panel, _ = _build_ocr_panel(pil_image)
        text = bot.run_windows_ocr_on_pil_image(panel) or ""
        if len(text.strip()) < 4:
            text = bot.registration_screen_text(pil_image) or ""
        return bot.normalize_screen_text(text)
    except Exception:
        try:
            return bot.registration_screen_text(pil_image) or ""
        except Exception:
            return ""


def _blank_ratio(pil_image):
    """Fraction of the content area that is pale/empty (loading/blank page)."""
    img = pil_image.convert("RGB")
    w, h = img.size
    px = img.load()
    pale = total = 0
    for y in range(int(h * 0.20), int(h * 0.82), 8):
        for x in range(int(w * 0.08), int(w * 0.92), 8):
            r, g, b = px[x, y][:3]
            total += 1
            if r >= 220 and g >= 220 and b >= 225:
                pale += 1
    return (pale / total) if total else 0.0


def _region_color_ratio(pil_image, box, predicate, step=4):
    w, h = pil_image.size
    x1, y1, x2, y2 = box
    left, right = int(w * x1), int(w * x2)
    top, bottom = int(h * y1), int(h * y2)
    hit = total = 0
    for y in range(max(0, top), min(h, bottom), step):
        for x in range(max(0, left), min(w, right), step):
            total += 1
            if predicate(*pil_image.getpixel((x, y))[:3]):
                hit += 1
    return hit / total if total else 0.0


def _layout_signals(pil_image):
    signals = set()
    evidence = []

    blank = _blank_ratio(pil_image)
    if blank >= 0.85:
        signals.add("mostly_blank")
        evidence.append(f"layout:blank={blank:.2f}")

    green_footer = _region_color_ratio(
        pil_image,
        (0.04, 0.70, 0.96, 0.98),
        lambda r, g, b: g >= 125 and g > r + 25 and g > b + 15,
        step=5,
    )
    dark_modal = _region_color_ratio(
        pil_image,
        (0.05, 0.10, 0.95, 0.90),
        lambda r, g, b: r <= 85 and g <= 85 and b <= 85,
        step=6,
    )
    if green_footer >= 0.015 and dark_modal >= 0.08:
        signals.add("promo_modal_layout")
        evidence.append(f"layout:promo_green={green_footer:.3f}")

    # SATURATED red only (error text), not pale pink. A PINK disabled "Next"
    # button has high red but ALSO high green/blue and must NOT read as an error.
    red_profile = _region_color_ratio(
        pil_image,
        (0.05, 0.47, 0.95, 0.66),
        lambda r, g, b: r >= 150 and g <= 110 and b <= 110,
        step=3,
    )
    if red_profile >= 0.004:
        signals.add("red_nickname_error")
        evidence.append(f"layout:red_error={red_profile:.3f}")

    # Verification screen: four red-bordered OTP boxes in the lower middle.
    red_otp = _region_color_ratio(
        pil_image,
        (0.20, 0.48, 0.82, 0.70),
        lambda r, g, b: r >= 165 and r > g + 45 and r > b + 45,
        step=3,
    )
    if red_otp >= 0.010:
        signals.add("otp_box_layout")
        evidence.append(f"layout:otp_red={red_otp:.3f}")

    # Password and profile pages both have pale input rows; this signal is weak
    # and only useful together with OCR/anchors.
    gray_rows = _region_color_ratio(
        pil_image,
        (0.08, 0.42, 0.92, 0.66),
        lambda r, g, b: 198 <= r <= 245 and 198 <= g <= 245 and 198 <= b <= 245 and max(r, g, b) - min(r, g, b) <= 28,
        step=5,
    )
    if gray_rows >= 0.22:
        signals.add("form_rows_layout")
        evidence.append(f"layout:form_rows={gray_rows:.2f}")

    return signals, evidence


def _text_hits(text, markers):
    return [m for m in markers if m in text]


def _score_candidates(candidates, previous_state):
    adjusted = []
    for conf, screen, evidence in candidates:
        if previous_state is not None and screen not in (RegistrationScreen.UNKNOWN, RegistrationScreen.LOADING):
            if is_transition_allowed(previous_state, screen):
                conf = min(0.99, conf + 0.03)
                evidence = evidence + [f"history:{previous_state.value}->{screen.value}"]
            elif conf < 0.90:
                conf = max(0.0, conf - 0.18)
                evidence = evidence + [f"history_penalty:{previous_state.value}->{screen.value}"]
        adjusted.append((round(conf, 3), screen, evidence))
    return adjusted


# ── OCR: region cropping + preprocessing (spec section 3) ─────────────────────
# OCR is run only on predefined regions (never the noisy full screen alone), and
# each crop is upscaled + contrast-enhanced + denoised for small ClubGG text.
OCR_REGIONS = {
    "top": (0.06, 0.10, 0.94, 0.46),   # headings ("Complete Sign Up", "Create a GGPass account", ...)
    "mid": (0.06, 0.30, 0.94, 0.62),   # inline validation / errors (captcha, "unavailable")
}


def preprocess_for_ocr(pil_crop, scale=2.0):
    """Upscale + CLAHE contrast + denoise a crop so Windows OCR reads small text
    more reliably. Returns a PIL grayscale image."""
    arr = np.array(pil_crop.convert("L"))
    if arr.size == 0:
        return pil_crop
    if scale and scale != 1.0:
        arr = cv2.resize(arr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    try:
        arr = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(arr)
    except cv2.error:
        pass
    try:
        arr = cv2.medianBlur(arr, 3)
    except cv2.error:
        pass
    return Image.fromarray(arr)


def ocr_region(norm_image, name):
    """OCR one predefined region of a normalized image, preprocessed. Returns
    normalized lowercase text."""
    box = OCR_REGIONS[name]
    w, h = norm_image.size
    crop = norm_image.crop((int(box[0] * w), int(box[1] * h),
                            int(box[2] * w), int(box[3] * h)))
    proc = preprocess_for_ocr(crop)
    try:
        raw = bot.run_windows_ocr_on_pil_image(proc) or ""
    except Exception:
        raw = ""
    try:
        return bot.normalize_screen_text(raw)
    except Exception:
        return raw.lower()


def primary_button_signal(norm_image):
    """Layout signal: is the primary action button enabled (solid red) or
    disabled (pink), or absent? ClubGG buttons are red(211,0,0) when enabled and
    pink when disabled -- an independent readiness signal."""
    img = norm_image.convert("RGB")
    w, h = img.size
    px = img.load()
    red = pink = total = 0
    for y in range(int(h * 0.55), int(h * 0.80), 4):
        for x in range(int(w * 0.20), int(w * 0.80), 4):
            r, g, b = px[x, y][:3]
            total += 1
            if r > 150 and g < 80 and b < 80:
                red += 1
            elif r > 195 and 120 < g < 205 and 120 < b < 205:
                pink += 1
    if not total:
        return "none"
    if red / total > 0.04:
        return "enabled_red"
    if pink / total > 0.04:
        return "disabled_pink"
    return "none"


# ── the one classifier ────────────────────────────────────────────────────────
# Each screen rule: strong anchors (templates), supporting text markers, and
# "negative" anchors that should be ABSENT. Confidence blends the best strong
# anchor score with the fraction of supporting signals present, minus a penalty
# when a conflicting screen's anchor is strongly present.
ANCHOR_HIT = 0.70

SCREEN_RULES = {
    RegistrationScreen.WELCOME: {
        # "clubgg" is on every screen (logo/title) -> useless as a marker. The
        # join screen's distinctive word is "join"; the Join button anchor plus
        # this text keep it from firing on other red-button screens.
        "strong": ["btn_join.png"],
        "text": ["join"],
        "negative": ["input_email.png", "input_password.png", "input_code.png"],
    },
    RegistrationScreen.EMAIL_ENTRY: {
        "strong": ["input_email.png"],
        "text": ["create a ggpass account", "email address", "to play on clubgg"],
        "negative": ["input_code.png", "input_password.png", "btn_use-password.png"],
    },
    RegistrationScreen.VERIFICATION_CODE: {
        "strong": ["input_code.png", "btn_verify.png"],
        "text": ["verification code", "enter code", "verify your email"],
        "negative": ["input_email.png", "input_password.png"],
    },
    RegistrationScreen.PASSKEY_PROMPT: {
        "strong": ["btn_use-password.png", "passkey_title.png", "passkey_icon.png"],
        "text": ["passkey", "use password", "sign in faster"],
        "negative": ["input_email.png", "input_code.png"],
    },
    RegistrationScreen.PASSWORD_SETUP: {
        "strong": ["input_password.png", "confirminput_password.png"],
        "text": ["password", "set your password", "confirm password"],
        "negative": ["input_email.png", "input_code.png", "btn_complete_signup.png"],
    },
    RegistrationScreen.COMPLETE_SIGNUP: {
        "strong": ["btn_complete_signup.png", "complete_signup_country_arrow.png",
                   "checkbox_terms_complete_signup.png"],
        "text": ["complete sign up"],
        "negative": ["input_email.png", "input_code.png", "input_password.png"],
    },
    RegistrationScreen.PROFILE_SETUP: {
        "strong": ["profile_create_title.png", "profile_avatar.png", "input_nickname.png",
                   "profile_edit_chip.png"],
        "text": ["create your profile", "nickname"],
        "negative": ["input_email.png", "input_code.png", "btn_complete_signup.png"],
    },
    RegistrationScreen.USERNAME_UNAVAILABLE: {
        "strong": ["nickname_duplicate_warning.png"],
        "text": ["already", "unavailable", "taken", "try another", "duplicate"],
        "negative": [],
    },
    RegistrationScreen.PROMO: {
        "strong": ["promo_get_membership_button.png", "promo_modal_body.png",
                   "dont_show_again.png", "dont_show_7_days_text.png"],
        "text": ["membership", "wsop", "don't show", "get membership"],
        "negative": [],
    },
}

# Screens detected primarily by OCR / pixel signals rather than a template.
COUNTRY_LIST_MARKERS = ("search country", "antigua", "armenia", "afghanistan", "albania")
CAPTCHA_MARKERS = ("captcha", "recaptcha", "verify you are", "try again",
                   "could not verify", "unable to verify")
# Lobby/home markers. The center ones ("search club", "create club") are covered
# by the promo modal, so they distinguish COMPLETED from PROMO reliably.
COMPLETED_MARKERS = ("search club", "create club", "create a club", "run your own poker",
                     "lobby", "cash game", "sit & go", "my club", "join club", "ring game")
# ClubGG's Unity startup/update splash (shown before the CEF webview) -- a
# transitional LOADING screen, not a real registration screen.
LOADING_MARKERS = ("update check", "checking for update", "please wait", "loading")
# Passkey ("Sign in faster") screen -- distinctive phrases that appear on NO other
# screen. Anchors here are weak, so OCR text is the reliable signal.
PASSKEY_MARKERS = ("create a passkey", "sign in faster", "face, fingerprint",
                   "fingerprint, or pin", "sign in to your ggpass")
# "You already have an account" screen -- shown when the submitted email ALREADY has a
# GGPass account (the email Next click advances here instead of to the code screen). Phrases
# unique to THIS screen only; deliberately NOT the bare "already have an account?" sign-in link
# that sits at the bottom of the NORMAL email screen. Fix is a different email, NOT a proxy swap.
EMAIL_ALREADY_MARKERS = ("there is already a ggpass account", "already a ggpass account",
                         "ggpass account with that email", "go back and use a different",
                         "use a different email")


def detect_registration_state(window_image, previous_state=None,
                              use_history=True) -> ScreenDetectionResult:
    """Authoritative multi-signal image classifier. Accepts a PIL image (live or
    saved) and combines: ambiguous template anchors + preprocessed region OCR
    (heading & validation) + full-screen OCR + a button-state layout signal +
    a soft history prior from the previous screen. No decision rests on a single
    template or a single OCR result. Returns screen, confidence, evidence and
    runner-up alternatives for explainability.

    use_history=False makes the call PURE (no read/write of the global history) so
    offline replay of independent screenshots does not bias one sample with the
    previous one."""
    if window_image is None:
        return ScreenDetectionResult(RegistrationScreen.UNKNOWN, 0.0, ["no_image"])
    norm = normalize_image(window_image)
    gray = _pil_to_gray(norm)
    full_text = _ocr_text(norm)
    top_text = ocr_region(norm, "top")   # heading region, preprocessed
    mid_text = ocr_region(norm, "mid")   # validation/error region, preprocessed
    combined = " | ".join((top_text, full_text))
    button = primary_button_signal(norm)
    if use_history and previous_state is None:
        previous_state = SCREEN_HISTORY.previous
    layout_signals, layout_evidence = _layout_signals(norm)
    blank = _blank_ratio(norm)

    needed = set()
    for rule in SCREEN_RULES.values():
        needed.update(rule["strong"])
    anchor_data = {}
    for name in needed:
        score, box = anchor_match(gray, name)
        anchor_data[name] = {"score": round(score, 3), "box": box}
    scores = {name: data["score"] for name, data in anchor_data.items()}

    def hits(markers, *sources):
        return [m for m in markers if any(m in s for s in sources if s)]

    candidates = []  # (confidence, screen, evidence, signals)

    # --- OCR/pixel-first special screens (validation region preferred) ---
    if hits(COUNTRY_LIST_MARKERS, full_text, mid_text):
        candidates.append((0.90, RegistrationScreen.COUNTRY_DROPDOWN,
                           ["ocr:country_list"] + layout_evidence[:2],
                           {"fired": ["ocr"], "button": button}))
    cap = hits(CAPTCHA_MARKERS, mid_text, full_text)
    if cap:
        candidates.append((0.86, RegistrationScreen.CAPTCHA_OR_CHALLENGE,
                           [f"ocr:{m}" for m in cap[:2]], {}))
    # Email already has a GGPass account ("You already have an account" screen). High confidence:
    # these phrases appear on no other screen. This is a terminal email-step outcome whose fix is
    # a different email -- surfaced distinctly so it is never mislabelled as a reCAPTCHA/IP block.
    dup_acct = hits(EMAIL_ALREADY_MARKERS, mid_text, full_text, top_text)
    if dup_acct:
        candidates.append((0.93, RegistrationScreen.EMAIL_ALREADY_REGISTERED,
                           [f"ocr:{m}" for m in dup_acct[:3]], {"fired": ["ocr"]}))
    # Passkey screen: distinctive text only it shows. "create a passkey" or
    # "sign in faster" alone is conclusive; otherwise need >=2 markers.
    pk = hits(PASSKEY_MARKERS, mid_text, full_text)
    if "create a passkey" in combined or "sign in faster" in combined or len(pk) >= 2:
        candidates.append((0.90, RegistrationScreen.PASSKEY_PROMPT,
                           [f"ocr:{m}" for m in pk[:3]] or ["ocr:passkey_text"], {"fired": ["ocr"]}))
    comp = hits(COMPLETED_MARKERS, full_text)
    if len(comp) >= 2:
        candidates.append((0.86, RegistrationScreen.COMPLETED, [f"ocr:{m}" for m in comp[:3]],
                           {"fired": ["ocr"]}))
    # Startup/update-check splash -> LOADING (transitional). Distinctive text so it
    # is not confused with the promo modal (which shares WSOP artwork).
    load_hits = hits(LOADING_MARKERS, full_text, mid_text)
    if load_hits:
        candidates.append((0.84, RegistrationScreen.LOADING, [f"ocr:{m}" for m in load_hits[:2]],
                           {"fired": ["ocr"]}))
    if "promo_modal_layout" in layout_signals:
        promo_text = hits(("membership", "wsop", "road to", "get membership", "don't show", "dont show"), full_text, top_text, mid_text)
        conf = 0.90 if promo_text else 0.78
        candidates.append((conf, RegistrationScreen.PROMO,
                           layout_evidence + [f"ocr:{m}" for m in promo_text[:3]],
                           {"fired": ["layout", "ocr"] if promo_text else ["layout"], "button": button}))
    if "red_nickname_error" in layout_signals:
        # Require the duplicate/unavailable TEXT, not just red pixels -- a red
        # "Next" button also lands in this region and must not read as an error.
        # "nickname" alone is excluded (it is on the normal profile screen too).
        # Specific duplicate phrases only. Bare "already" is excluded because
        # "Already have an account?" appears on the normal email screen.
        dup_text = hits(("duplicate", "unavailable", "already taken", "already in use",
                         "already exists", "already registered", "is taken", "try another",
                         "not available", "username taken", "nickname taken"),
                        mid_text, full_text)
        if dup_text:
            candidates.append((0.92, RegistrationScreen.USERNAME_UNAVAILABLE,
                               layout_evidence + [f"ocr:{m}" for m in dup_text[:4]],
                               {"fired": ["layout", "ocr"], "button": button}))
    if "otp_box_layout" in layout_signals:
        # Require verification TEXT, not just red-box pixels -- gold/red artwork
        # (e.g. the WSOP update-check splash) also produces red boxes and must not
        # read as a code screen. The input_code anchor path (main loop) still
        # detects the real screen independently.
        otp_text = hits(("verify your email", "verification", "enter the code",
                         "enter code", "verification code"), top_text, mid_text, full_text)
        if otp_text:
            candidates.append((0.88, RegistrationScreen.VERIFICATION_CODE,
                               layout_evidence + [f"ocr:{m}" for m in otp_text[:4]],
                               {"fired": ["layout", "ocr"], "button": button}))

    # --- multi-signal template+text rules ---
    for screen, rule in SCREEN_RULES.items():
        best_anchor = max((scores.get(n, 0.0) for n in rule["strong"]), default=0.0)
        anchor_names = [n for n in rule["strong"] if scores.get(n, 0.0) >= ANCHOR_HIT]
        heading_hits = hits(rule["text"], top_text)          # strong, low-noise region
        anywhere_hits = hits(rule["text"], combined)         # weaker, full text
        has_anchor = best_anchor >= 0.75
        fired = []
        if has_anchor:
            fired.append("anchor")
        if heading_hits:
            fired.append("heading")
        elif anywhere_hits:
            fired.append("text")
        screen_layout = []
        if screen == RegistrationScreen.PROMO and "promo_modal_layout" in layout_signals:
            screen_layout.append("promo_modal_layout")
        if screen == RegistrationScreen.USERNAME_UNAVAILABLE and "red_nickname_error" in layout_signals:
            screen_layout.append("red_nickname_error")
        if screen == RegistrationScreen.VERIFICATION_CODE and "otp_box_layout" in layout_signals:
            screen_layout.append("otp_box_layout")
        if screen in (
            RegistrationScreen.EMAIL_ENTRY,
            RegistrationScreen.PASSWORD_SETUP,
            RegistrationScreen.COMPLETE_SIGNUP,
            RegistrationScreen.PROFILE_SETUP,
        ) and "form_rows_layout" in layout_signals:
            screen_layout.append("form_rows_layout")
        if screen_layout:
            fired.append("layout")
        evidence = [f"anchor:{n}={scores[n]:.2f}" for n in anchor_names]
        evidence += [f"heading:{m}" for m in heading_hits]
        evidence += [f"text:{m}" for m in anywhere_hits if m not in heading_hits]
        evidence += [f"layout:{m}" for m in screen_layout]

        # Confidence requires >= 2 independent signals for the "act" band.
        if has_anchor and (heading_hits or anywhere_hits):
            conf = min(0.97, 0.80 + 0.05 * len(set(anywhere_hits) | set(heading_hits))
                       + 0.04 * len(screen_layout) + 0.10 * (best_anchor - 0.75))
        elif len(heading_hits) >= 2 or (heading_hits and len(anywhere_hits) >= 2):
            conf = 0.83
            evidence.append("text_strong")
        elif screen_layout and (heading_hits or anywhere_hits):
            conf = 0.81
            evidence.append("layout_text")
        elif has_anchor and (top_text.strip() or full_text.strip()) and blank < 0.85:
            # single ambiguous anchor -> reassess band, never acts alone. Suppressed
            # on a mostly-blank page where a stray template match is certainly noise.
            conf = 0.70
            evidence.append("anchor_only")
        elif len(anywhere_hits) >= 2:
            conf = 0.72
            evidence.append("text_only")
        else:
            continue
        candidates.append((round(conf, 3), screen, evidence,
                           {"fired": fired, "button": button, "anchor": round(best_anchor, 2)}))

    # --- loading / blank page ---
    # A mostly-blank content area is a transitional/loading page even if the OCR
    # picked up the "ClubGG" title bar. Real form screens are never this blank.
    # Loading requires blank AND no meaningful content -- a real form can have a
    # lot of empty space below a compact form, so blankness alone is not enough.
    meaningful_text = top_text.strip() or full_text.replace("clubgg", "").strip()
    if blank >= 0.82 and not meaningful_text:
        candidates.append((0.82, RegistrationScreen.LOADING, [f"blank_ratio={blank:.2f}"],
                           {"fired": ["blank"]}))

    if not candidates:
        return ScreenDetectionResult(RegistrationScreen.UNKNOWN, 0.3, ["no_rule_matched"],
                                     raw_ocr_text=full_text,
                                     ocr_regions={"top": top_text, "mid": mid_text},
                                     anchors=anchor_data)

    # --- soft history prior: nudge toward allowed transitions ---
    def with_prior(entry):
        conf, screen, ev, sig = entry
        if previous_state is None or screen == previous_state:
            return (conf, screen, ev, sig)
        if is_transition_allowed(previous_state, screen):
            return (min(0.99, conf + 0.04), screen, ev + ["prior:allowed"], sig)
        return (max(0.0, conf - 0.12), screen, ev + ["prior:unexpected"], sig)

    ranked = sorted((with_prior(c) for c in candidates), key=lambda x: x[0], reverse=True)
    conf, screen, evidence, sig = ranked[0]
    alternatives = [(s.value, round(c, 3)) for (c, s, _ev, _sig) in ranked[1:4]]
    margin = conf - (ranked[1][0] if len(ranked) > 1 else 0.0)
    state_scores = {}
    for candidate_conf, candidate_screen, _ev, _sig in ranked:
        state_scores[candidate_screen.value] = max(round(candidate_conf, 3), state_scores.get(candidate_screen.value, 0.0))
    # Trust the top candidate through a close margin only if it rests on >= 2
    # independent signal TYPES (e.g. anchor + heading, or anchor + layout) -- that
    # is real corroboration, not a coincidence with a weak runner-up.
    top_fired = set(sig.get("fired", []))
    strong_top = (
        ("anchor" in top_fired and ("heading" in top_fired or "layout" in top_fired))
        or len(top_fired) >= 3
    )
    if margin < 0.08 and conf < 0.90 and not strong_top:
        return ScreenDetectionResult(
            RegistrationScreen.UNKNOWN,
            round(min(conf, 0.62), 3),
            evidence + [f"ambiguous_margin={margin:.2f}", f"runner_up={ranked[1][1].value}"],
            raw_ocr_text=full_text,
            state_scores=state_scores,
            ocr_regions={"top": top_text, "mid": mid_text},
            anchors=anchor_data,
            alternatives=alternatives,
            signals=sig,
        )
    if conf < CONF_REASSESS:
        return ScreenDetectionResult(RegistrationScreen.UNKNOWN, round(conf, 3),
                                     evidence + ["below_threshold"], raw_ocr_text=full_text,
                                     state_scores=state_scores,
                                     ocr_regions={"top": top_text, "mid": mid_text},
                                     anchors=anchor_data,
                                     alternatives=alternatives, signals=sig)
    if use_history:
        SCREEN_HISTORY.add(screen)
    return ScreenDetectionResult(screen, round(conf, 3), evidence, raw_ocr_text=full_text,
                                 state_scores=state_scores,
                                 ocr_regions={"top": top_text, "mid": mid_text},
                                 anchors=anchor_data,
                                 alternatives=alternatives, signals=sig)


# ── normalized live capture ───────────────────────────────────────────────────
def capture_normalized():
    """Capture the ClubGG client area (owning-window confirmed by the existing
    capture), returning (normalized_pil, metadata) or (None, metadata)."""
    raw = None
    try:
        raw = bot.capture_clubgg_window_image()
    except Exception as e:
        return None, {"error": str(e)}
    if raw is None:
        return None, {"error": "no_capture"}
    w, h = raw.size
    meta = {"orig_width": w, "orig_height": h,
            "canon_width": CANON_W, "canon_height": CANON_H,
            "dpi": raw.info.get("dpi")}
    return normalize_image(raw), meta


# ── stable detection (spec section 6) ─────────────────────────────────────────
def detect_stable(min_confidence=CONF_ACT, gap=0.7):
    """Two consecutive compatible detections. Returns (result, stable: bool)."""
    first_norm, _ = capture_normalized()
    first = detect_registration_state(first_norm)
    time.sleep(gap)
    second_norm, _ = capture_normalized()
    second = detect_registration_state(second_norm)
    stable = (
        first.state == second.state
        and second.confidence >= min_confidence
        and first.state not in (RegistrationScreen.UNKNOWN, RegistrationScreen.LOADING)
    )
    return second, stable


# ── transition map (spec section 7) ───────────────────────────────────────────
TRANSITIONS = {
    RegistrationScreen.WELCOME: {RegistrationScreen.EMAIL_ENTRY, RegistrationScreen.LOADING},
    RegistrationScreen.EMAIL_ENTRY: {RegistrationScreen.VERIFICATION_CODE,
                                     RegistrationScreen.EMAIL_ERROR,
                                     RegistrationScreen.CAPTCHA_OR_CHALLENGE,
                                     RegistrationScreen.LOADING},
    RegistrationScreen.EMAIL_ERROR: {RegistrationScreen.EMAIL_ENTRY,
                                     RegistrationScreen.VERIFICATION_CODE},
    RegistrationScreen.CAPTCHA_OR_CHALLENGE: {RegistrationScreen.EMAIL_ENTRY,
                                              RegistrationScreen.VERIFICATION_CODE},
    RegistrationScreen.VERIFICATION_CODE: {RegistrationScreen.PASSKEY_PROMPT,
                                           RegistrationScreen.PASSWORD_SETUP,
                                           RegistrationScreen.LOADING},
    RegistrationScreen.PASSKEY_PROMPT: {RegistrationScreen.PASSWORD_SETUP,
                                        RegistrationScreen.LOADING},
    RegistrationScreen.PASSWORD_SETUP: {RegistrationScreen.COMPLETE_SIGNUP,
                                        RegistrationScreen.LOADING},
    RegistrationScreen.COMPLETE_SIGNUP: {RegistrationScreen.COUNTRY_DROPDOWN,
                                         RegistrationScreen.PROFILE_SETUP,
                                         RegistrationScreen.PASSKEY_PROMPT,
                                         RegistrationScreen.PROMO,
                                         RegistrationScreen.LOADING},
    RegistrationScreen.COUNTRY_DROPDOWN: {RegistrationScreen.COMPLETE_SIGNUP},
    RegistrationScreen.PROFILE_SETUP: {RegistrationScreen.USERNAME_UNAVAILABLE,
                                       RegistrationScreen.PROMO,
                                       RegistrationScreen.COMPLETED,
                                       RegistrationScreen.LOADING},
    RegistrationScreen.USERNAME_UNAVAILABLE: {RegistrationScreen.PROFILE_SETUP,
                                              RegistrationScreen.PROMO,
                                              RegistrationScreen.COMPLETED},
    RegistrationScreen.PROMO: {RegistrationScreen.COMPLETED, RegistrationScreen.LOADING},
    RegistrationScreen.COMPLETED: set(),
    RegistrationScreen.LOADING: set(RegistrationScreen),  # loading may resolve to anything
}


def is_transition_allowed(prev: RegistrationScreen, nxt: RegistrationScreen) -> bool:
    if prev is None or prev == nxt:
        return True
    if nxt in (RegistrationScreen.UNKNOWN, RegistrationScreen.LOADING,
               RegistrationScreen.MANUAL_INTERVENTION_REQUIRED):
        return True
    return nxt in TRANSITIONS.get(prev, set())


# ── failure bundles (spec section 13) ─────────────────────────────────────────
def save_failure_bundle(pil_image, result: ScreenDetectionResult, *, expected=None,
                        previous=None, last_action=None, meta=None):
    if pil_image is None:
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = os.path.join(DEBUG_BUNDLES_DIR, stamp)
    os.makedirs(out, exist_ok=True)
    norm = normalize_image(pil_image)
    w, h = norm.size
    try:
        pil_image.save(os.path.join(out, "full.png"))
        norm.save(os.path.join(out, "normalized.png"))
        norm.crop((0, 0, w, int(h * 0.22))).save(os.path.join(out, "header.png"))
        norm.crop((0, int(h * 0.22), w, int(h * 0.80))).save(os.path.join(out, "body.png"))
        norm.crop((0, int(h * 0.80), w, h)).save(os.path.join(out, "footer.png"))
        norm.crop((int(w * 0.08), int(h * 0.36), int(w * 0.94), int(h * 0.52))).save(
            os.path.join(out, "validation_region.png"))
    except Exception:
        pass
    metadata = {
        "expected_state": str(expected) if expected else None,
        "detected_state": result.state.value,
        "confidence": result.confidence,
        "evidence": result.evidence,
        "ocr_text": result.raw_ocr_text[:2000],
        "previous_state": str(previous) if previous else None,
        "last_action": last_action,
        "orig_width": pil_image.size[0],
        "orig_height": pil_image.size[1],
        "dpi": (meta or {}).get("dpi"),
        "timestamp": stamp,
    }
    with open(os.path.join(out, "metadata.json"), "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)
    return out


# ── --diagnose-screens (spec section 12) ──────────────────────────────────────
def run_screen_diagnostic():
    bot.enable_windows_dpi_awareness()
    print("[SCREEN] diagnose-screens: capturing ~1/s, no clicks. Ctrl+C to stop.")
    prev = None
    last_state = None
    try:
        while True:
            norm, meta = capture_normalized()
            result = detect_registration_state(norm)
            stable = result.state == last_state
            print(f"[SCREEN] state={result.state.value} confidence={result.confidence:.2f} stable={stable}")
            print(f"[SCREEN] evidence={','.join(result.evidence)}")
            if prev is not None and not is_transition_allowed(prev, result.state):
                print(f"[STATE] transition_allowed=False  {prev.value} -> {result.state.value}")
            if result.state == RegistrationScreen.UNKNOWN or result.confidence < CONF_REASSESS:
                path = save_failure_bundle(norm, result, previous=prev, meta=meta)
                if path:
                    print(f"[SCREEN] saved low-confidence bundle: {path}")
            if result.state not in (RegistrationScreen.UNKNOWN, RegistrationScreen.LOADING):
                prev = result.state
            last_state = result.state
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n[SCREEN] diagnose-screens stopped.")
    return {"success": True}


# ── --replay-screen-tests (spec section 11) ───────────────────────────────────
def run_replay_tests(min_accuracy=0.80):
    os.makedirs(SCREEN_SAMPLES_DIR, exist_ok=True)
    labels = [d for d in os.listdir(SCREEN_SAMPLES_DIR)
              if os.path.isdir(os.path.join(SCREEN_SAMPLES_DIR, d))]
    valid = {s.value for s in RegistrationScreen}
    total = correct = 0
    confusion = {}
    per_label = {}
    missing = []
    for label in sorted(labels):
        files = sorted(glob.glob(os.path.join(SCREEN_SAMPLES_DIR, label, "*.png")))
        if not files:
            missing.append(label)
            continue
        if label not in valid:
            print(f"[REPLAY] WARN: folder '{label}' is not a known screen state; skipping")
            continue
        per_label[label] = {"n": 0, "correct": 0}
        for fp in files:
            try:
                img = Image.open(fp)
            except Exception as e:
                print(f"[REPLAY] cannot open {fp}: {e}")
                continue
            # Pure classification: no history bias between independent samples.
            result = detect_registration_state(img, previous_state=None, use_history=False)
            predicted = result.state.value
            total += 1
            per_label[label]["n"] += 1
            ok = predicted == label
            if ok:
                correct += 1
                per_label[label]["correct"] += 1
            confusion[(label, predicted)] = confusion.get((label, predicted), 0) + 1
            flag = "OK " if ok else "XX "
            print(f"[REPLAY] {flag}{os.path.basename(fp):38s} label={label:18s} "
                  f"pred={predicted:18s} conf={result.confidence:.2f}")
            if not ok:
                # Misclassification reason (spec section 9): alternatives + top evidence.
                alts = ", ".join(f"{s}={c}" for s, c in result.alternatives) or "none"
                print(f"[REPLAY]     reason: runner-ups=[{alts}] evidence={','.join(result.evidence[:5])}")
                if result.raw_ocr_text:
                    print(f"[REPLAY]     ocr(top)={result.ocr_regions.get('top', '')[:70]!r}")

    print("\n[REPLAY] ---- per-label accuracy ----")
    for label, v in sorted(per_label.items()):
        acc = v["correct"] / v["n"] if v["n"] else 0.0
        print(f"   {label:24s} {v['correct']}/{v['n']}  ({acc:.0%})")

    # Confusion matrix: only rows that had at least one misclassification.
    misrows = sorted({lbl for (lbl, pred), _n in confusion.items() if lbl != pred})
    if misrows:
        print("\n[REPLAY] ---- confusion (label -> predicted) ----")
        for lbl in misrows:
            preds = {pred: n for (l, pred), n in confusion.items() if l == lbl}
            parts = ", ".join(f"{p}:{n}" for p, n in sorted(preds.items(), key=lambda kv: -kv[1]))
            print(f"   {lbl:24s} -> {parts}")

    if missing:
        print(f"\n[REPLAY] labels with NO sample screenshots (weak screens): {', '.join(missing)}")
    overall = (correct / total) if total else 0.0
    print(f"\n[REPLAY] overall: {correct}/{total} correct ({overall:.0%}); threshold={min_accuracy:.0%}")
    if total == 0:
        print("[REPLAY] no samples found -- add screenshots under registration_flow/screen_samples/<state>/")
        return {"success": True, "empty": True}
    passed = overall >= min_accuracy
    print(f"[REPLAY] result: {'PASS' if passed else 'FAIL'}")
    return {"success": passed, "accuracy": overall, "total": total, "confusion": confusion}


def ensure_sample_dirs():
    os.makedirs(SCREEN_SAMPLES_DIR, exist_ok=True)
    for s in RegistrationScreen:
        os.makedirs(os.path.join(SCREEN_SAMPLES_DIR, s.value), exist_ok=True)
    return SCREEN_SAMPLES_DIR
