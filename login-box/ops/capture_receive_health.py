"""Report receive visibility separately for the app and an optional TCP probe."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tcp_capture import parse_pcapng


def receive_health(data, probe_port=None, server_port=7010):
    diagnostics = Counter()
    flows = {}
    for packet in parse_pcapng(data, diagnostics):
        if server_port not in (packet.source_port, packet.target_port):
            continue
        incoming = packet.source_port == server_port
        local_ip = packet.target_ip if incoming else packet.source_ip
        local_port = packet.target_port if incoming else packet.source_port
        remote_ip = packet.source_ip if incoming else packet.target_ip
        key = (local_ip, local_port, remote_ip)
        flow = flows.setdefault(key, {
            'local_ip': local_ip, 'local_port': local_port, 'remote_ip': remote_ip,
            'is_probe': local_port == probe_port, 'client_packets': 0,
            'server_packets': 0, 'server_payload_bytes': 0, 'server_syn_ack_seen': False,
        })
        flow['server_packets' if incoming else 'client_packets'] += 1
        if incoming:
            flow['server_payload_bytes'] += len(packet.payload)
            flow['server_syn_ack_seen'] |= packet.flags & 0x12 == 0x12
    values = list(flows.values())
    return {
        'application_receive_payload_seen': any(f['server_payload_bytes'] for f in values if not f['is_probe']),
        'probe_receive_seen': any(f['server_packets'] for f in values if f['is_probe']) if probe_port is not None else None,
        'flows': values, 'parser_diagnostics': dict(diagnostics),
        'membership_verified': False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    parser.add_argument('--probe', type=Path, help='Optional probe.json from the same capture')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    probe_port = None
    if args.probe:
        probe = json.loads(args.probe.read_text(encoding='utf-8-sig'))
        if probe.get('connected'):
            probe_port = probe['local_port']
    report = receive_health(args.capture.read_bytes(), probe_port)
    rendered = json.dumps(report, indent=2)
    if args.out:
        args.out.write_text(rendered + '\n', encoding='utf-8')
    print(rendered)


if __name__ == '__main__':
    main()
