import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from login_verification import auth_event, summarize
from verification_flow import complete, service_resend

HOST = 'signin.ggpass.com'
LOGIN = '/v1/onepass/auth/login'


class AuthEventTests(unittest.TestCase):
    def test_methods_response_proves_password_stage_not_authenticated_login(self):
        event = auth_event(HOST, '/v1/onepass/auth/methods', 200, {'availablePasswordLogin': True})
        self.assertEqual('password_entry_available', event['state'])
        self.assertNotIn('authenticated', event)

    def test_optional_challenge_requires_semantic_evidence(self):
        self.assertEqual('auth_request_rejected', auth_event(HOST, LOGIN, 422, {'message': 'Request failed'})['state'])
        self.assertEqual('verification_required', auth_event(HOST, LOGIN, 422,
            {'message': 'Email verification is required'})['state'])

    def test_direct_login_needs_no_code_and_keeps_token_private(self):
        event = auth_event(HOST, LOGIN, 201, {'accessToken': 'SECRET_TOKEN'})
        self.assertEqual({'state': 'authenticated'}, event)
        self.assertNotIn('SECRET_TOKEN', json.dumps(event))
        self.assertIsNone(auth_event('untrusted.example', LOGIN, 201, {'accessToken': 'TOKEN'}))

    def test_wrong_and_expired_codes_are_distinct_without_retaining_values(self):
        bad = auth_event(HOST, '/v1/onepass/auth/verify', 422,
                         {'code': 'INVALID_EMAIL_CODE', 'message': 'Code 654321 incorrect for private@example.invalid'})
        self.assertEqual('code_rejected', bad['state'])
        self.assertNotIn('654321', json.dumps(bad))
        self.assertNotIn('private@', json.dumps(bad))
        self.assertEqual('code_expired', auth_event(HOST, LOGIN, 422, {'message': 'OTP code expired'})['state'])

    def test_old_session_and_pre_submission_errors_are_ignored(self):
        rows = [{'session_id': 'old', 'captured_at': 12, 'url': 'https://' + HOST + LOGIN,
                 'auth_event': {'state': 'authenticated'}},
                {'session_id': 'new', 'captured_at': 9, 'url': 'https://' + HOST + LOGIN,
                 'auth_event': {'state': 'code_rejected'}}]
        self.assertEqual('unknown', summarize(rows, 'new', 10, 15)['state'])

    def test_rejected_code_allows_new_submission_without_verify_click(self):
        bot = MagicMock()
        bot.VERIFICATION_CODE_TIMEOUT_SECONDS = 60
        bot._mitm_session_started = 1
        stamp = datetime.now(timezone.utc) + timedelta(seconds=1)
        bot.get_current_dashboard_code.side_effect = [(None, None), ('111111', stamp),
                                                      (None, None), ('222222', stamp)]
        bot.dashboard_code_is_fresh.return_value = True
        bot.click_dont_ask_again_on_device_if_visible.return_value = False
        bot.pending_bot_tasks.return_value = {'tasks': []}
        bot.read_login_verification_state.side_effect = [{'state': 'unknown'},
            {'state': 'code_rejected', 'captured_at': 2}, {'state': 'unknown'}, {'state': 'authenticated'}]
        bot.verified_login_result.return_value = {'success': True, 'verified': True}
        with patch('verification_flow.time.sleep'):
            result = complete(bot, {'id': 'account'}, 'parent')
        self.assertTrue(result['verified'])
        self.assertEqual([('111111',), ('222222',)], [c.args for c in bot.enter_login_verification_code.call_args_list])
        bot.click_verify_button.assert_not_called()
        published = [c.kwargs['result']['verification']['state'] for c in bot.update_bot_task_status.call_args_list]
        self.assertIn('code_rejected', published)

    def test_resend_for_different_account_or_parent_is_not_claimed(self):
        bot = MagicMock()
        bot.pending_bot_tasks.return_value = {'tasks': [
            {'id': 'foreign', 'action': 'resend_login_code', 'animator_id': 'other',
             'payload': {'parent_task_id': 'parent'}},
            {'id': 'stale', 'action': 'resend_login_code', 'animator_id': 'account',
             'payload': {'parent_task_id': 'old-parent'}}]}
        self.assertIsNone(service_resend(bot, 'account', 'parent'))
        bot.claim_bot_task.assert_not_called()
