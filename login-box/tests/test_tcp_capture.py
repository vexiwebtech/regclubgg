import importlib.util
import struct
import unittest

spec = importlib.util.spec_from_file_location("tcp_capture", "ops/analyze_club_tcp.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def block(kind, body):
    body += b"\0" * (-len(body) % 4)
    size = len(body) + 12
    return struct.pack("<II", kind, size) + body + struct.pack("<I", size)


def capture(payload):
    ip = bytearray(20)
    ip[0] = 0x45
    ip[9] = 6
    ip[2:4] = (40 + len(payload)).to_bytes(2, "big")
    tcp = bytearray(20)
    struct.pack_into("!HHI", tcp, 0, 7010, 50000, 100)
    tcp[12] = 0x50
    frame = b"\0" * 12 + b"\x08\x00" + ip + tcp + payload
    header = block(0x0a0d0d0a, struct.pack("<IHHq", 0x1a2b3c4d, 1, 0, -1))
    interface = block(1, struct.pack("<HHI", 1, 0, 65535))
    packet = block(6, struct.pack("<IIIII", 0, 0, 0, len(frame), len(frame)) + frame)
    return header + interface + packet + packet


class CaptureTests(unittest.TestCase):
    def test_deduplicates_and_does_not_infer_success_from_club_id(self):
        result = module.analyze(capture(b"club 924529"), "924529")
        self.assertEqual(1, result["payload_packets"])
        self.assertEqual(1, result["club_id_plaintext_matches"])
        self.assertFalse(result["verified"])
        self.assertEqual("one_sided", result["capture_quality"])

    def test_identifies_possible_tls(self):
        result = module.analyze(capture(b"\x17\x03\x03\x00\x04test"), "924529")
        self.assertEqual(1, result["tls_record_prefixes"])
        self.assertFalse(result["verified"])

    def test_truncated_file(self):
        self.assertEqual([], list(module.packets(b"broken")))
