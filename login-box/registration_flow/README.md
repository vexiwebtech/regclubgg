# Registration Worker

Run this worker when you want the window to handle account creation only.

```powershell
cd C:\Users\USER\Downloads\clubgg-bot-cdp\clubgg-bot-cdp\registration_flow
python run_registration_worker.py
```

This worker accepts:

- `register_animator`
- legacy pending registration records

It ignores session tasks such as login and join club.
