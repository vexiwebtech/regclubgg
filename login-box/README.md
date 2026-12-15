> Current verification status: a native decoder is implemented for the analyzed ClubGG build. It decoded the saved search/request/response exchange for club **924529**: `err_cd=0`, `is_auto_approve=true`, internal `club_no=137192`, referral `6206-0428`. That recorded join is confirmed. Native live capture is opt-in and may still miss replies; missing or ambiguous evidence remains unconfirmed. This historical result does not assert current membership.


# ClubGG Registration Bot — Full Automation (Instant Trigger)

## Architecture

```
┌─────────────────────┐    Realtime WS     ┌─────────────────────┐
│     Dashboard       │  ──────────────►   │    Windows VPS      │
│                     │                     │                     │
│  Create Animator    │    bot-api REST     │  clubgg_bot.py      │
│  + email            │  ◄──────────────►  │  ├─ Realtime listener│
│  + email_password   │                     │  ├─ Poll fallback   │
│  + proxy            │                     │  ├─ IMAP reader     │
│                     │                     │  └─ PyAutoGUI       │
│  Enter verif. code  │                     │                     │
│  See results        │                     │  ClubGG.exe         │
└─────────────────────┘                     └─────────────────────┘
```

**Instant trigger**: When you click "Create Animator" on the dashboard, the bot receives a Realtime websocket event and starts registration immediately — no polling delay.

## Folder Structure

```
server/bot/
├── clubgg_bot.py           ← Main bot (run this)
├── bot.py                  ← Email-only module (legacy)
├── capture_screenshots.py  ← Interactive screenshot capture tool
├── verify_screenshots.py   ← Test if screenshots match on screen
├── setup.bat               ← Windows one-click setup
├── requirements.txt        ← Python dependencies
├── .env.example            ← Environment template
├── .env                    ← Your config (create from .env.example)
└── screenshots/            ← Put ClubGG UI screenshots here
    ├── README.txt
    ├── btn_join.png
    ├── btn_next.png
    ├── btn_verify.png
    ├── btn_skip.png
    ├── btn_confirm.png
    ├── input_email.png
    ├── input_code.png
    ├── input_password.png
    ├── input_nickname.png
    └── checkbox_terms.png
```

## Quick Start (Windows VPS)

### Step 1: Run setup
```cmd
setup.bat
```
This installs Python deps, creates folders, and copies `.env.example`.

### Step 2: Configure `.env`
```cmd
notepad .env
```
Set `CLUBGG_EXE_PATH` to where ClubGG is installed on the VPS.

### Step 3: Install ClubGG
Install the ClubGG desktop app on the VPS. Open it once to make sure it runs.

### Step 4: Capture screenshots
```cmd
python capture_screenshots.py
```
This guides you through capturing each button/field from ClubGG.

**Required screenshots** (10 total):

| File | What to capture |
|------|----------------|
| `btn_join.png` | The "Join" / "Sign Up" button on login screen |
| `btn_next.png` | The "Next" button (red/pink) |
| `btn_verify.png` | The "Verify" button on code screen |
| `btn_skip.png` | The "Skip" button on survey |
| `btn_confirm.png` | The "Confirm" button at final step |
| `input_email.png` | Empty email input field |
| `input_code.png` | First digit box of verification code |
| `input_password.png` | Empty password field |
| `input_nickname.png` | Empty nickname field |
| `checkbox_terms.png` | Unchecked terms checkbox |

**How to capture manually:**
1. Open ClubGG on the VPS
2. Use **Win+Shift+S** (Snipping Tool) to crop each element tightly
3. Save as PNG in the `screenshots/` folder

### Step 5: Verify screenshots
```cmd
python verify_screenshots.py
```
Checks that each screenshot exists and can be matched on screen.

### Step 6: Start the bot
```cmd
python clubgg_bot.py
```

## The 13-Step Registration Flow

| Step | Action | Method |
|------|--------|--------|
| 1 | Click "Join" | Image match → coordinate fallback |
| 2 | Enter email | From database |
| 3 | Click "Next" | Image match → coordinate fallback |
| 4 | Wait for verification code | IMAP email polling |
| 5 | Enter verification code | PyAutoGUI keyboard |
| 6 | Click "Verify" | Image match → coordinate fallback |
| 7 | Set password | Auto-generated (HeroXX1234) |
| 8 | Click "Next" | Image match → coordinate fallback |
| 9 | Set nickname | Animator name (max 15 chars) |
| 10 | Click "Next" | Image match → coordinate fallback |
| 11 | Skip survey | Image match → coordinate fallback |
| 12 | Accept terms | Image match |
| 13 | Click "Confirm" | Image match → coordinate fallback |

## Trigger Modes

### Instant (Primary) — Supabase Realtime
- Bot connects via websocket to `animators` table
- When dashboard creates an animator → INSERT event fires immediately
- Bot picks up the task in <1 second

### Polling (Fallback) — HTTP
- Every 60 seconds, bot queries `GET ?action=pending`
- Safety net if websocket disconnects
- Both modes feed into same deduplication queue

## Dashboard ↔ Bot Flow

1. **You** create animator on dashboard (email + password + proxy)
2. **Bot** receives instant Realtime event → starts ClubGG registration
3. **Bot** reads verification code from email via IMAP
4. **Bot** submits code to dashboard API
5. **Bot** completes registration on ClubGG
6. **Bot** reports back: player ID, username, password
7. **Dashboard** shows "Registered" status in real-time

## Email Provider Support

| Provider | IMAP Server | Notes |
|----------|-------------|-------|
| Gmail | `imap.gmail.com` | Needs App Password if 2FA on |
| Outlook/Hotmail | `outlook.office365.com` | |
| Yahoo | `imap.mail.yahoo.com` | |
| Web.de | `imap.web.de` | |
| GMX | `imap.gmx.net` | |

## Coordinate Calibration

The bot tries image recognition first (confidence 0.8), then falls back to hardcoded screen coordinates. Default coordinates are for **1920×1080**. If your VPS uses a different resolution, update the `pyautogui.click(x, y)` fallback values in `clubgg_bot.py`.

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Bot doesn't start | Check `.env` has `API_BASE_URL` and `API_KEY` |
| "pyautogui not found" | `pip install pyautogui` |
| Screenshots don't match | Retake at exact VPS resolution & DPI |
| IMAP login fails | Use App Password for Gmail, check credentials |
| ClubGG won't launch | Verify `CLUBGG_EXE_PATH` in `.env` |
| No verification code | Check spam, increase timeout (default 120s) |
| Realtime not connecting | Check `SUPABASE_URL` in `.env` |
| Websocket keeps disconnecting | Normal — auto-reconnects in 5s, poll fallback covers gaps |


### MITM verification

Enable with `USE_MITM=1`. Install mitmproxy and trust its CA in the Windows account running WebView2 for HTTPS inspection. Certificate checks remain enabled. `MITM_CAPTURE_HOSTS` is a comma-separated host allowlist (default `clubgg.com,ggpass.com`, including subdomains); add the actual application API hosts if different. Capture stores only top-level boolean verification fields and club identifiers, with query strings removed. Writes are atomic. Login and club joins can use fresh explicit proxy confirmations alongside existing UI checks. Unrecognized or nested response schemas remain unknown and use existing UI checks. Proxy startup waits up to ten seconds for the listener; a new launch replaces the previous managed proxy.


### Native ClubGG login and join confirmation

In MITM mode the bot sets the current Windows user's HTTP/HTTPS system proxy to the local listener. Normal process exit restores the prior settings; forced process termination cannot run cleanup. Run the bot and ClubGG under the same Windows account. The MITM CA must already be trusted by that account. Native application proxy/certificate compatibility requires a live check.

With `USE_MITM=1`, login detection requires a fresh API authentication verdict; blocked capture is not evidence. Club joins require a fresh verdict matching the requested club, otherwise return `join_unconfirmed`. CDP waits in login flows are skipped. Existing UI automation still performs the input/click actions.

Set `MITM_CAPTURE_HOSTS` to the observed API hosts. Results include endpoint paths and response key names for allowed hosts even when no verdict is recognized; response values are limited to verification fields. If the API uses nested fields or status codes, copy `registration_flow/mitm_rules.example.json`, replace its placeholders using observed API semantics, and set `MITM_RULES_PATH` to its absolute path. Rules match an exact host/path, require HTTP 2xx and an exact typed success value, and optionally correlate the club from the JSON request. Example rules are placeholders, not confirmed ClubGG endpoints. Non-JSON and WebSocket protocols are not decoded by this addon.


### Direct TCP diagnostics

`ops/capture_club_tcp.ps1` runs an elevated, passive, ten-minute capture restricted to TCP port 7010, with a 64 MB circular file. Create `ops/live_tcp/STOP` to stop early. It exports `ops/live_tcp/clubgg.pcapng` and removes its filter on normal exit. It refuses to proceed when it detects existing packet filters or a running packet capture. Packet captures contain raw application traffic and stay local.

Run `.venv\Scripts\python.exe ops/analyze_club_tcp.py ops/live_tcp/clubgg.pcapng --club 924529` after capture stops. The analyzer counts payload bytes, possible TLS record prefixes, and plaintext club ID matches without printing packet contents. This is protocol discovery, not a join verifier: all results remain unconfirmed until an actual acceptance message has been decoded. It does not decrypt TLS or reassemble application messages.


The offline `ops/inspect_club_protocol.py` tool reads IL2CPP v31 metadata and validates table bounds and field tokens. The installed client exposes `P_Club_Join_REQ` (`club_no`, `club_Apply_memo`, `referrer_user_id`), `P_Club_Join_RES` (`err_cd`, `is_auto_approve`), `P_Club_Join_Approve_INFO` (`club_no`, `is_approve`), and `P_Club_Join_INFO` (`club_no`). The inventory is saved to `ops/live_tcp/protocol_schema.json`. These names establish message schemas, not the wire layout or success-code values. The captured port 7010 payload remains undecoded binary, with no valid zlib stream found. The capture began after connection establishment, so lack of TLS record prefixes does not establish absence of encryption. No runtime client changes or protection bypasses were performed. Join verification must stay unconfirmed until decoded response values and request correlation are available.


Further Windows-only diagnostics: `capture_club_tcp.ps1 -CapturePort <ClubGG-local-port> -RunName <new-directory>` can capture the current connection by its local TCP port; this captured both directions in `ops/live_tcp_localport`. A port changes on reconnect, so discover the current one with `Get-NetTCPConnection` for the ClubGG process each time. `ops/watch_club_debug.py --pid <ClubGG-PID> --seconds 30` listens to the standard Windows DBWIN channel without attaching a debugger or changing the client. It refuses to take over an existing listener. It stores only recognized club protocol names and selected numeric/boolean fields; observed messages remain unconfirmed until protocol semantics and correlation are validated. Silence in a short idle sample does not establish that action-triggered messages are unavailable.


### Join verification implementation

`join_verification.py` evaluates decoded native events in session/time order. It distinguishes `unconfirmed`, `pending`, `rejected`, and `confirmed`. The analyzed client handler treats native `err_cd=0` as success. A checksum-validated, build-validated, correlated `Club_Join_RES` with `is_auto_approve=true` confirms the join; success with auto-approval disabled stays pending. Auto-approval from search settings or a protocol definition alone is never proof of membership. Matching server approval/join notifications can confirm membership only after the internal `club_no` has been explicitly mapped to the public club code. The verifier never assumes those identifiers are equal. Events from debug diagnostics or packet captures are not accepted as decoded events.

The bot consumes optional `NATIVE_EVENTS_PATH` JSONL and publishes its session context alongside it as `<path>.session.json` at launch. The decoder retains original capture timestamps and produces records with `source: "native_decoder"`, `decoded: true`, `session_id`, `captured_at`, `direction: "client"` or `"server"`, `message`, and `fields`. Join requests additionally need `request_id` and the public `club_code` from an explicit mapping; responses lacking a club identifier need the same `request_id`. Fields contain decoded protocol values, with actual booleans rather than strings. A protocol name copied from metadata is not an event. `club_native_decoder.py` and `ops/decode_club_capture.py` now produce these events. Automated verification requires `checksum_valid=true` and `build_validated=true` in addition to decoded-message provenance. Wire request IDs can be zero/reused; the adapter assigns a per-request identity and correlates only one outstanding request on the same connection within 30 seconds.

`ops/verify_join_events.py <events.jsonl> --session <events.jsonl.session.json> --club <code>` evaluates an existing decoded-event file offline. Use `--success-codes` only for validated native protocol codes. `JOIN_VERIFICATION_TIMEOUT` controls the live evidence wait (0?120 seconds). Missing evidence returns `join_unconfirmed`; accepted requests without membership confirmation return `join_pending_confirmation`; a correlated rejection returns `join_rejected`. Click completion never overrides these outcomes, including when MITM is disabled. Unverified entry clicks also cannot claim club access.

`tcp_capture.py` parses Ethernet/VLAN, raw IPv4/IPv6, and both PCAPNG byte orders. It reports truncated/unsupported packets, timestamp resolution, per-connection directions, handshake presence, stream gaps, retransmissions, sequence wrap, and conflicting bytes. It deliberately rejects fragmented or truncated IP packets rather than guessing their contents. `ops/analyze_club_tcp.py <capture.pcapng> --local-port <port> --out <report.json>` emits those diagnostics without printing raw account data. Handshake presence is not proof of complete traffic capture, and a two-way stream is not proof of membership.

`ops/capture_club_tcp.ps1 -RunName <new-name>` now follows the current ClubGG local TCP ports automatically, adding filters when connections change. It preserves existing captures, checks for other captures, and reports export errors. It may still miss packets; review the diagnostic report each time. Launcher detection prefers `launcher.exe` and launches it with the install directory as the working directory. No live rejoin is needed to run the unit tests.


### Native decoder: validated historical result and live integration

The repaired live pipeline passed a fresh leave/search/rejoin test in `ops/netsh_retest_bb5778bc/join_verdict.json`: `scope=capture_attempt`, `verified=true`, club `924529`, correlated `Club_Join_RES` with `err_cd=0` and `is_auto_approve=true`. The final trace contains both directions, six supported decoded events, zero TCP gaps and no conflicting bytes.

For active monitoring, `capture_club_netsh.ps1 -RunName <active-run> -ExportOnly -Snapshot` reads already-written ETL buffers without stopping the recorder or changing its state. Optional session/events/club arguments decode into `snapshot_join_verdict.json`. Snapshots use separate output files; the caller should use a separate snapshot events path too. Active traces can contain unflushed per-CPU buffers: this test's snapshot contained the join response while the matching request only appeared after stopping/flushing. An unconfirmed snapshot is therefore provisional; stop and perform the final export before reporting an unresolved attempt. Snapshots require no new elevation after recording has started.

Receive diagnostics: `-FilterMode endpoint` filters by the active ClubGG server IP instead of TCP fields, and refuses to capture when no endpoint is found. It follows newly observed server endpoints and records packet counters in `counters.log`. Add `-ProbeReceive` to make one TCP connection without sending application data; `probe.json` records its local port. This diagnostic does not change club membership. Compare app and probe traffic using `python ops/capture_receive_health.py <pcapng> --probe <probe.json>`. The report separates receive visibility from membership verification. Endpoint filtering may include other connections to the same server IP; it remains opt-in until live validation succeeds.

Capture defaults to `-Components nics`, matching the adapter capture that produced the historical two-way join exchange. `-Components all` remains available for diagnostics. The later `live_retest_1bcedeff6b` capture using all components contained leave, search and join requests but no server packets. Changing component selection is a diagnostic adjustment; receive capture must still be validated before another membership test. See [Microsoft's pktmon documentation](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/pktmon-start).

The recovered framing uses four 32-bit rolling FSM states, deterministic padding, and a 32-bit checksum formed by XORing the four MD5 words. `native_codec.py` implements the transform and its inverse; `club_native_decoder.py` uses the known protocol header to recover candidate club frames and accepts only exact message schemas with matching native checksums. This is application-layer unscrambling, not TLS decryption or cryptographic server authentication. It does not patch or attach to the game, change its protections, or submit network commands.

The analyzed club group is **93**. Message codes are search request/response **1041/1042**, join request/response **1051/1052**, approval info **1053**, join info **1054**, and leave request/response **5041/5042**. The regular native envelope is ten bytes, including relay and delay flags. Relayed envelopes are not decoded. Only the fields needed for club verification are retained; application memos, profile names and images are discarded.

The saved `ops/live_tcp/clubgg.pcapng` contains a search response mapping public club code `924529` to internal club number `137192`, a join request for that internal club with referral `6206-0428`, and the following server join response with `err_cd=0` and `is_auto_approve=true`. Each frame validates against its native checksum. The result is saved in `ops/live_tcp/join_verdict.json`, with sanitized events in `ops/live_tcp/native_events.jsonl`. This confirms that recorded attempt, not every later attempt or current membership.

Reproduce the result with:

```powershell
.\.venv\Scripts\python.exe ops/decode_club_capture.py ops/live_tcp/clubgg.pcapng --club 924529
```

To enable native capture around bot join attempts, set `NATIVE_CAPTURE_ENABLED=1` and run the bot worker as Administrator. `NATIVE_EVENTS_PATH` is optional; when omitted the worker uses `registration_flow/native_events.jsonl`. The worker now starts Windows `netsh trace` through `ops/capture_club_netsh.ps1` before clicks, stops/exports it afterward, runs the decoder, and consumes the resulting session-scoped events. It does not prompt for elevation inside background task processing; lack of elevation returns `capture_unavailable` before clicking Join. Existing capture files are retained in a unique `ops/join_<id>` folder. Failed capture/export/decoding never marks a join successful. `NATIVE_SUCCESS_CODES` defaults to `[0]` for the analyzed handler.

The receive-capture repair was validated in `ops/netsh_check_cb4ae2c0`: the NDIS trace contains 238 server packets on the actual ClubGG connection, with server payload, and a separately identified successful TCP probe handshake. All 329 exported packets parsed, with zero TCP gaps or conflicting bytes in this sample. The old pktmon recorder missed incoming packets on this machine, even though packet counters recorded receive activity. This establishes receive visibility, not a new join verdict. The idle sample contained no supported club messages.

The netsh helper accepts `-RunName <unique-name> -Seconds 600`, optional `-ProbeReceive` for diagnostics, and the same `-SessionContext`, `-EventsPath`, `-ClubCode` arguments used by the bot manager. Create the run directory's `STOP` file to finish. `-ExportOnly` regenerates PCAPNG and analysis from an existing trace without elevation or another capture. Export reads provider event 1001 and retains only complete, untruncated Ethernet packets using the installed NDIS provider manifest. ETL provider filtering via `Get-WinEvent -FilterHashtable` returned no records on this system; export instead filters the decoded event records. No converter executable or additional capture driver is required. Capture is restricted to the single currently connected IPv4 server and refuses ambiguous or absent endpoints; a change of server IP during capture can still leave an attempt unconfirmed. See [Microsoft netsh trace documentation](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/netsh-trace).

The decoder checks the installed binary and metadata SHA-256 hashes against the analyzed build before allowing automated verification. An updated client requires renewed analysis. It currently decodes complete supported frames beginning at captured TCP payload boundaries, and consecutive supported frames in the same payload. It cannot reconstruct missing bytes or arbitrarily segmented/coalesced unknown messages; such captures can remain unconfirmed even when a join worked. Native checksums and correlation guard the positive result; capture completeness is reported separately.

`requirements-analysis.txt` contains optional Python libraries for offline PE/disassembly research. Runtime capture and decoding use the existing Python environment and Windows tools. The metadata layouts were checked against the [published Il2CppDumper definitions](https://github.com/Perfare/Il2CppDumper/tree/master/Il2CppDumper/Il2Cpp). No external GUI capture app is required.
