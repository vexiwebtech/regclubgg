import unittest
from unittest.mock import patch
import clubgg_bot as bot


class LoginClickAnchorTests(unittest.TestCase):
    """click_login_target prefers an on-screen image match (robust to a ClubGG
    update moving the button) and falls back to the recorded coordinate."""

    def test_image_match_clicks_by_image_not_coordinate(self):
        with patch.object(bot, 'LOGIN_IMAGE_ANCHORED_CLICKS', True), \
             patch.object(bot, 'find_and_click_any_image', return_value=('btn_signin.png', object())), \
             patch.object(bot, 'click_coord') as coord:
            self.assertTrue(bot.click_login_target('signin_button', ['btn_signin.png'], 'Sign In'))
            coord.assert_not_called()

    def test_falls_back_to_coordinate_when_no_image(self):
        with patch.object(bot, 'LOGIN_IMAGE_ANCHORED_CLICKS', True), \
             patch.object(bot, 'find_and_click_any_image', return_value=(None, None)), \
             patch.object(bot, 'click_coord') as coord:
            bot.click_login_target('signin_button', ['btn_signin.png'], 'Sign In')
            coord.assert_called_once_with('login', 'signin_button')

    def test_disabled_flag_uses_coordinate_only(self):
        with patch.object(bot, 'LOGIN_IMAGE_ANCHORED_CLICKS', False), \
             patch.object(bot, 'find_and_click_any_image') as img, \
             patch.object(bot, 'click_coord') as coord:
            bot.click_login_target('signin_button', ['btn_signin.png'], 'Sign In')
            img.assert_not_called()
            coord.assert_called_once_with('login', 'signin_button')


if __name__ == '__main__':
    unittest.main()
