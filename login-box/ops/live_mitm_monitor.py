"""Manual sign-in observation; STOP file restores the prior system proxy."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mitm_system_proxy import enable, restore

RUN = ROOT / "ops" / "live_mitm"
RUN.mkdir(exist_ok=True)
stop = RUN / "STOP"
stop.unlink(missing_ok=True)
state = RUN / "state.json"

def status(**values):
    state.write_text(json.dumps(values), encoding="utf-8")

proxy = None
try:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = os.environ.copy()
    env["MITM_RESULT_PATH"] = str(RUN / "results.json")
    env["MITM_DISCOVERY_PATH"] = str(RUN / "traffic.jsonl")
    with (RUN / "proxy.log").open("w", encoding="utf-8") as output:
        proxy = subprocess.Popen([str(ROOT / ".venv/Scripts/mitmdump.exe"), "--listen-host", "127.0.0.1", "--listen-port", str(port), "--set", "flow_detail=0", "-s", str(ROOT / "registration_flow/mitm_result_addon.py")], env=env, cwd=str(ROOT), stdout=output, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 15
        while True:
            if proxy.poll() is not None:
                raise RuntimeError("mitmdump exited; inspect proxy.log")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Proxy startup timed out")
                time.sleep(0.2)
        enable("127.0.0.1", port)
        install = r"C:\Program Files\ClubGG"
        launcher = subprocess.run(["powershell.exe", "-NoProfile", "-Command", "$p = Start-Process -FilePath 'C:\\Program Files\\ClubGG\\launcher.exe' -WorkingDirectory 'C:\\Program Files\\ClubGG' -Verb RunAs -PassThru -ErrorAction Stop; Write-Output $p.Id"], cwd=install, capture_output=True, text=True)
        if launcher.returncode != 0:
            raise RuntimeError("Launcher elevation failed: " + launcher.stderr.strip())
        launcher_pid = int(launcher.stdout.strip())
        status(status="watching", port=port, proxy_pid=proxy.pid, launcher_pid=launcher_pid, started_at=time.time())
        deadline = time.monotonic() + 1800
        while not stop.exists() and time.monotonic() < deadline:
            if proxy.poll() is not None:
                raise RuntimeError("Proxy stopped unexpectedly")
            time.sleep(1)
except Exception as exc:
    status(status="error", error=str(exc))
finally:
    restore()
    if proxy is not None and proxy.poll() is None:
        proxy.terminate()
        try:
            proxy.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proxy.kill()
    if state.exists():
        data = json.loads(state.read_text())
        data["proxy_restored"] = True
        if data.get("status") == "watching":
            data["status"] = "stopped"
        state.write_text(json.dumps(data))
