# ClubGG Bot — Full Source Handover

This repository contains the complete source code for the ClubGG **registration**
bot and the **live‑view & control** server. Full source and all rights are
transferred with this handover. (The registration worker still carries
login / session / club-join code for compatibility with older entrypoints, but the
standalone login/session box is not part of this repository.)

## Repository structure

```
registration-box/     Sign-up / registration worker (account creation, nickname,
                       avatar, player-ID, club join) + ops scripts + flow modules
liveview-control/     WebSocket live-view + remote-control server (JPEG/H.264
                       streaming, SendInput mouse/keyboard injection, supervisor)
```

## What is included
- All Python source (`clubgg_bot.py`, flow packages, decoders, verifiers), the
  live‑view/control server, and the operational PowerShell/batch scripts.
- Configuration templates (`.env.example`) and documentation (`README.md`,
  `CDP_SETUP.md`, setup notes) for each box.
- An offline registration unit-test suite (`registration-box/tests/`).

## What is intentionally excluded (and why)
- **Secrets** — real `.env` files, API keys and credentials are NOT included.
  Each box ships a sanitized `.env.example`; supply your own values (see below).
- **Python virtual environments** (`.venv/`) — rebuild from `requirements.txt`.
- **The ClubGG client binaries** (`ClubGG.exe`, Unity `*.dll`, game data) — these
  are ClubGG's own application, not part of this codebase. Install ClubGG yourself.
- **Runtime / capture data** — logs, browser profiles, screen captures, packet
  captures (`*.etl`/`*.pcapng`), and R&D traffic dumps. These are development
  byproducts and may contain account data; they are not needed to run the bot.

## Setup (per box)

1. **Install ClubGG** to `C:\Program Files\ClubGG\` (or update `CLUBGG_EXE_PATH`).
2. **Create a virtual environment** and install dependencies:
   ```
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. **Configure** — copy `.env.example` to `.env` and fill in:
   - Your own Supabase project URL + publishable key (`API_BASE_URL`,
     `SUPABASE_URL`, `API_KEY`).
   - `DEFAULT_PASSWORD_PREFIX` and any box-specific paths.
4. **MITM** — install the mitmproxy CA into the Windows Root certificate store
   (required for `USE_MITM=1`; see each box's `CDP_SETUP.md`).
5. **Display** — the bot is calibrated to a virtual display configured as primary
   at 1920×1080 @ 125% DPI (see `ops/` display scripts). ClubGG must launch into
   that display for the click coordinates to be valid.
6. **Console session** — for unattended runs the bot must run on the machine
   console session (see `ops/` console/return-to-console scripts).

## Running the tests

The registration worker ships an offline unit-test suite (no ClubGG client,
display or network required):

```
cd registration-box
python -m unittest discover -s tests
```

It covers nickname normalization/generation, dashboard-field normalizers
(verification code, player-ID, country), proxy-string parsing, and the MITM
result-addon helpers. See `registration-box/tests/README.md` for details.

## Live‑view & control server (`liveview-control/`)

Run `start_liveview.ps1` (via `liveview_supervisor.ps1` for auto‑restart). It
serves a WebSocket stream of the ClubGG screen and injects mouse/keyboard input.
The JWT secret is read from the machine environment variable
`LIVEVIEW_JWT_SECRET` (set your own; it is never stored in the code). Control is
gated by `LV_ENABLE_CONTROL=1`.

---
*Handover prepared 2026‑12. Configure your own secrets before first run.*
