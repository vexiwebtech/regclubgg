from types import SimpleNamespace
import unittest
from unittest.mock import patch

import clubgg_bot as bot


class MigrationStartupTests(unittest.TestCase):
    def test_email_screen_must_be_ready_before_typing(self):
        with patch.object(bot, 'PYAUTOGUI_OK', True), \
             patch.object(bot, 'get_account_password', return_value='test-password'), \
             patch.object(bot, 'wait_for_login_start_screen', return_value=True), \
             patch.object(bot, 'wait_for_login_email_screen', return_value=False), \
             patch.object(bot, 'find_and_click_any_image', return_value=(None, None)), \
             patch.object(bot, 'click_coord') as click, patch.object(bot.time, 'sleep'), \
             patch.object(bot, 'type_direct') as typed:
            result = bot.login_via_coordinates({'email': 'test@example.invalid'})
        self.assertEqual('email_screen_unconfirmed', result['error_code'])
        # Sign In is clicked (coordinate fallback here since no image match is mocked).
        click.assert_called_once_with('login', 'signin_button')
        typed.assert_not_called()

    def test_formatted_email_loses_only_invisible_formatting_and_outer_spaces(self):
        self.assertEqual('test@example.invalid',
                         bot.normalize_login_email(' \u200etest@example.invalid\u200f '))

    def test_email_is_typed_into_existing_focus_without_click_or_paste(self):
        with patch.object(bot, 'PYAUTOGUI_OK', True), \
             patch.object(bot, 'get_account_password', return_value='test-password'), \
             patch.object(bot, 'wait_for_login_start_screen', return_value=True), \
             patch.object(bot, 'wait_for_login_email_screen', return_value=True), \
             patch.object(bot, 'login_password_screen_reached', return_value=True), \
             patch.object(bot, 'find_and_click_any_image', return_value=(None, None)), \
             patch.object(bot.time, 'sleep'), patch.object(bot, 'click_coord') as click, \
             patch.object(bot, 'type_direct') as typed, \
             patch.object(bot, 'paste_or_type') as paste, \
             patch.object(bot, 'finish_login_after_submit', return_value={'success': True}):
            bot.login_via_coordinates({'email': 'test@example.invalid'})
        self.assertEqual([('test@example.invalid',), ('test-password',)],
                         [call.args for call in typed.call_args_list])
        self.assertTrue(all(call.kwargs.get('sensitive') for call in typed.call_args_list))
        self.assertNotIn(('login', 'login_email_field'), [call.args for call in click.call_args_list])
        self.assertNotIn(('login', 'login_password_field'), [call.args for call in click.call_args_list])
        paste.assert_not_called()

    def test_editor_project_title_is_not_a_clubgg_window(self):
        editor = SimpleNamespace(title='.env - clubgg-bot-cdp - Visual Studio Code', width=1550, height=838)
        client = SimpleNamespace(title='ClubGG', width=418, height=780)
        with patch('pygetwindow.getWindowsWithTitle', return_value=[editor, client]):
            self.assertEqual([client], bot.clubgg_windows())

    def test_no_credentials_entered_while_startup_is_not_ready(self):
        with patch.object(bot, 'PYAUTOGUI_OK', True), \
             patch.object(bot, 'get_account_password', return_value='test-password'), \
             patch.object(bot, 'wait_for_login_start_screen', return_value=False), \
             patch.object(bot, 'click_coord') as click, patch.object(bot, 'paste_or_type') as paste:
            result = bot.login_via_coordinates({'email': 'test@example.invalid'})
        self.assertEqual('client_startup_timeout', result['error_code'])
        click.assert_not_called()
        paste.assert_not_called()

    def test_dashboard_transport_ignores_windows_proxy_changes(self):
        self.assertFalse(bot.API_HTTP_SESSION.trust_env)
        with patch.object(bot.API_HTTP_SESSION, 'get') as get:
            get.return_value.json.return_value = {'success': True}
            self.assertTrue(bot.api_get('pending-tasks', retries=1)['success'])
            get.assert_called_once()

    def test_image_detection_does_not_search_the_desktop_without_client(self):
        with patch.object(bot, 'PYAUTOGUI_OK', True), \
             patch.object(bot.os.path, 'isfile', return_value=True), \
             patch.object(bot, 'get_clubgg_region', return_value=None), \
             patch.object(bot.pyautogui, 'locateOnScreen') as locate:
            self.assertFalse(bot.image_visible('test.png'))
        locate.assert_not_called()
