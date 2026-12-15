# ClubGG Registration Worker

This repo is registration-first. The supported production entrypoint is:

```powershell
cd C:\Users\USER\Downloads\clubgg-bot-cdp\clubgg-bot-cdp\registration_flow
python run_registration_worker.py
```

The worker creates ClubGG/GGPass accounts from dashboard tasks and reports back through the existing bot API payload names. Login, session, and club access code still exists for compatibility with older entrypoints, but it is not part of the primary worker path.

## Registration Architecture

```text
registration_flow/run_registration_worker.py
  sets WORKER_MODE=registration
  imports clubgg_bot.main_task_worker

clubgg_bot.main_task_worker
  heartbeat + realtime listener + poll fallback
  queues register_animator bot_tasks and legacy pending animators

process_bot_task_item
  validates + claims dashboard task
  routes register_animator to handle_registration_bot_task
  ignores login/join/logout in registration mode

perform_registration
  launches ClubGG with WebView2 CDP
  runs register_via_cdp first
  falls back to register_via_pyautogui when enabled
  completes dashboard registration payload
```

> **Note (2026):** In practice ClubGG's UI is **CEF (Vuplex)**, not WebView2, so
> the CDP path never connects and `register_via_pyautogui` (image + OCR) is the
> real production path. The CDP probe is skipped by default
> (`SKIP_CDP_ATTEMPT=1`). Anti-blockage is filesystem/OS-level: per-account CEF
> cache wipe (`RESET_CEF_BROWSER_STATE`), proxy egress check (`VERIFY_PROXY_GEO`),
> and optional MachineGuid rotation (`ROTATE_DEVICE_IDS`). See `CDP_SETUP.md`.

## Dashboard Contract

The registration path preserves these dashboard fields/statuses:

- `preferred_username`
- `preferred_flag_code`
- `preferred_avatar_key`
- `custom_avatar_url`
- `verification_code`
- `verification_code_entered_at`
- `pending_verification`
- `profile_setup_required`
- `nickname_unavailable`
- `username_required`
- `registered`

Nickname conflicts pause the registration worker on the profile step, update the dashboard to `nickname_unavailable`, and wait for a new `preferred_username`.

## Core Files

- `clubgg_bot.py`: registration worker, API compatibility, CDP/PyAutoGUI automation helpers.
- `registration_flow/run_registration_worker.py`: stable registration entrypoint.
- `registration_flow/README.md`: operator notes for the registration-only worker.
- `screenshots/`: registration fallback assets. `screenshots/login/` and `screenshots/club/` are session compatibility assets, not registration core.
- `requirements.txt` and `.env.example`: runtime dependencies and configuration template.

## Runtime Clutter

The repo ignores generated/runtime state with `.gitignore`:

- `.venv/`
- `webview2_data/`
- `webview2_profiles/`
- `__pycache__/`
- logs
- debug screenshots/text
- local `.env`

## Known Placeholders

Avatar and flag selection are part of profile setup. The worker first tries CDP
selectors using `preferred_flag_code` and `preferred_avatar_key`. If CDP cannot
expose the picker/tile clearly and PyAutoGUI fallback is used, add exact
screenshots for the requested values:

- `screenshots/profile_avatar.png`: opens the avatar picker.
- `screenshots/profile_flag.png` or `screenshots/profile_country.png`: opens the flag/country picker.
- `screenshots/avatars/<preferred_avatar_key>.png`: exact avatar tile/button.
- `screenshots/flags/<preferred_flag_code>.png`: exact flag/country tile/button.

Optional confirm buttons can be captured as `btn_profile_avatar_confirm.png` or
`btn_profile_flag_confirm.png` if ClubGG shows a separate picker confirmation.

If selection fails, the worker leaves `registration_status` at
`profile_setup_required`, sets `worker_status` and `current_task` to
`profile_setup_selection_failed`, records `last_error`, and fails the bot task
with that same error code.

Built-in support matrix:

- Flags deterministic CDP/text support: `us, gb, de, ca, br, au, mx, es, fr, it, jp, kr, nl, se, no, dk, pt, pl, tr, ro, in, sg, th, vn, ph, id, my, hk, tw, ae, za, ng`
- Flags screenshot fallback currently present: `pl`
- Avatars deterministic CDP/slot support: `avatar_01` through `avatar_28`
- Avatars screenshot fallback currently present: none
- Unsupported built-ins: none known; failed DOM/slot selection still reports `profile_setup_selection_failed`

`custom_avatar_url` is recognized. Custom ClubGG image upload is not implemented
yet; when the dashboard provides a custom avatar URL, the worker fails profile
setup clearly instead of pretending the upload worked. Use a selectable
`preferred_avatar_key` without `custom_avatar_url` until upload automation is
added.

Login verification uses the same dashboard code fields and requires a fresh
`verification_code_entered_at` value after the login code prompt appears. Optional
PyAutoGUI login-code screenshots are:

- `screenshots/login/input_login_code.png`
- `screenshots/login/btn_login_verify.png`

Club start/join payloads support current frontend fields including
`club_target`, `club_code`, `invite_code`, `ref_id`,
`dashboard_club_record_id`, `club_name`, and manual/saved mode metadata. ClubGG
entry still requires a numeric code for the UI; if only `ref_id` is available,
it is used as the code when numeric, while the raw value is preserved in task
results for dashboard traceability.
