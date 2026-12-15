# Registration Worker

Run this worker for the supported ClubGG signup flow. It is registration-only:
it claims account creation work and leaves login/session/club tasks for the
separate compatibility workers.

```powershell
cd C:\Users\USER\Downloads\clubgg-bot-cdp\clubgg-bot-cdp\registration_flow
python run_registration_worker.py
```

This worker accepts:

- `register_animator`
- legacy pending registration records

It preserves dashboard registration statuses such as `pending_verification`,
`profile_setup_required`, `nickname_unavailable`, `username_required`, and
`registered`.

Profile setup requires dashboard-provided `preferred_username`,
`preferred_flag_code`, and `preferred_avatar_key`. The worker selects flag and
avatar before submitting the nickname so nickname retries keep the requested
profile values.

CDP selection is attempted first. If PyAutoGUI fallback is needed, provide:

- `screenshots/profile_avatar.png`
- `screenshots/profile_flag.png` or `screenshots/profile_country.png`
- `screenshots/avatars/<preferred_avatar_key>.png`
- `screenshots/flags/<preferred_flag_code>.png`
