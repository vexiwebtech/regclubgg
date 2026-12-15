# ClubGG Bot — CDP Edition (WebView2 Remote Debugging)

## Why this approach
ClubGG runs as a **WebView2 (Chromium) app** inside a Win32 shell. It
blocks synthetic input from PyAutoGUI, Win32 PostMessage, PyWinAuto, and
UIAutomation. The only reliable software-only path is to talk to the
embedded Chromium engine **directly via the DevTools Protocol (CDP)**.

The bot launches ClubGG with this env var:

```
WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9222
```

Then uses Playwright to attach to `http://127.0.0.1:9222` and click real
DOM elements — no synthetic input, no blocking.

## Setup (Windows VPS)

```cmd
pip install -r requirements.txt
playwright install chromium
```

## Run

```cmd
python clubgg_bot.py
```

The bot will:
1. Restart itself as Administrator if needed
2. Snapshot existing pending animators (these are IGNORED)
3. Listen for NEW animators via Realtime + poll fallback
4. For each new animator: launch ClubGG with CDP → connect via Playwright
   → fill form fields directly in the DOM → submit
5. If CDP fails to come up (older WebView2), fall back to PyAutoGUI image
   clicks (likely to fail but worth trying)

## .env keys

```
API_BASE_URL=https://<project>.supabase.co/functions/v1/bot-api
API_KEY=<anon-key>
SUPABASE_URL=https://<project>.supabase.co
CLUBGG_EXE_PATH=C:\Program Files (x86)\ClubGG\launcher.exe

# CDP
CDP_PORT=9222
CDP_HOST=127.0.0.1
CDP_CONNECT_TIMEOUT=45

# Set to 1 to disable image-click fallback entirely
DISABLE_PYAUTOGUI_FALLBACK=0
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `CDP endpoint did not appear within 45s` | WebView2 may be too old or sandboxed. Update Edge WebView2 Runtime. |
| `No CDP page found` | ClubGG hasn't loaded its UI yet — increase `CDP_CONNECT_TIMEOUT`. |
| Bot still uses old animators | Restart bot — it only processes animators created AFTER startup. |
| Click selectors don't match | ClubGG UI may use different button text. Check `page.url` in logs and adjust selectors in `register_via_cdp()`. |
