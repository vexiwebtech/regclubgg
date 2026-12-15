import json
from pathlib import Path
import unittest

from login_verification import observed_error, auth_event


class LiveAuthReplayTests(unittest.TestCase):
    def test_live_no_code_login_needs_no_challenge_or_otp(self):
        report = json.loads((Path(__file__).parent / 'fixtures/no_code_login_capture.json').read_text())
        self.assertTrue(report['login_confirmed'])
        self.assertFalse(report['verification_prompt_required'])
        self.assertFalse(report['verification_code_submitted'])
        login = next(row for row in report['timeline'] if row['path'] == '/v1/onepass/auth/login')
        self.assertNotIn('mfaCode', login['request_keys'])
        self.assertTrue(login['access_token_present'])
        event = auth_event('signin.ggpass.com', login['path'], login['http_status'], {'accessToken': 'TEST_ONLY'})
        self.assertEqual('authenticated', event['state'])

    def test_captured_required_rejected_resend_and_authenticated_outcomes(self):
        fixtures = json.loads((Path(__file__).parent / 'fixtures/auth_verification_capture.json').read_text())
        self.assertTrue(fixtures)
        for row in fixtures:
            with self.subTest(state=row['expected_state']):
                if row['access_token_present']:
                    mapped = auth_event(row['host'], row['path'], row['status'], {'accessToken': 'TEST_ONLY'})
                else:
                    mapped = observed_error(row['host'], row['path'], row['status'],
                                            row['error_fingerprint'], row['request_keys'])
                self.assertIsNotNone(mapped)
                self.assertEqual(row['expected_state'], mapped['state'])

    def test_same_http_status_or_fingerprint_on_other_endpoint_is_not_enough(self):
        self.assertIsNone(observed_error('signin.ggpass.com', '/v1/onepass/auth/login', 422, 'unknown', []))
        self.assertIsNone(observed_error('untrusted.example', '/v1/onepass/auth/login', 422,
                                        '58d4e13b74924a7d', ['methodType']))
