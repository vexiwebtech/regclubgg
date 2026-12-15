"""Manage a bounded Windows packet capture for one bot join attempt."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from club_native_decoder import supported_build

ROOT=Path(__file__).resolve().parent


class NativeCapture:
    def __init__(self,club_code,session_id,started_at,events_path):
        self.club_code=str(club_code)
        self.session_id=session_id
        self.started_at=started_at
        self.events_path=Path(events_path).resolve()
        self.name="join_"+uuid.uuid4().hex
        self.directory=ROOT/"ops"/self.name
        self.process=None

    def state(self):
        try:
            return json.loads((self.directory/"state.json").read_text(encoding="utf-8-sig"))
        except (OSError,ValueError):
            return {}

    def start(self,timeout=20):
        if sys.platform!="win32" or not ctypes.windll.shell32.IsUserAnAdmin():
            return {"success":False,"error":"Native packet capture requires the bot worker to run as Administrator"}
        install=Path(r"C:\Program Files\ClubGG")
        try:
            compatible=supported_build(install/"GameAssembly.dll",install/"ClubGG_Data/il2cpp_data/Metadata/global-metadata.dat")
        except OSError as exc:
            return {"success":False,"error":str(exc)}
        if not compatible:
            return {"success":False,"error":"Client build differs from the validated native decoder build"}
        self.directory.mkdir(parents=True,exist_ok=False)
        context=self.directory/"session.json"
        context.write_text(json.dumps({"session_id":self.session_id,"started_at":self.started_at}),encoding="utf-8")
        command=["powershell.exe","-NoProfile","-ExecutionPolicy","Bypass","-File",
                 str(ROOT/"ops/capture_club_netsh.ps1"),"-RunName",self.name,"-Seconds","300",
                 "-SessionContext",str(context),"-EventsPath",str(self.events_path),"-ClubCode",self.club_code]
        self.process=subprocess.Popen(command,cwd=str(ROOT),stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            state=self.state()
            if state.get("status")=="capturing":
                return {"success":True,"capture_directory":str(self.directory)}
            if state.get("status")=="error" or self.process.poll() is not None:
                return {"success":False,"error":state.get("detail","Capture helper exited before becoming ready")}
            time.sleep(0.2)
        (self.directory/"STOP").touch()
        return {"success":False,"error":"Native capture startup timed out"}

    def stop(self,timeout=45):
        if self.process is None:
            return {"success":False,"error":"Capture was not started"}
        (self.directory/"STOP").touch()
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            state=self.state()
            if state.get("status") in ("stopped","error"):
                return {"success":state["status"]=="stopped","error":state.get("detail"),"capture_directory":str(self.directory)}
            if self.process.poll() is not None:
                return {"success":False,"error":"Capture helper exited without a final state"}
            time.sleep(0.2)
        return {"success":False,"error":"Capture export/decoding timed out; STOP was requested"}
