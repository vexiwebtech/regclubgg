from types import SimpleNamespace
import unittest
from unittest.mock import patch
import clubgg_bot as bot
import native_logout


class NativeLogoutTests(unittest.TestCase):
    def test_running_native_client_prevents_any_credential_reset(self):
        with patch.object(native_logout.subprocess, 'run', return_value=SimpleNamespace(returncode=1)), \
             patch.object(native_logout.winreg, 'OpenKey') as registry:
            self.assertFalse(native_logout.reset('unused')['success'])
        registry.assert_not_called()

    def test_reset_failure_does_not_publish_logged_out(self):
        with patch.object(bot, 'kill_clubgg'), \
             patch.object(bot, 'wait_for_clubgg_window_closed', return_value=True), \
             patch.object(native_logout, 'reset', return_value={'success': False}), \
             patch.object(bot, 'update_animator_fields') as update:
            result = bot.perform_logout({'id': 'a', 'name': 'test'})
        self.assertFalse(result['success'])
        self.assertEqual('unconfirmed', result['login_status'])
        update.assert_not_called()

    def test_native_and_web_reset_are_both_required(self):
        with patch.object(bot, 'kill_clubgg'), \
             patch.object(bot, 'wait_for_clubgg_window_closed', return_value=True), \
             patch.object(native_logout, 'reset', return_value={'success': True, 'native_login_cleared': True}), \
             patch.object(bot, 'clear_webview_profile', return_value={'success': False}), \
             patch.object(bot, 'update_animator_fields') as update:
            result = bot.perform_logout({'id': 'a', 'name': 'test'})
        self.assertEqual('unconfirmed', result['login_status'])
        update.assert_not_called()
