"""Decode a saved club capture and write sanitized events plus a verification report."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from club_native_decoder import decode_capture,supported_build
from join_verification import JoinVerifier
from tcp_capture import diagnose


def atomic_json(path,value,jsonl=False):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    descriptor,temporary=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor,"w",encoding="utf-8") as output:
            if jsonl:
                for event in value:output.write(json.dumps(event)+"\n")
            else:
                json.dump(value,output,indent=2)
        os.replace(temporary,path)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)


def run(args):
    if not supported_build(args.binary,args.metadata):
        raise ValueError("Installed client build does not match the analyzed decoder build; refusing to verify")
    data=args.capture.read_bytes()
    if args.session:
        context=json.loads(args.session.read_text())
        session=context["session_id"]
        started=context["started_at"]
        scope="capture_attempt"
    else:
        session="historical-"+hashlib.sha256(data).hexdigest()[:16]
        started=0
        scope="historical_capture"
    events=decode_capture(data,session,args.club,build_validated=True)
    verifier=JoinVerifier(args.club,session,started,[0])
    for event in events:verifier.feed(event)
    report={**verifier.result(),"scope":scope,"decoder_build_validated":True,
            "decoded_events":len(events),"capture":diagnose(data),
            "target_messages":[{k:event[k] for k in ("message","direction","captured_at","fields")}
                               for event in events if event.get("club_code")==args.club
                               or event["fields"].get("club_code")==args.club]}
    events_path=args.events_out or args.capture.parent/"native_events.jsonl"
    report_path=args.report or args.capture.parent/"join_verdict.json"
    atomic_json(events_path,events,jsonl=True)
    atomic_json(report_path,report)
    print(json.dumps({"verification_status":report["verification_status"],"club_code":args.club,
                      "scope":scope,"decoded_events":len(events),"report":str(report_path)}))
    return report


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("capture",type=Path)
    parser.add_argument("--club",required=True)
    parser.add_argument("--session",type=Path)
    parser.add_argument("--events-out",type=Path)
    parser.add_argument("--report",type=Path)
    parser.add_argument("--binary",default=r"C:\Program Files\ClubGG\GameAssembly.dll")
    parser.add_argument("--metadata",default=r"C:\Program Files\ClubGG\ClubGG_Data\il2cpp_data\Metadata\global-metadata.dat")
    args=parser.parse_args()
    try:
        run(args)
    except (OSError,ValueError,KeyError) as exc:
        parser.exit(2,str(exc)+"\n")
