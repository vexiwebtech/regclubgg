import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import clubgg_bot as bot
import session_checkpoint as checkpoint


class SessionRecoveryTests(unittest.TestCase):
    def test_checkpoint_rejects_other_account_proxy_and_reused_pid(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'session.json')
            checkpoint.save(path, {'animator_id': 'a', 'proxy_key': 'hash', 'pid': 42,
                                  'process_birth': 100, 'session_id': 'session', 'started_at': 1})
            with patch.object(checkpoint, 'process_birth', return_value=100):
                self.assertIsNotNone(checkpoint.load_matching(path, 'a', 'hash', 42))
                self.assertIsNone(checkpoint.load_matching(path, 'b', 'hash', 42))
                self.assertIsNone(checkpoint.load_matching(path, 'a', 'other', 42))
                self.assertIsNone(checkpoint.load_matching(path, 'a', 'hash', 43))
            with patch.object(checkpoint, 'process_birth', return_value=101):
                self.assertIsNone(checkpoint.load_matching(path, 'a', 'hash', 42))

    def test_open_unowned_application_is_never_relaunched_for_join(self):
        with patch.object(bot, 'session_belongs_to', return_value=False), \
             patch.object(bot, 'restore_authenticated_session', return_value=False), \
             patch.object(bot, 'clubgg_window_process_id', return_value=42), \
             patch.object(bot, 'perform_login_v2') as login:
            result = bot.ensure_session_for_club_task({'id': 'a'}, 'join_club')
        self.assertEqual('session_owner_unconfirmed', result['error_code'])
        login.assert_not_called()

    def test_restored_session_is_reused_without_login(self):
        with patch.object(bot, 'session_belongs_to', side_effect=[False, True]), \
             patch.object(bot, 'restore_authenticated_session', return_value=True) as restore, \
             patch.object(bot, 'current_clubgg_session_ready', return_value=(True, 'confirmed')), \
             patch.object(bot, 'perform_login_v2') as login:
            result = bot.ensure_session_for_club_task({'id': 'a', 'name': 'test'}, 'join_club')
        self.assertTrue(result['reused'])
        restore.assert_called_once()
        login.assert_not_called()

    def test_missing_auth_evidence_cannot_restore_checkpoint(self):
        data = {'session_id': 'old', 'started_at': 1}
        original = (bot._native_session_id, bot._mitm_session_started)
        with patch.object(checkpoint, 'load_matching', return_value=data), \
             patch.object(bot, 'clubgg_window_process_id', return_value=42), \
             patch.object(bot, 'read_proxy_verification', return_value={'success': False}):
            self.assertFalse(bot.restore_authenticated_session({'id': 'a'}))
        self.assertEqual(original, (bot._native_session_id, bot._mitm_session_started))

    def test_dead_listener_cannot_restore_checkpoint(self):
        data = {'session_id': 'old', 'started_at': 1, 'listen_port': 8080,
                'mitm_pid': 52, 'mitm_birth': 100}
        with patch.object(checkpoint, 'load_matching', return_value=data), \
             patch.object(checkpoint, 'process_birth', return_value=None), \
             patch.object(bot, 'start_mitm_forwarder', return_value={'success': False}), \
             patch.object(bot, 'clubgg_window_process_id', return_value=42), \
             patch.object(bot, 'read_proxy_verification', return_value={'success': True}):
            self.assertFalse(bot.restore_authenticated_session({'id': 'a'}))

    def test_restart_restores_same_port_without_relaunching_clubgg(self):
        data = {'session_id': 'old', 'started_at': 1, 'listen_port': 18080,
                'mitm_pid': 52, 'mitm_birth': 100, 'proxy_key': 'hash'}
        names = ('_session_animator_id', '_authenticated_animator_id', '_authenticated_process_id',
                 '_session_proxy_key', '_native_session_id', '_mitm_session_started', '_mitm_listener_port')
        previous = {name: getattr(bot, name) for name in names}
        try:
            with patch.object(checkpoint, 'load_matching', return_value=data), \
                 patch.object(checkpoint, 'process_birth', return_value=None), \
                 patch.object(bot, 'clubgg_window_process_id', return_value=42), \
                 patch.object(bot, 'read_proxy_verification', return_value={'success': True}), \
                 patch.object(bot.socket, 'socket'), \
                 patch.object(bot, 'start_mitm_forwarder', return_value={'success': True, 'listen_port': 18080}) as route, \
                 patch('mitm_system_proxy.enable') as enable, \
                 patch.object(bot, 'save_authenticated_session'), \
                 patch.object(bot, 'launch_clubgg_with_cdp') as launch:
                self.assertTrue(bot.restore_authenticated_session({'id': 'a'}))
                self.assertEqual('a', bot._authenticated_animator_id)
                self.assertEqual('old', bot._native_session_id)
                self.assertEqual(18080, route.call_args.kwargs['listen_port'])
                enable.assert_called_once_with(bot.MITMPROXY_HOST, 18080)
                launch.assert_not_called()
        finally:
            for name, value in previous.items():
                setattr(bot, name, value)

    def test_checkpoint_contains_no_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'session.json')
            with patch.object(bot, '_session_checkpoint_path', path), \
                 patch.object(bot, '_authenticated_animator_id', 'a'), \
                 patch.object(bot, '_session_proxy_key', 'hash'), \
                 patch.object(bot, '_authenticated_process_id', 42), \
                 patch.object(bot, '_mitm_process', None), \
                 patch.object(bot, '_mitm_listener_port', 8080), \
                 patch.object(checkpoint, 'process_birth', return_value=100):
                bot.save_authenticated_session()
            data = json.loads(Path(path).read_text())
            self.assertFalse({'password', 'token', 'email', 'proxy'}.intersection(data))
