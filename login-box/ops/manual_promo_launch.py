"""Launch ClubGG through the MITM for a MANUAL login, hold capture alive, then
restore the system proxy. No UI automation - a human logs in by hand while
discovery records every api.clubgg.com endpoint (promo included).

Stop early by creating ops/manual_promo_stop.flag; otherwise it tears down
after MAX_HOLD seconds. Teardown always restores the Windows system proxy.
"""
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BASE)
sys.path.insert(0, BASE)

BB_ID = os.environ.get("MANUAL_ANIMATOR_ID", "0969f9ad-a835-46cf-a8f4-6aea5386ce34")
SENTINEL = os.path.join(BASE, "ops", "manual_promo_stop.flag")
MAX_HOLD = int(os.environ.get("MANUAL_HOLD_SECONDS", "1800"))

import clubgg_bot as b


def main():
    try:
        os.remove(SENTINEL)
    except FileNotFoundError:
        pass

    animator = b.fetch_animator(BB_ID)
    if not animator:
        print("FETCH_FAILED: could not load animator", BB_ID, flush=True)
        return 2
    print("ANIMATOR:", animator.get("name"), animator.get("email"), flush=True)
    print("DISCOVERY:", os.environ.get("MITM_DISCOVERY_PATH"), flush=True)

    ok = b.launch_clubgg_with_cdp(animator)
    print("LAUNCH:", ok, flush=True)
    if not ok:
        try:
            b.stop_mitm_forwarder()
        except Exception as exc:
            print("stop_mitm error:", exc, flush=True)
        return 3

    print("READY: ClubGG is up and routed through capture. Log in by hand now.", flush=True)
    start = time.time()
    try:
        while time.time() - start < MAX_HOLD:
            if os.path.exists(SENTINEL):
                print("STOP sentinel seen; tearing down", flush=True)
                break
            time.sleep(3)
        else:
            print("MAX_HOLD reached; tearing down", flush=True)
    finally:
        try:
            b.kill_clubgg()
        except Exception as exc:
            print("kill_clubgg error:", exc, flush=True)
        try:
            b.stop_mitm_forwarder()
        except Exception as exc:
            print("stop_mitm error:", exc, flush=True)
        print("TEARDOWN complete; system proxy restored", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
