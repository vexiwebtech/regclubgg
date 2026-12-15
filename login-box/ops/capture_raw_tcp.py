"""Elevated, short-lived raw IP capture; persists only TCP 7010 packets."""
import json
import socket
import struct
import time
from pathlib import Path

RUN = Path(__file__).resolve().parent / "live_tcp_raw"
RUN.mkdir(exist_ok=True)
state = RUN / "state.json"

def block(kind, body):
    body += b"\0" * (-len(body) % 4)
    size = len(body) + 12
    return struct.pack("<II", kind, size) + body + struct.pack("<I", size)

raw = None
try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("172.65.176.216", 7010))
        local = route.getsockname()[0]
    raw = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_IP)
    raw.bind((local, 0))
    raw.ioctl(socket.SIO_RCVALL, socket.RCVALL_ON)
    raw.settimeout(1)
    count = 0
    state.write_text(json.dumps({"status":"capturing", "seconds":25}))
    with (RUN / "clubgg.pcapng").open("wb") as output:
        output.write(block(0x0a0d0d0a, struct.pack("<IHHq", 0x1a2b3c4d, 1, 0, -1)))
        output.write(block(1, struct.pack("<HHI", 101, 0, 65535)))
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            try:
                packet = raw.recv(65535)
            except socket.timeout:
                continue
            if len(packet) < 40 or packet[0] >> 4 != 4 or packet[9] != 6:
                continue
            ihl = (packet[0] & 15) * 4
            if len(packet) < ihl + 20:
                continue
            source, target = struct.unpack_from("!HH", packet, ihl)
            if 7010 not in (source, target):
                continue
            stamp = int(time.time() * 1000000)
            output.write(block(6, struct.pack("<IIIII", 0, stamp >> 32, stamp & 0xffffffff, len(packet), len(packet)) + packet))
            count += 1
    state.write_text(json.dumps({"status":"stopped", "packets":count}))
except Exception as exc:
    state.write_text(json.dumps({"status":"error", "error":str(exc)}))
finally:
    if raw is not None:
        try:
            raw.ioctl(socket.SIO_RCVALL, socket.RCVALL_OFF)
        finally:
            raw.close()
