# Registration unit tests

Offline unit tests for the registration worker's pure logic. They need **no**
ClubGG client, display, network or proxy — every function under test is
side-effect free.

## Running

From the `registration-box/` directory (so `clubgg_bot` is importable):

```powershell
cd registration-box
python -m unittest discover -s tests
```

Add `-v` for per-test output. The suite uses the standard-library `unittest`
runner only (no pytest required). There is deliberately no `tests/__init__.py`,
so run it with `discover -s tests` as shown rather than `-t .`.

## What is covered

| File | Area |
|------|------|
| `test_nickname.py` | Nickname normalization and candidate/variant generation (alphanumeric, letter-first, length-capped). |
| `test_normalizers.py` | Dashboard-field normalizers (verification code, player-ID, country code) and task/worker status predicates. |
| `test_proxy_requests_dict.py` | Proxy-string parsing for the pre-flight egress check, incl. the `host:port:user:pass` provider format. |
| `test_mitm_result_addon.py` | Pure helpers in the MITM result addon (skipped if mitmproxy is not installed). |

These exercise registration logic that is stable and deterministic. UI
automation (screen capture, OCR, window focus, input injection) is intentionally
not unit-tested here, as it requires a live ClubGG client and display.
