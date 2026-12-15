import unittest
from unittest.mock import patch
import mitm_system_proxy as proxy


class StaleProxyTests(unittest.TestCase):
    def run_recovery(self, server, reachable):
        values = {'ProxyEnable': (1, 4), 'ProxyServer': (server, 1)}
        with patch.object(proxy.winreg, 'OpenKey'), \
             patch.object(proxy.winreg, 'QueryValueEx', side_effect=lambda key, name: values[name]), \
             patch.object(proxy.winreg, 'SetValueEx') as write, \
             patch.object(proxy, '_notify'), \
             patch.object(proxy.socket, 'create_connection') as connect:
            if not reachable:
                connect.side_effect = ConnectionRefusedError()
            result = proxy.recover_stale_proxy()
        return result, write

    def test_dead_bot_proxy_is_disabled(self):
        result, write = self.run_recovery('http=127.0.0.1:8080;https=127.0.0.1:8080', False)
        self.assertTrue(result)
        self.assertEqual(('ProxyEnable', 0, proxy.winreg.REG_DWORD, 0), write.call_args.args[1:])

    def test_live_listener_is_preserved(self):
        result, write = self.run_recovery('http=127.0.0.1:8080;https=127.0.0.1:8080', True)
        self.assertFalse(result)
        write.assert_not_called()

    def test_external_proxy_is_preserved(self):
        result, write = self.run_recovery('proxy.example.invalid:3128', False)
        self.assertFalse(result)
        write.assert_not_called()
