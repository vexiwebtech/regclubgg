# Login Flow

The worker now confirms login through the current MITM authentication response and joins through decoded Windows NDIS captures. Read [DASHBOARD_INTEGRATION.md](DASHBOARD_INTEGRATION.md) for task payloads, backend result/status requirements, and the test procedure. Run `ops/check_session_setup.py` from the project root before testing; the actual worker requires Administrator access.

Run this worker when you want the window to handle session work only:

- `login_animator`
- `join_club`
- `logout_animator` when it is implemented

```powershell
cd C:\Users\USER\Downloads\clubgg-bot-cdp\clubgg-bot-cdp\login_flow
python run_login_worker.py
```

This worker ignores registration tasks.

Login screenshots stay separate under `screenshots/login/` so registration and
login matching do not get mixed together.

Expected login screenshot filenames:

- `btn_signin.png`
- `input_login_email.png`
- `btn_login_next.png`
- `input_login_password.png`
