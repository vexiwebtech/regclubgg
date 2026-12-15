# ClubGG LOGIN worker — new-server setup

This worker is self-contained: it has its own `.venv`, its own coordinates, and
its own readiness check. Moving it to a fresh Windows box is the checklist below.
`ready: true` from `ops\check_session_setup.py` means all 15 local checks pass.

## 0. Prerequisites on the box
- Windows Server / Windows 10+ (x64).
- Python 3.11 (x64) installed with **Add to PATH** (python.org).
- The box must have a **real interactive console session** (see §4) — capture is
  blind over a disconnected RDP session.

## 1. Run the bootstrap (elevated)
```powershell
# from an Administrator PowerShell, in the repo root
powershell -ExecutionPolicy Bypass -File ops\bootstrap_new_server.ps1
```
It creates `.venv`, installs `requirements.txt`, generates + trusts the mitmproxy
CA, copies `.env.example`→`.env` if missing, and prints the readiness report.

## 2. Fill in `.env`
Edit the copied `.env`:
- `API_BASE_URL`, `API_KEY` — the dashboard API.
- `USE_MITM=1` (or `USE_MITMPROXY=1`), `USE_COORDINATES=1`.
- `NATIVE_CAPTURE_ENABLED=1`, `USE_DASHBOARD_PROXY=1`, `REQUIRE_DASHBOARD_PROXY=1`.
- `VERIFICATION_CODE_TIMEOUT_SECONDS=300`, `MANUAL_CODE_ENTRY=0`, `ENABLE_IMAP_CODE_POLLING=0`.
- `CLUBGG_EXE_PATH` / launcher path if ClubGG is not at the default location.
The dashboard supplies each account's proxy per task; no proxy lives in `.env`.

## 3. Install ClubGG
- Install to `C:\Program Files\ClubGG` (launcher at `...\launcher.exe`).
- The **build must match** the native decoder: `check_session_setup.py` reports
  `native_decoder_build_matches`. If it is `false`, the installed `GameAssembly.dll` /
  `global-metadata.dat` differ from what `club_native_decoder.supported_build` expects —
  native club-join evidence will not decode until the decoder is updated for that build.
- Only **one** ClubGG may run per machine (single machine-wide instance).

## 4. Console session + GPU display (so capture is not blind OR blank)
The CEF UI is a GPU hardware overlay. It renders and is capturable ONLY when BOTH
are true, and BOTH were separately responsible for two weeks of "login failed"
(2026-11 client test):

**4a. A live console session (not blind).** autologon, single-session, `tscon`
to redirect the RDP session back to the console on disconnect, no lock screen.
Without this: cursor stuck at (0,0), "screen grab failed", focused=False.
- Run `ops\return_to_console.ps1` (shipped) from a SYSTEM scheduled task on
  TerminalServices event 24 (session disconnect) so the worker's session returns
  to the console automatically. It recognises `run_login_worker`.

**4b. A GPU-backed PRIMARY display (not blank).** A plain console session is NOT
enough on a GPU-less VM (Microsoft Basic Display Adapter): ClubGG's CEF/Unity
content renders BLANK — the worker logs `focused=True capture_blocked=False` yet
`button-band OCR empty (blank band)` for the full 90s and times out. The fix that
actually makes ClubGG paint:
- Install a **Virtual Display Driver (VDD)**. Use MikeTheTech's **MttVDD, release
  25.7.23** (SignPath-signed — no test-signing), from GitHub
  `itsmikethetech/Virtual-Display-Driver`. HardwareId `Root\MttVDD`. Install
  elevated: stage `SignedDrivers\<arch>\VDD\*` into `C:\VirtualDisplayDriver`,
  `pnputil /add-driver MttVDD.inf`, then `devcon install MttVDD.inf "Root\MttVDD"`
  (devcon.exe is in the release's `Dependencies\`). You only need the driver, not
  the 163 MB "VDD Control.exe" GUI.
- **EXACT display config that makes coordinates.json valid (match it):** VDD as
  **PRIMARY**, **1920×1080**, **125% scaling (DPI 120)** → ClubGG opens at a
  **418×780** client, which is where the login/promo/join coords were recorded.
  - `ops\set_vdd_primary.py` (shipped) → VDD primary at 1920×1080.
  - `ops\set_vdd_dpi.py` → 125% via the undocumented DisplayConfig DPI API (no
    logoff). (If missing from the package, it's in the sign-up box's repo copy.)
  - Verify DPI-AWARE: `primary 1920 x 1080 DPI 120 = 125 %`.
- Run BOTH at **logon** (scheduled task, AtLogon, highest privileges, console
  user's session) so a reboot restores the exact display.
- NOTE: read window geometry **DPI-aware** (`SetProcessDpiAwareness(2)`); a
  DPI-unaware `GetWindowRect` misreports the 418×780 window as 334×624 at 125%
  (this cost real debugging time — don't trust a non-DPI-aware reading).

**4c. Dedicate the console to the bot (no competing foreground).** Because the
overlay only paints when ClubGG is the SOLE actively-rendered foreground, do NOT
run other interactive apps (VS Code, browsers, RDP desktops) on this console while
the worker runs — they intermittently steal the foreground and the capture goes
blank. A dedicated bot box with nothing else on its console is the whole point of
this migration. (See memory: *ClubGG console session for unattended runs*,
*ClubGG CEF GPU-overlay capture*, *ClubGG client-test phase*.)

## 5. Coordinates
`coordinates.json` ships with the repo (login + club + promo points). They are
**resolution-specific**. If the new box's client area differs from where they
were recorded (`window.client_width/height`), re-capture with
`tools\record_login_button.py`. `check_session_setup.py` only checks presence,
not correctness.

## 6. Verify and run
```powershell
.\.venv\Scripts\python.exe ops\check_session_setup.py --allow-non-admin   # expect ready:true
# unattended, auto-restart, ELEVATED:
ops\start_session_worker_forever.cmd
```
The worker runs in `WORKER_MODE=session`: it consumes `login_animator` /
`resend_login_code` / join tasks and ignores registration tasks. It must run
**elevated** (synthetic input requires it; `administrator` is a readiness check).

## What is already done / verified in-repo
- Dedicated `.venv` with mitmproxy 11, pyautogui, opencv, supabase, etc.
- Login start-screen detection hardened (diagnostics + fast-exit; no blind 90s wait).
- Post-login promo handled deterministically from the MITM page-load signal, then
  dismissed via *Don't-show* + neutral click above — **never** the Confirm web link
  or the window X.
- Email-code flow: dashboard-polled code with a freshness guard, wrong/expired-code
  re-prompt, and dashboard-triggered + auto Resend (`login_resend_code`). 300s window.
- Full test suite (123 tests) passes on the dedicated venv.
