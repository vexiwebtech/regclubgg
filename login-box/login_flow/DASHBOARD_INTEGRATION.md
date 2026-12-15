# Dashboard login and club verification

The Windows worker is wired for dashboard-triggered login and club joining. Its local setup checks pass. The dashboard/backend code is not in this checkout; the dashboard trigger and configured upstream proxy still need an end-to-end test.

## Task input

Queue the existing `login_animator` action with `status: "queued"` and an `animator_id`. The account returned by `get-task` must contain its `id`, `name`, `email`, ClubGG password (`clubgg_password` is supported), and selected proxy. Existing login-ready registration status is required. An email mailbox password is not the ClubGG password.

Proxy formats supported by MITM are HTTP/HTTPS URLs, including `http://username:password@host:port`, or `host:port:username:password`. Percent-encode special characters in URL credentials. Separate `proxy_host`, `proxy_port`, `proxy_username`, `proxy_password`, and optional `proxy_scheme` fields are supported. SOCKS upstreams are rejected. Missing required proxy fails before launching the app.

An explicit proxy in the task or its payload overrides the account's stored proxy as a complete snapshot. The account is fetched again before login. If proxy credentials change, the worker starts a new login rather than reusing the previous session.

Login-only task:

```json
{"action":"login_animator","animator_id":"ACCOUNT_UUID","status":"queued"}
```

Login and explicitly request a join:

```json
{
  "action": "login_animator",
  "animator_id": "ACCOUNT_UUID",
  "status": "queued",
  "payload": {
    "join_club": true,
    "club_target": {
      "club_code": "924529",
      "ref_id": "6206-0428",
      "club_id": "OPTIONAL_DASHBOARD_CLUB_UUID"
    }
  }
}
```

`club_code` is the public code used in ClubGG. A dashboard database UUID is a separate identifier. A later `join_club` task can use the same target payload. Merely saving a club on the account does not request an automatic join during login. Do not enqueue `enter_club` for this test; that action has a separate verification path.

## Backend and UI requirements

Keep the existing queue/claim/update API. The worker posts `update-status` for account fields, `complete-task` for successful tasks, and `fail-task` for unsuccessful or unconfirmed tasks, with an `update-task` fallback.

1. Persist the JSON `result` supplied to **both** `complete-task` and `fail-task`, and support `result` on `update-task`. Keep it linked to the task and animator. Do not discard a failed task's result.
2. Accept `login_status="unconfirmed"` alongside existing login states. Accept `club_join_status="unconfirmed"` and preserve explicit `pending`/`rejected` outcomes. A constraint or enum may need updating. Missing evidence must not become pending approval.
3. Display login and club membership independently. A login can succeed while a subsequent join remains unconfirmed or fails. In that case the combined task fails, but the account remains logged in; its task result includes `login_status="logged_in"` and a nested `join` result.
4. Mark login confirmed only from `verified=true` and `verification_status="confirmed"` in the login result. Mark the requested club joined only from the equivalent confirmed join result. Do not derive success from clicks, the task becoming `running`, or a window opening.
5. Store verification codes using the dashboard's existing account-code fields; the worker polls them within the current login task. Keep the existing `verification_required` and timeout UI. `MANUAL_CODE_ENTRY=0` avoids a terminal input prompt.

Existing account status fields remain the primary display updates. Verification details are in task `result`; adding separate account evidence columns is optional. Successful login results include `login_verification` with sanitized API evidence and `session_id`. Successful joins include `join_verification`, club identifiers, `verified`, and `verification_status`. A combined successful task includes these join fields under `result.join`. A combined failed task also retains login verification and the nested join result.

Admin-approval notification monitoring and offline membership reconciliation are deferred. A pending response can be retained, but that workflow has not passed its controlled live test.

## Windows setup and test

From the project root, run:

```powershell
.\.venv\Scripts\python.exe ops\check_session_setup.py --allow-non-admin
.\.venv\Scripts\python.exe login_flow\run_login_worker.py
```

The second command requests elevation when needed. The elevated worker checks the configured CA trust, signing-key availability, installed client build, coordinates, and capture helpers before consuming tasks. Run only one session worker on this Windows desktop. `WORKER_MODE=session` is set by the login entry point; it ignores registration tasks but can consume queued session tasks already present.

First trigger a login-only task and verify its API-confirmed result. Then trigger an explicit join for an account that has not already joined the target club. The worker starts capture before the UI action, keeps recording for delayed replies, stops/exports, decodes, and posts the verdict. A confirmed existing membership or an already-member error is not automatically treated as a fresh successful join.

HTTP/HTTPS authentication traffic follows the local MITM and selected dashboard upstream proxy. Native club evidence is captured separately through Windows NDIS. A Windows HTTP proxy does not, by itself, establish that every raw native TCP connection uses the dashboard proxy; full native routing is not asserted by this integration. The real upstream's availability, credentials, and routing must be checked in the dashboard-triggered test.

No dashboard code or remote schema was changed from this checkout.

## Optional email verification and resend controls

Verification is conditional. An explicit current-session MITM response identifying
email verification is preferred; a visible code prompt is a fallback. HTTP 422
alone never means a code is required. Direct authentication with a nonempty token
on the observed login/finalize endpoint succeeds without entering this flow.

Code entry auto-submits after the final digit. The worker does not click Verify.
`login.dont_ask_again_checkbox`, `login.login_resend_code`, and the optional
`login.login_code_first_box` are coordinate controls. After a rejected code,
GGPass normally focuses the first box again; use the recorded first box only
when refocusing is necessary. No code value is written to the log.

During the same running login task the worker publishes `result.verification`
through `update-task`. States include `awaiting_code`, `checking_code`,
`code_rejected`, `code_expired`, `rate_limited`, `resend_requested`, and
`awaiting_new_code`. Keep account `login_status=verification_required` until
authentication succeeds. Do not fail the parent login solely because one code
is rejected. Show a fresh editable code input after a rejected/expired code;
submit through the existing account `submit-code` API with a fresh timestamp.
Never echo submitted codes in task results or errors.

The dashboard Resend button must enqueue a separate command:

```json
{
  "action": "resend_login_code",
  "animator_id": "CURRENT_ACCOUNT_UUID",
  "status": "queued",
  "payload": {"parent_task_id": "ACTIVE_LOGIN_TASK_UUID"}
}
```

Only the active verification loop claims this command. It rejects unrelated
accounts/parent tasks, clears the previous saved code after clicking, and limits
resends to once per minute. Disable Resend while a request is pending or the
application reports rate limiting. Keep the code input available for the new
email. The parent task remains running throughout verification.

Resend success must be mapped from a captured response, not the click or HTTP
200 alone. `MITM_RULES_PATH` accepts an exact observed host/path and explicit
response field rule with `kind="verification"` and `state="code_sent"`.
Without a validated rule, a resend task reports `verified=false` and
`verification_status="unconfirmed"`; it cannot claim the email was sent.
Wrong-code and required-email categories retain only sanitized event names,
HTTP status and a server-error fingerprint, never raw messages or OTPs.

The user-operated capture on 2026-10-27 validated the required-code response,
two rejected-code responses, a resend/code-sent response, and successful login
plus finalize-additional authentication. Sanitized evidence is saved in
`ops/manual_auth_20261027_114038/analysis.json`; replay fixtures are in
`tests/fixtures/auth_verification_capture.json`. The observed GGPass endpoint
returns HTTP 422 for both required/sent and rejected codes, so use the exact
validated server-error fingerprints and request structure instead of HTTP
status alone. A subsequent bb login using the same device profile confirmed
direct login without a code prompt: login/finalize both returned 201 with tokens,
and no mfaCode was submitted. Evidence is in
`ops/manual_auth_nocode_20261027_122004/analysis.json` and
`tests/fixtures/no_code_login_capture.json`. An expired-code response remains
untested live. Dashboard integration still needs its own
end-to-end validation. The public dashboard bundle is an inspection artifact,
not editable source; this checkout cannot publish those UI changes.
