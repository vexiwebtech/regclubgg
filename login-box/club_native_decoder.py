"""Decode checksum-validated club messages from an existing PCAPNG capture.

The per-frame recovery uses the known public protocol header, reverses the weak
rolling scramble and validates the native checksum. It does not decrypt TLS.
Other message contents are never exported. Missing/corrupt frames stay unknown.
"""
import hashlib
import json
import struct
from pathlib import Path
from native_codec import recover_system_frame
from tcp_capture import parse_pcapng

METADATA_SHA256 = "7c4d018a640ad10e0b4b2c470c786bf120fac55a37aadff4efbe517203222430"
BINARY_SHA256 = "ba33181c7dba494f1b74395a87f49ced4c144386a9edaf4da2c5731cf820a02f"
# The migrated server build was compared with the archived decoder analysis:
# 73 normalized protocol sections and join field order match. See
# ops/migration/native_comparison.json and protocol_current.json. A live
# confirmation still requires a checksum-valid, correlated current response.
SUPPORTED_BUILDS = {
    (BINARY_SHA256, METADATA_SHA256),
    ("5a5078230686ee42373552023ff0249074b074511f77d32be5008f69984c3e0d",
     "54e6da94c3e316048967ac82800afc826f82cfb04197ba20099a66675d2534f9"),
    # Build auto-updated 2026-10-31; validated 2026-11-08 by live capture on both a
    # confirmed auto-approve join and an already-requested approval club: every club
    # frame decoded with a valid native checksum, so the protocol/scramble is
    # unchanged. The only other change is the socket port (7010 -> 7000), handled by
    # _detect_game_port below.
    ("49959d508f3f10a2c6191fe88ba445ebd54197274bb2f3694d3ed5f3cc77f7d0",
     "a5c5d9458aa8170985448bc3b473b28929f8bcad48d02e55bee7eae158be9aef"),
}
MESSAGES = {1041:"Club_Join_Search_REQ",1042:"Club_Join_Search_RES",1051:"Club_Join_REQ",
            1052:"Club_Join_RES",1053:"Club_Join_Approve_INFO",1054:"Club_Join_INFO",
            5041:"Club_Leave_Club_REQ",5042:"Club_Leave_Club_RES"}


class Reader:
    def __init__(self,data):
        self.data,self.offset=data,0
    def take(self,size):
        if size<0 or self.offset+size>len(self.data):
            raise ValueError("Truncated message field")
        result=self.data[self.offset:self.offset+size]
        self.offset+=size
        return result
    def integer(self):
        return struct.unpack("<i",self.take(4))[0]
    def boolean(self):
        value=self.take(1)[0]
        if value not in (0,1):
            raise ValueError("Invalid boolean")
        return bool(value)
    def string(self,encoding="ascii"):
        size=struct.unpack("<H",self.take(2))[0]
        if size>4096:
            raise ValueError("String too large")
        value=self.take(size)
        if size and value[-1]!=0:
            raise ValueError("Expected terminated string")
        return value[:-1].decode(encoding) if size else ""
    def finished(self):
        if self.offset!=len(self.data):
            raise ValueError("Unexpected trailing message bytes")


def parse_message(payload):
    if len(payload)<10:
        raise ValueError("Missing native protocol header")
    length,high,low,request=struct.unpack_from("<4H",payload)
    if length!=len(payload) or high!=93 or low not in MESSAGES:
        raise ValueError("Not a supported club message")
    if payload[8]!=0 or payload[9] not in (0,1):
        raise ValueError("Relay/invalid envelope is unsupported")
    reader=Reader(payload[10:])
    if low==1041:
        fields={"club_code":reader.string("utf-8"),"referrer_user_id":reader.string()}
    elif low==1042:
        fields={"err_cd":reader.integer(),"referrer_user_id":reader.string(),"is_auto_approve":reader.boolean(),
                "club_no":reader.integer(),"club_code":reader.string()}
        # Remaining search fields include names/images. Consume but do not retain them.
        reader.string("utf-8")
        reader.string("utf-8")
        for _ in range(3):reader.string()
        reader.integer()
        reader.string("utf-8")
        reader.take(1)  # membership level enum byte
    elif low==1051:
        fields={"club_no":reader.integer()}
        reader.string("utf-8")  # application memo is private, discard
        fields["referrer_user_id"]=reader.string()
    elif low==1052:
        fields={"err_cd":reader.integer(),"is_auto_approve":reader.boolean()}
    elif low==1053:
        fields={"club_no":reader.integer(),"is_approve":reader.boolean()}
    elif low==1054:
        fields={"club_no":reader.integer()}
    elif low==5041:
        fields={"club_no":reader.integer(),"club_code":reader.string()}
    else:
        fields={"err_cd":reader.integer(),"club_no":reader.integer()}
    reader.finished()
    return {"message":MESSAGES[low],"request_id":request,"fields":fields}


def decode_packet(data,max_search=1024):
    result=[]
    for candidate in recover_system_frame(data,max_search=max_search,high_code=93,plaintext_only=True,allowed_low=MESSAGES):
        try:
            message=parse_message(candidate["payload"])
        except (ValueError,UnicodeError,struct.error):
            continue
        result.append({**message,"frame_length":candidate["frame_length"],"checksum_valid":True,
                       "validation":"native_checksum_and_message_schema"})
    # Ambiguous frame recovery is never confirmation.
    return result if len(result)==1 else []


def supported_build(binary,metadata):
    pair = (hashlib.sha256(Path(binary).read_bytes()).hexdigest(),
            hashlib.sha256(Path(metadata).read_bytes()).hexdigest())
    return pair in SUPPORTED_BUILDS


# The club protocol historically rode TCP 7010; the 2026-10-31 build moved it to
# 7000. The port is not fixed across builds, so detect it from the capture (which is
# already filtered to the single game-server IP) as the well-known low port carrying
# payload, instead of hard-coding one value.
CLUB_PORT_HINTS=(7010,7000)


def _detect_game_port(packets):
    from collections import Counter
    counts=Counter(min(packet.source_port,packet.target_port) for packet in packets if packet.payload)
    for hint in CLUB_PORT_HINTS:
        if hint in counts:
            return hint
    for port,_ in counts.most_common():
        if port!=443:
            return port
    return None


def decode_capture(data,session_id,club_code=None,build_validated=False,game_port=None):
    events=[]
    seen=set()
    mappings={}
    pending=[]
    packets=list(parse_pcapng(data))
    if game_port is None:
        game_port=_detect_game_port(packets)
    # Each TCP payload start is a candidate frame boundary. This deliberately does
    # not invent boundaries inside missing data. Later decoded frames can survive gaps.
    for packet in packets:
        if game_port is None or game_port not in (packet.source_port,packet.target_port) or not packet.payload:
            continue
        identity=(packet.source_ip,packet.source_port,packet.target_ip,packet.target_port,packet.sequence,packet.payload)
        if identity in seen:
            continue
        seen.add(identity)
        server=packet.source_port==game_port
        flow=(packet.target_ip,packet.target_port,packet.source_ip,packet.source_port) if server else (packet.source_ip,packet.source_port,packet.target_ip,packet.target_port)
        offset=0
        while offset+21<=len(packet.payload):
            decoded=decode_packet(packet.payload[offset:])
            if not decoded:
                break
            message=decoded[0]
            frame_start=packet.sequence+offset
            offset+=message.pop("frame_length")
            event={**message,"captured_at":packet.timestamp,"direction":"server" if server else "client",
                   "source":"native_decoder","decoded":True,"session_id":session_id,
                   "connection_id":"|".join(map(str,flow)), "build_validated":build_validated,
                   "wire_request_id":message["request_id"]}
            if event["message"]=="Club_Join_REQ":
                event["request_id"]=event["connection_id"]+":"+str(frame_start)
            events.append(event)
    # Restore network time order before correlating across directions/interfaces.
    events.sort(key=lambda event:event["captured_at"])
    for event in events:
        fields=event["fields"]
        flow=event["connection_id"]
        name=event["message"]
        if name=="Club_Join_Search_RES" and event["direction"]=="server" and fields.get("err_cd")==0:
            mappings[(flow,str(fields["club_no"]))]=str(fields["club_code"])
        if name=="Club_Join_REQ" and event["direction"]=="client":
            mapped=mappings.get((flow,str(fields["club_no"])))
            if mapped:
                event["club_code"]=mapped
            pending.append(event)
        if name=="Club_Join_RES" and event["direction"]=="server":
            candidates=[request for request in pending if request["connection_id"]==flow
                        and request["wire_request_id"]==event["wire_request_id"]
                        and 0<=event["captured_at"]-request["captured_at"]<=30]
            if len(candidates)==1:
                request=candidates[0]
                event["request_id"]=request["request_id"]
                event["correlated_request_time"]=request["captured_at"]
                event["club_code"]=request.get("club_code")
                event["fields"]["club_no"]=request["fields"]["club_no"]
                pending.remove(request)
    return events
