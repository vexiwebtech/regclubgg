"""Inspect PCAPNG TCP payloads without printing account data or guessing success."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tcp_capture import diagnose
import argparse
import json
import math
from collections import Counter
import struct
from pathlib import Path


def tcp_packet(frame, link=1):
    offset = 14 if link == 1 else 0
    if link == 1 and frame[12:14] == b"\x81\x00":
        offset += 4
    if len(frame) < offset + 20 or frame[offset] >> 4 != 4:
        return None
    ihl = (frame[offset] & 15) * 4
    if ihl < 20 or frame[offset + 9] != 6 or int.from_bytes(frame[offset+6:offset+8], "big") & 0x3fff:
        return None
    tcp = offset + ihl
    if len(frame) < tcp + 20:
        return None
    source, target, sequence = struct.unpack_from("!HHI", frame, tcp)
    if 7010 not in (source, target):
        return None
    header = (frame[tcp+12] >> 4) * 4
    if header < 20:
        return None
    end = min(len(frame), offset + int.from_bytes(frame[offset+2:offset+4], "big"))
    return source, target, sequence, frame[tcp+header:end]


def packets(data):
    offset = 0
    endian = "<"
    links = []
    while offset + 12 <= len(data):
        if data[offset:offset+4] == b"\x0a\x0d\x0d\x0a":
            endian = "<" if data[offset+8:offset+12] == b"\x4d\x3c\x2b\x1a" else ">"
            links = []
        kind, size = struct.unpack_from(endian + "II", data, offset)
        if size < 12 or size % 4 or offset + size > len(data):
            break
        if struct.unpack_from(endian + "I", data, offset+size-4)[0] != size:
            break
        body = data[offset+8:offset+size-4]
        if kind == 1 and len(body) >= 8:
            links.append(struct.unpack_from(endian + "H", body)[0])
        elif kind == 6 and len(body) >= 20:
            interface, _, _, captured, _ = struct.unpack_from(endian + "IIIII", body)
            if interface < len(links) and captured <= len(body)-20:
                packet = tcp_packet(body[20:20+captured], links[interface])
                if packet:
                    yield packet
        offset += size


def analyze(data, club):
    seen = set()
    byte_counts = Counter()
    summary = {"payload_packets": 0, "client_bytes": 0, "server_bytes": 0, "club_id_plaintext_matches": 0, "tls_record_prefixes": 0, "verified": False, "status": "unconfirmed"}
    for source, target, seq, payload in packets(data):
        identity = (source, target, seq, payload)
        if identity in seen or not payload:
            continue
        seen.add(identity)
        byte_counts.update(payload)
        summary["payload_packets"] += 1
        summary["server_bytes" if source == 7010 else "client_bytes"] += len(payload)
        summary["club_id_plaintext_matches"] += payload.count(club.encode())
        if len(payload) >= 5 and payload[0] in (20,21,22,23) and payload[1] == 3 and payload[2] <= 4:
            summary["tls_record_prefixes"] += 1
    total = sum(byte_counts.values())
    summary["entropy_bits_per_byte"] = round(-sum((count / total) * math.log2(count / total) for count in byte_counts.values()), 4) if total else 0
    summary["wire_format"] = "undecoded_binary" if total else "no_payload"
    summary["bidirectional_payload"] = summary["client_bytes"] > 0 and summary["server_bytes"] > 0
    summary["capture_quality"] = "bidirectional" if summary["bidirectional_payload"] else "one_sided" if total else "empty"
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("capture", type=Path)
    parser.add_argument("--club", default="924529")
    parser.add_argument("--local-port", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    data = args.capture.read_bytes()
    result = {**analyze(data, args.club), **diagnose(data, local_port=args.local_port)}
    report = json.dumps(result, indent=2)
    if args.out:
        args.out.write_text(report, encoding="utf-8")
    print(report)
