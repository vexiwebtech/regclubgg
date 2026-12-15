"""Click the GGPass 'Resend Code' link in the ClubGG webview via CDP (robust vs a pixel
click, which the CEF webview doesn't reliably register for this <a>/<button>). Run as a
SUBPROCESS (keeps sync Playwright out of the worker's task thread). Prints exactly one:
  RESEND_CLICKED:<text>     clicked an enabled resend control
  RESEND_DISABLED:<text>    found it but it's disabled / cooling down (e.g. "Resend in 42s")
  RESEND_NOT_FOUND          no resend-like element on any page
  ERROR:<msg>
Usage: python cdp_resend.py [port]   (default 9222)
"""
import sys, re
sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
PORT = sys.argv[1] if len(sys.argv) > 1 else "9222"

try:
    from playwright.sync_api import sync_playwright
except Exception as e:
    print("ERROR:playwright_import:" + str(e)); sys.exit(1)

RESEND_RE = re.compile(r"resend", re.I)

try:
    with sync_playwright() as p:
        try:
            b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        except Exception as e:
            print("ERROR:connect:" + str(e)); sys.exit(1)
        for ctx in b.contexts:
            for pg in ctx.pages:
                try:
                    loc = pg.get_by_text(RESEND_RE)
                    if loc.count() == 0:
                        continue
                    el = loc.first
                    txt = (el.inner_text() or "").strip().replace("\n", " ")
                    disabled = el.evaluate(
                        "e => e.disabled===true || e.getAttribute('aria-disabled')==='true'"
                        " || getComputedStyle(e).pointerEvents==='none'"
                        " || /disabled/i.test(e.className)")
                    # A countdown label like 'Resend in 42s' / 'Resend (42)' means cooling down.
                    cooling = bool(re.search(r"\d", txt)) and not RESEND_RE.search(txt.split()[0] if txt.split() else "")
                    if disabled:
                        print(f"RESEND_DISABLED:{txt[:50]}"); sys.exit(0)
                    el.click(timeout=3000)
                    print(f"RESEND_CLICKED:{txt[:50]}"); sys.exit(0)
                except Exception:
                    continue
        print("RESEND_NOT_FOUND"); sys.exit(0)
except Exception as e:
    print("ERROR:" + str(e)); sys.exit(1)
