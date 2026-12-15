import itertools
import unittest
from unittest.mock import patch
from PIL import Image
import clubgg_bot as bot


class StartScreenTests(unittest.TestCase):
    def test_scaled_signin_screen_uses_label_when_template_does_not_match(self):
        with patch.object(bot, 'get_clubgg_region', return_value=(0, 0, 670, 1248)), \
             patch.object(bot, 'clubgg_capture_blocked', return_value=False), \
             patch.object(bot, 'clubgg_is_focused', return_value=True), \
             patch.object(bot, 'capture_clubgg_window_image', return_value=Image.new('RGB', (670, 1248))), \
             patch.object(bot, 'run_windows_ocr_on_pil_image', return_value='Sign In'), \
             patch.object(bot, 'image_visible', return_value=False), \
             patch.object(bot, 'click_coord') as click:
            self.assertTrue(bot.wait_for_login_start_screen(timeout=1))
        click.assert_not_called()

    def test_protected_window_cannot_match_desktop_behind_it(self):
        # A self-advancing clock keeps this robust to how many times the wait
        # loop reads monotonic() (it now samples it again each pass for the
        # periodic gate-state diagnostics).
        clock = itertools.count(0, 0.2)
        with patch.object(bot, 'get_clubgg_region', return_value=(0, 0, 670, 1248)), \
             patch.object(bot, 'clubgg_capture_blocked', return_value=True), \
             patch.object(bot, 'clubgg_is_focused', return_value=False), \
             patch.object(bot.time, 'monotonic', side_effect=lambda: next(clock)), \
             patch.object(bot.time, 'sleep'), \
             patch.object(bot, 'capture_clubgg_window_image') as capture:
            self.assertFalse(bot.wait_for_login_start_screen(timeout=1))
        capture.assert_not_called()
