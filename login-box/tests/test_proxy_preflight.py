import socket
import threading
import unittest

from proxy_preflight import check_proxy


class ProxyPreflightTests(unittest.TestCase):
    def exchange(self, response):
        received = []
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            def serve():
                connection, _ = server.accept()
                with connection:
                    received.append(connection.recv(4096))
                    connection.sendall(response)
            thread = threading.Thread(target=serve)
            thread.start()
            result = check_proxy({'scheme': 'http', 'host': '127.0.0.1',
                                  'port': server.getsockname()[1],
                                  'username': 'test', 'password': 'private-test-value'})
            thread.join(timeout=3)
        self.assertTrue(received[0].startswith(b'CONNECT signin01.plservice01.com:443 HTTP/1.1'))
        self.assertIn(b'Proxy-Authorization: Basic ', received[0])
        self.assertNotIn('private-test-value', str(result))
        return result

    def test_authenticated_connect(self):
        self.assertTrue(self.exchange(b'HTTP/1.1 200 Connection Established\r\n\r\n')['success'])

    def test_rejected_credentials(self):
        result = self.exchange(b'HTTP/1.1 407 Proxy Authentication Required\r\n\r\n')
        self.assertFalse(result['success'])
        self.assertIn('407', result['error'])

    def test_wrong_protocol(self):
        self.assertFalse(self.exchange(b'\x05\xff')['success'])

    def test_socks_is_rejected_without_connecting(self):
        self.assertFalse(check_proxy({'scheme': 'socks5'})['success'])
