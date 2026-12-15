import unittest
from unittest.mock import patch

from ops.capture_receive_health import receive_health
from tcp_capture import Packet


class ReceiveHealthTests(unittest.TestCase):
    def test_probe_reply_does_not_establish_application_receive(self):
        packets = [
            Packet('server', 'local', 7010, 51000, 1, 0x12, b'', 1),
            Packet('local', 'server', 50000, 7010, 1, 0x18, b'join', 2),
        ]
        with patch('ops.capture_receive_health.parse_pcapng', return_value=iter(packets)):
            report = receive_health(b'', probe_port=51000)
        self.assertTrue(report['probe_receive_seen'])
        self.assertFalse(report['application_receive_payload_seen'])
        self.assertFalse(report['membership_verified'])

    def test_application_payload_reports_visibility_without_membership(self):
        packet = Packet('server', 'local', 7010, 50000, 1, 0x18, b'reply', 1)
        with patch('ops.capture_receive_health.parse_pcapng', return_value=iter([packet])):
            report = receive_health(b'')
        self.assertTrue(report['application_receive_payload_seen'])
        self.assertIsNone(report['probe_receive_seen'])
        self.assertFalse(report['membership_verified'])
