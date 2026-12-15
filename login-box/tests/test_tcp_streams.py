import ipaddress
import struct
import unittest
from collections import Counter
from tcp_capture import Packet, parse_frame, parse_pcapng, stream_summary, diagnose


def block(kind, body, endian="<"):
    body += b"\0"*(-len(body)%4)
    size = len(body)+12
    return struct.pack(endian+"II",kind,size)+body+struct.pack(endian+"I",size)


def frame(source=7010, target=40000, seq=100, payload=b"test", ipv6=False, flags=24):
    tcp=bytearray(20)
    struct.pack_into("!HHI",tcp,0,source,target,seq)
    tcp[12]=0x50
    tcp[13]=flags
    if ipv6:
        ip=bytearray(40);ip[0]=0x60;ip[6]=6
        struct.pack_into("!H",ip,4,len(tcp)+len(payload))
        ip[8:24]=ipaddress.ip_address("2001:db8::1").packed
        ip[24:40]=ipaddress.ip_address("2001:db8::2").packed
    else:
        ip=bytearray(20);ip[0]=0x45;ip[9]=6
        struct.pack_into("!H",ip,2,len(ip)+len(tcp)+len(payload))
    return bytes(ip+tcp+payload)


def capture(frames, endian="<", truncated=False):
    data=block(0x0a0d0d0a,struct.pack(endian+"IHHq",0x1a2b3c4d,1,0,-1),endian)
    data+=block(1,struct.pack(endian+"HHI",101,0,65535),endian)
    for value in frames:
        data+=block(6,struct.pack(endian+"IIIII",0,0,1000000,len(value),len(value)+int(truncated))+value,endian)
    return data


class StreamTests(unittest.TestCase):
    def test_ipv6_and_big_endian(self):
        values=list(parse_pcapng(capture([frame(ipv6=True)], ">")))
        self.assertEqual(1,len(values))
        self.assertEqual("2001:db8::1",values[0].source_ip)
        self.assertEqual(1,values[0].timestamp)

    def test_direction_and_handshake(self):
        data=capture([frame(40000,7010,flags=2,payload=b""),frame(flags=18,payload=b""),frame(40000,7010),frame()])
        result=diagnose(data)
        self.assertTrue(result["opening_handshake_observed"])
        self.assertEqual("bidirectional",result["capture_quality"])
        self.assertFalse(result["verified"])

    def test_truncated_payload_is_reported_not_decoded(self):
        diagnostics=Counter()
        self.assertEqual([],list(parse_pcapng(capture([frame()],truncated=True),diagnostics)))
        self.assertEqual(1,diagnostics["truncated_packets"])

    def test_sequence_overlap_gap_conflict_and_wrap(self):
        def packet(seq,payload):return Packet("a","b",1,7010,seq,24,payload,0)
        result=stream_summary([packet(100,b"abcd"),packet(102,b"cXef"),packet(110,b"xy")])
        self.assertEqual(8,result["unique_bytes"])
        self.assertEqual(4,result["gap_bytes"])
        self.assertEqual(1,result["conflicting_bytes"])
        self.assertEqual(1,result["duplicate_bytes"])
        wrapped=stream_summary([packet(0xfffffffe,b"abcd"),packet(2,b"ef")])
        self.assertEqual(6,wrapped["unique_bytes"])
        self.assertEqual(0,wrapped["gap_bytes"])

    def test_vlan_and_unsupported_link(self):
        raw=frame()
        tagged=b"\0"*12+b"\x81\x00\x00\x01\x08\x00"+raw
        self.assertEqual(b"test",parse_frame(tagged,1).payload)
        self.assertIsNone(parse_frame(raw,999))

    def test_local_port_can_identify_rewritten_server_port(self):
        result=diagnose(capture([frame(443,40000),frame(40000,443)]),local_port=40000)
        self.assertEqual("bidirectional",result["capture_quality"])

    def test_corrupt_block_is_reported(self):
        diagnostics=Counter()
        data=capture([frame()])+b"corrupt"
        list(parse_pcapng(data,diagnostics))
        self.assertEqual(1,diagnostics["truncated_blocks"])
