import importlib.util
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import clubgg_bot as bot


class DashboardVerificationTests(unittest.TestCase):
    def test_current_auth_evidence_reaches_login_result(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = importlib.util.spec_from_file_location('dashboard_test_addon', 'registration_flow/mitm_result_addon.py')
            addon = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(addon)
            addon.RESULT_PATH = str(Path(directory) / 'result.json')
            addon.SESSION_ID = 'current-session'
            request = SimpleNamespace(pretty_url='https://signin01.plservice01.com/v1/onepass/auth/login',
                                      method='POST', content=b'{}', timestamp_start=time.time())
            addon.response(SimpleNamespace(request=request, response=SimpleNamespace(status_code=201,
                              content=b'{"accessToken":"NEVER_PUBLISH_THIS"}')))
            with patch.object(bot, 'USE_MITMPROXY', True), patch.object(bot, 'MITM_RESULT_PATH', addon.RESULT_PATH), \
                 patch.object(bot, '_native_session_id', 'current-session'), patch.object(bot, '_mitm_session_started', 0), \
                 patch.object(bot, '_session_animator_id', 'account-a'), patch.object(bot, '_authenticated_animator_id'), \
                 patch.object(bot, '_authenticated_process_id'), patch.object(bot, 'clubgg_window_process_id', return_value=123):
                result = bot.verified_login_result()
                self.assertTrue(result['verified'])
                self.assertEqual('confirmed', result['verification_status'])
                self.assertEqual('account-a', bot._authenticated_animator_id)
                self.assertNotIn('NEVER_PUBLISH_THIS', json.dumps(result))
                self.assertNotIn('NEVER_PUBLISH_THIS', Path(addon.RESULT_PATH).read_text())
                with patch.object(bot, '_native_session_id', 'next-session'):
                    self.assertFalse(bot.verified_login_result()['success'])

    def test_disappearing_code_prompt_does_not_confirm_login(self):
        with patch.object(bot, 'login_verification_screen_still_visible', return_value=False), \
             patch.object(bot, 'login_form_still_visible', return_value=False), \
             patch.object(bot, 'wait_for_proxy_verification', return_value={'success': False}):
            result = bot.verified_login_result()
        self.assertFalse(result['success'])
        self.assertEqual('login_unconfirmed', result['error_code'])

    def test_session_owner_requires_same_account_process_and_proxy(self):
        account = {'id': 'a', 'proxy': 'http://proxy.invalid:8080'}
        with patch.object(bot, '_session_animator_id', 'a'), patch.object(bot, '_authenticated_animator_id', 'a'), \
             patch.object(bot, '_authenticated_process_id', 123), patch.object(bot, 'clubgg_window_process_id', return_value=123), \
             patch.object(bot, '_session_proxy_key', bot.proxy_identity(account)):
            self.assertTrue(bot.session_belongs_to(account))
            self.assertFalse(bot.session_belongs_to({**account, 'id': 'b'}))
            self.assertFalse(bot.session_belongs_to({**account, 'proxy': 'http://different.invalid:8080'}))
            with patch.object(bot, 'clubgg_window_process_id', return_value=456):
                self.assertFalse(bot.session_belongs_to(account))

    def test_task_proxy_does_not_mix_previous_credentials(self):
        account = {'id': 'a', 'proxy_host': 'old', 'proxy_port': 80, 'proxy_username': 'old-user', 'proxy_password': 'old-pass'}
        result = bot.animator_for_task(account, {'payload': {'proxy': 'http://new:8080'}})
        self.assertEqual('http://new:8080', bot.get_proxy_server(result))
        self.assertNotIn('proxy_password', result)
        self.assertEqual('old-pass', account['proxy_password'])

    def test_failure_api_preserves_structured_evidence(self):
        result = {'success': False, 'verification_status': 'unconfirmed', 'club_join_status': 'unconfirmed'}
        with patch.object(bot, 'api_post', return_value={'success': True}) as post:
            bot.fail_bot_task('task-a', 'Missing reply', result=result)
        self.assertEqual(result, post.call_args.args[1]['result'])

    def test_join_failure_does_not_invent_login_or_pending_approval(self):
        with patch.object(bot, 'update_animator_fields') as update:
            bot.update_animator_for_club_access_failure('a', result={'club_join_status': 'unconfirmed',
                                                      'session_active': False, 'login_status': 'unconfirmed'})
        self.assertEqual('unconfirmed', update.call_args.kwargs['club_join_status'])
        self.assertFalse(update.call_args.kwargs['session_active'])
        self.assertEqual('unconfirmed', update.call_args.kwargs['login_status'])

    def test_required_proxy_prevents_direct_launch(self):
        with patch.object(bot.os.path, 'isfile', return_value=True), patch.object(bot, 'REQUIRE_DASHBOARD_PROXY', True), \
             patch.object(bot, 'kill_clubgg') as kill, patch.object(bot.subprocess, 'Popen') as launch:
            self.assertFalse(bot.launch_clubgg_with_cdp({'id': 'a'}))
        launch.assert_not_called()
        kill.assert_not_called()

    def test_authenticated_upstream_is_normalized_and_credentials_not_in_command(self):
        with patch('proxy_preflight.check_proxy', return_value={'success': True}), \
             patch.object(bot, 'stop_mitm_forwarder'), patch.object(bot.subprocess, 'Popen') as popen, \
             patch.object(bot.socket, 'create_connection'), patch('mitm_system_proxy.enable'), \
             patch.object(bot, '_mitm_process', None):
            popen.return_value.poll.return_value = None
            result = bot.start_mitm_forwarder('proxy.invalid:8080:alice:PRIVATE_PASSWORD', listen_port=bot.find_free_port())
            self.assertTrue(result['success'])
            self.assertIn('upstream:http://proxy.invalid:8080', result['command'])
            self.assertNotIn('PRIVATE_PASSWORD', ' '.join(result['command']))
            self.assertEqual('alice:PRIVATE_PASSWORD', popen.call_args.kwargs['env']['MITM_UPSTREAM_AUTH'])
            self.assertEqual(bot._native_session_id, popen.call_args.kwargs['env']['MITM_SESSION_ID'])
