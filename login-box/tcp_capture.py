"""PCAPNG parsing and TCP stream diagnostics. No native protocol decoding."""
import ipaddress
import struct
from collections import Counter
from bisect import bisect_right
from typing import NamedTuple


class Packet(NamedTuple):
    source_ip: str
    target_ip: str
    source_port: int
    target_port: int
    sequence: int
    flags: int
    payload: bytes
    timestamp: float


def parse_frame(frame, link, timestamp=0):
    if link == 1:
        if len(frame) < 14:
            return None
        protocol = int.from_bytes(frame[12:14], "big")
        offset = 14
        for _ in range(2):
            if protocol not in (0x8100, 0x88a8):
                break
            if len(frame) < offset+4:
                return None
            protocol = int.from_bytes(frame[offset+2:offset+4], "big")
            offset += 4
        if protocol not in (0x0800, 0x86dd):
            return None
    elif link in (101, 228, 229):
        offset = 0
    elif link == 113:  # Linux cooked capture, useful for offline fixtures.
        offset = 16
    else:
        return None
    ip = frame[offset:]
    if not ip:
        return None
    version = ip[0] >> 4
    if version == 4:
        if len(ip) < 20:
            return None
        header = (ip[0] & 15)*4
        end = int.from_bytes(ip[2:4], "big")
        if header < 20 or end < header+20 or end > len(ip) or ip[9] != 6 or int.from_bytes(ip[6:8], "big") & 0x3fff:
            return None
        source, target = str(ipaddress.ip_address(ip[12:16])), str(ipaddress.ip_address(ip[16:20]))
    elif version == 6:
        if len(ip) < 40:
            return None
        end = 40 + int.from_bytes(ip[4:6], "big")
        if end > len(ip):
            return None
        source, target = str(ipaddress.ip_address(ip[8:24])), str(ipaddress.ip_address(ip[24:40]))
        protocol, header = ip[6], 40
        for _ in range(8):
            if protocol == 6:
                break
            if protocol not in (0, 43, 60, 51) or header+2 > end:
                return None  # Includes fragments: no guessed fragment reassembly.
            next_protocol, length = ip[header:header+2]
            header += (length+2)*4 if protocol == 51 else (length+1)*8
            protocol = next_protocol
        if protocol != 6 or header+20 > end:
            return None
    else:
        return None
    tcp = ip[header:end]
    if len(tcp) < 20:
        return None
    source_port, target_port, sequence = struct.unpack_from("!HHI", tcp)
    tcp_header = (tcp[12] >> 4)*4
    if tcp_header < 20 or tcp_header > len(tcp):
        return None
    flags = tcp[13]
    return Packet(source, target, source_port, target_port, sequence, flags, tcp[tcp_header:], timestamp)


def parse_pcapng(data, diagnostics=None):
    diagnostics = diagnostics if diagnostics is not None else Counter()
    offset, endian, interfaces = 0, "<", []
    while offset < len(data):
        if len(data)-offset < 12:
            diagnostics["truncated_blocks"] += 1
            break
        if data[offset:offset+4] == b"\x0a\x0d\x0d\x0a":
            magic = data[offset+8:offset+12]
            if magic not in (b"\x4d\x3c\x2b\x1a", b"\x1a\x2b\x3c\x4d"):
                diagnostics["invalid_blocks"] += 1
                break
            endian = "<" if magic[0] == 0x4d else ">"
            interfaces = []
        kind, size = struct.unpack_from(endian+"II", data, offset)
        if size < 12 or size % 4 or offset+size > len(data):
            diagnostics["truncated_blocks"] += 1
            break
        if struct.unpack_from(endian+"I", data, offset+size-4)[0] != size:
            diagnostics["invalid_blocks"] += 1
            break
        body = data[offset+8:offset+size-4]
        if kind == 1 and len(body) >= 8:
            link = struct.unpack_from(endian+"H", body)[0]
            resolution = 1e-6
            opt = 8
            while opt+4 <= len(body):
                code, length = struct.unpack_from(endian+"HH", body, opt)
                opt += 4
                if code == 0 or opt+length > len(body):
                    break
                if code == 9 and length == 1:
                    value = body[opt]
                    resolution = (2.0 ** -(value & 127)) if value & 128 else (10.0 ** -value)
                opt += (length+3) & ~3
            interfaces.append((link, resolution))
        elif kind == 6:
            diagnostics["packet_blocks"] += 1
            if len(body) < 20:
                diagnostics["invalid_packets"] += 1
            else:
                interface, high, low, captured, original = struct.unpack_from(endian+"IIIII", body)
                if interface >= len(interfaces) or captured > len(body)-20:
                    diagnostics["invalid_packets"] += 1
                elif captured < original:
                    diagnostics["truncated_packets"] += 1
                else:
                    link, resolution = interfaces[interface]
                    packet = parse_frame(body[20:20+captured], link, ((high << 32)|low)*resolution)
                    if packet is None:
                        diagnostics["unsupported_or_invalid_packets"] += 1
                    else:
                        diagnostics["parsed_tcp_packets"] += 1
                        yield packet
        offset += size


def stream_summary(packets):
    """Count unique TCP sequence ranges, gaps and conflicting retransmissions."""
    packets = list(packets)
    if not packets:
        return {"unique_bytes":0, "gap_bytes":0, "conflicting_bytes":0, "duplicate_bytes":0}
    anchor = packets[0].sequence
    chunks = []
    for packet in packets:
        if not packet.payload:
            continue
        sequence = (packet.sequence + bool(packet.flags & 2)) & 0xffffffff
        relative = ((sequence-anchor+0x80000000) & 0xffffffff)-0x80000000
        chunks.append((relative, packet.payload))
    intervals, starts = [], []
    conflicts = duplicates = gaps = unique = 0
    for start, payload in sorted(chunks, key=lambda item: item[0]):
        end = start + len(payload)
        index = max(0, bisect_right(starts, start)-1)
        while index < len(intervals):
            prior_start, prior = intervals[index]
            if prior_start >= end:
                break
            overlap_start = max(start, prior_start)
            overlap_end = min(end, prior_start+len(prior))
            if overlap_end > overlap_start:
                left = payload[overlap_start-start:overlap_end-start]
                right = prior[overlap_start-prior_start:overlap_end-prior_start]
                same = sum(a == b for a, b in zip(left, right))
                duplicates += same
                conflicts += len(left)-same
            index += 1
        last_end = intervals[-1][0]+len(intervals[-1][1]) if intervals else start
        if end > last_end:
            new_start = max(start, last_end)
            new_payload = payload[new_start-start:]
            if intervals:
                gaps += max(0, start-last_end)
            intervals.append((new_start, new_payload))
            starts.append(new_start)
            unique += len(new_payload)
    return {"unique_bytes":unique, "gap_bytes":gaps, "conflicting_bytes":conflicts, "duplicate_bytes":duplicates}



def diagnose(data, server_port=7010, local_port=None):
    diagnostics = Counter()
    streams = {}
    client_packets = server_packets = client_payload = server_payload = 0
    opening_client, opening_server = set(), set()
    for packet in parse_pcapng(data, diagnostics):
        if server_port not in (packet.source_port, packet.target_port) and (local_port is None or local_port not in (packet.source_port, packet.target_port)):
            continue
        server = packet.source_port == server_port or (local_port is not None and packet.target_port == local_port)
        key = (packet.source_ip, packet.source_port, packet.target_ip, packet.target_port)
        streams.setdefault(key, []).append(packet)
        if server:
            server_packets += 1
            server_payload += bool(packet.payload)
            if packet.flags & 2 and packet.flags & 16:
                opening_server.add((packet.target_ip, packet.target_port, packet.source_ip, packet.source_port))
        else:
            client_packets += 1
            client_payload += bool(packet.payload)
            if packet.flags & 2 and not packet.flags & 16:
                opening_client.add((packet.source_ip, packet.source_port, packet.target_ip, packet.target_port))
    summaries = [stream_summary(group) for group in streams.values()]
    quality = "bidirectional" if client_payload and server_payload else "one_sided" if client_packets or server_packets else "empty"
    return {"capture_quality":quality, "client_packets":client_packets, "server_packets":server_packets,
            "client_payload_packets":client_payload, "server_payload_packets":server_payload,
            "opening_handshake_observed":bool(opening_client & opening_server),
            "stream_count":len(streams), "unique_payload_bytes":sum(s["unique_bytes"] for s in summaries),
            "gap_bytes":sum(s["gap_bytes"] for s in summaries),
            "conflicting_bytes":sum(s["conflicting_bytes"] for s in summaries),
            "parser_diagnostics":dict(diagnostics), "wire_decoding_performed":False,
            "verified":False, "status":"unconfirmed"}
