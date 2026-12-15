import json
import unittest
from auth_capture import safe_response, shape


class AuthCaptureTests(unittest.TestCase):
    def test_credentials_otp_and_free_text_are_not_persisted(self):
        body = {'accessToken': 'SECRET_TOKEN', 'email': 'private@example.invalid',
                'password': 'SECRET_PASSWORD', 'code': '123456',
                'message': 'Incorrect code 123456 for private@example.invalid',
                'actionType': 'EmailVerificationRequired', 'success': False}
        saved = json.dumps(safe_response(body))
        for secret in ('SECRET_TOKEN', 'private@example.invalid', 'SECRET_PASSWORD', '123456'):
            self.assertNotIn(secret, saved)
        self.assertEqual(['email', 'verification', 'required'], safe_response(body)['safe_enums']['actionType'])
        self.assertTrue(safe_response(body)['access_token_present'])

    def test_request_shapes_keep_only_structure(self):
        self.assertEqual({'email': 'string', 'code': 'string'},
                         shape({'email': 'private@example.invalid', 'code': '654321'}))
