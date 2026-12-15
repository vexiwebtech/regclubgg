import unittest
from unittest.mock import patch
from PIL import Image
import clubgg_bot as bot


class EmailNextRetryTests(unittest.TestCase):
    def test_captcha_retries_next_without_retyping_then_stops_on_password(self):
        with patch.object(bot, 'login_password_screen_reached', side_effect=[False, False, True]), \
             patch.object(bot, 'email_captcha_retry_visible', return_value=True), \
             patch.object(bot, 'find_and_click_any_image', return_value=(None, None)), \
             patch.object(bot, 'click_coord') as click, patch.object(bot.time, 'sleep') as sleep:
            self.assertTrue(bot.advance_login_email())
        sleep.assert_any_call(3)
        self.assertEqual([(('login', 'login_email_next'),)] * 2,
                         [(call.args,) for call in click.call_args_list])

    def test_unknown_transition_does_not_repeat_next(self):
        with patch.object(bot, 'find_and_click_any_image', return_value=(None, None)), \
             patch.object(bot, 'click_coord') as click, patch.object(bot.time, 'sleep'):
            self.assertFalse(bot.advance_login_email(timeout=0))
        click.assert_called_once_with('login', 'login_email_next')

    def test_password_appearing_during_captcha_delay_prevents_extra_click(self):
        with patch.object(bot, 'login_password_screen_reached', side_effect=[False, True]), \
             patch.object(bot, 'email_captcha_retry_visible', return_value=True), \
             patch.object(bot, 'find_and_click_any_image', return_value=(None, None)), \
             patch.object(bot, 'click_coord') as click, patch.object(bot.time, 'sleep') as sleep:
            self.assertTrue(bot.advance_login_email())
        sleep.assert_any_call(3)
        click.assert_called_once_with('login', 'login_email_next')

    def test_persistent_captcha_has_bounded_retries(self):
        with patch.object(bot, 'login_password_screen_reached', return_value=False), \
             patch.object(bot, 'email_captcha_retry_visible', return_value=True), \
             patch.object(bot, 'find_and_click_any_image', return_value=(None, None)), \
             patch.object(bot, 'click_coord') as click, patch.object(bot.time, 'sleep'):
            self.assertFalse(bot.advance_login_email())
        self.assertEqual(bot.LOGIN_EMAIL_NEXT_RETRIES, click.call_count)

    def test_captcha_message_requires_email_screen_and_error(self):
        for text, expected in [('Email Captcha verification failed', True),
                               ('Email captcha required', True), ('Email Sign in', False),
                               ('Password captcha failed', False)]:
            with self.subTest(text=text), \
                 patch.object(bot, 'capture_clubgg_window_image', return_value=Image.new('RGB', (10, 10))), \
                 patch.object(bot, 'run_windows_ocr_on_pil_image', return_value=text):
                self.assertEqual(expected, bot.email_captcha_retry_visible())
