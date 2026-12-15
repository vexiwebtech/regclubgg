import unittest
from unittest.mock import patch
from PIL import Image
import clubgg_bot as bot


class PasskeySkipTests(unittest.TestCase):
    PASSKEY_TEXT = ("ClubGG ahsan896699@outlook.com Sign in faster with face, "
                    "fingerprint, or PIN Create a passkey to sign in to your GGPass "
                    "account. No passwords, apps, or codes needed. Skip Next")
    HOME_TEXT = "ClubGG gkioshahm Get Membership Search Club Create Club Zone"

    def _common(self, stack, ocr_text, words):
        stack.enter_context(patch.object(bot, 'force_foreground_window'))
        stack.enter_context(patch.object(bot, 'find_clubgg_hwnd', return_value=1))
        stack.enter_context(patch.object(bot.time, 'sleep'))
        stack.enter_context(patch.object(bot, 'capture_clubgg_window_image',
                                         return_value=Image.new('RGB', (418, 780))))
        stack.enter_context(patch.object(bot, 'run_windows_ocr_on_pil_image', return_value=ocr_text))
        stack.enter_context(patch.object(bot, 'run_windows_ocr_words_on_pil_image', return_value=words))

    def test_passkey_screen_clicks_skip_word_not_next(self):
        from contextlib import ExitStack
        words = [{'text': 'Skip', 'x': 20.0, 'y': 560.0, 'w': 60.0, 'h': 30.0},
                 {'text': 'Next', 'x': 250.0, 'y': 560.0, 'w': 60.0, 'h': 30.0}]
        with ExitStack() as stack:
            self._common(stack, self.PASSKEY_TEXT, words)
            click = stack.enter_context(patch.object(bot, 'click_relative_to_clubgg', return_value=True))
            self.assertTrue(bot.skip_passkey_prompt_if_visible())
        self.assertEqual(1, click.call_count)
        fx, fy = click.call_args.args[0], click.call_args.args[1]
        self.assertAlmostEqual(fx, (20 + 30) / 418, places=3)   # Skip centre, left button
        self.assertAlmostEqual(fy, (560 + 15) / 780, places=3)
        self.assertLess(fx, 0.5)                                # never the right-hand Next

    def test_home_screen_is_not_a_passkey_prompt(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            self._common(stack, self.HOME_TEXT, [])
            click = stack.enter_context(patch.object(bot, 'click_relative_to_clubgg', return_value=True))
            self.assertFalse(bot.skip_passkey_prompt_if_visible(attempts=1))
        click.assert_not_called()

    def test_passkey_without_skip_word_uses_left_button_fallback(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            self._common(stack, self.PASSKEY_TEXT, [])   # no word boxes
            click = stack.enter_context(patch.object(bot, 'click_relative_to_clubgg', return_value=True))
            self.assertTrue(bot.skip_passkey_prompt_if_visible())
        self.assertEqual((0.27, 0.73), click.call_args.args[:2])
        self.assertLess(click.call_args.args[0], 0.5)


class PromotionGuardTests(unittest.TestCase):
    def test_carousel_change_between_ocr_and_click_withholds_click(self):
        reference = Image.new('RGB', (300, 40), 'green')
        observation = {'image': reference, 'box': (48, 721, 348, 761), 'region': (0, 0, 418, 780)}
        with patch.object(bot, '_promo_confirm_observation', observation), \
             patch.object(bot, 'clubgg_is_focused', return_value=True), \
             patch.object(bot, 'get_clubgg_region', return_value=(0, 0, 418, 780)), \
             patch('PIL.ImageGrab.grab', return_value=Image.new('RGB', (300, 40), 'blue')), \
             patch('PIL.Image.Image.save'), patch.object(bot.os, 'makedirs'), \
             patch.object(bot.pyautogui, 'click') as click:
            self.assertFalse(bot.click_promo_confirm_if_current())
            click.assert_not_called()

    def test_browser_foreground_is_replaced_by_two_clear_clubgg_checks(self):
        with patch.object(bot, 'focus_clubgg_window') as focus, \
             patch.object(bot, 'clubgg_is_focused', side_effect=[False, True, True]), \
             patch.object(bot, 'promo_popup_state', return_value=False), patch.object(bot.time, 'sleep'):
            self.assertTrue(bot.refocus_after_promotion())
            self.assertEqual(3, focus.call_count)

    def test_settle_dismisses_when_mitm_signal_fires(self):
        with patch.object(bot, 'read_promo_signal', return_value={'shown': True, 'page': '/promo'}), \
             patch.object(bot, 'promo_popup_state', return_value=None), \
             patch.object(bot, '_dismiss_promo_neutral', return_value=True) as dismiss, \
             patch.object(bot.time, 'sleep'):
            result = bot.settle_post_login_promotion()
        self.assertEqual({'status': 'dismissed', 'verified': True, 'shown': True,
                          'page': '/promo', 'detected_by': 'mitm'}, result)
        dismiss.assert_called_once()

    def test_settle_dismisses_when_vision_marker_fires_without_mitm(self):
        # The banner-carousel promo (e.g. WSOP) loads as /banner/*.png, so the
        # MITM page-load signal stays silent; the on-screen 'Don't show today'
        # marker must still trigger the dismissal.
        with patch.object(bot, 'read_promo_signal', return_value={'shown': False, 'page': None}), \
             patch.object(bot, 'promo_popup_state', return_value=True), \
             patch.object(bot, '_dismiss_promo_neutral', return_value=True) as dismiss, \
             patch.object(bot.time, 'sleep'):
            result = bot.settle_post_login_promotion()
        self.assertEqual({'status': 'dismissed', 'verified': True, 'shown': True,
                          'page': None, 'detected_by': 'vision'}, result)
        dismiss.assert_called_once()

    def test_settle_without_any_signal_never_dismisses(self):
        with patch.object(bot, 'read_promo_signal', return_value={'shown': False, 'page': None}), \
             patch.object(bot, 'promo_popup_state', return_value=None), \
             patch.object(bot, '_dismiss_promo_neutral') as dismiss, \
             patch.object(bot.time, 'sleep'):
            result = bot.settle_post_login_promotion(timeout=0)
        self.assertEqual({'status': 'not_shown', 'verified': True, 'shown': False}, result)
        dismiss.assert_not_called()

    def test_unknown_or_failed_promotion_blocks_all_join_clicks(self):
        for state in (None, True):
            with self.subTest(state=state), patch.object(bot, 'PYAUTOGUI_OK', True), \
                 patch.object(bot, 'force_foreground_window'), \
                 patch.object(bot, 'find_clubgg_hwnd', return_value=1), \
                 patch.object(bot.time, 'sleep'), \
                 patch.object(bot, 'promo_popup_state', return_value=state), \
                 patch.object(bot, 'dismiss_promo_popup', return_value=False), \
                 patch.object(bot, 'click_coord') as click, \
                 patch.object(bot, 'open_club_search_by_code') as search:
                for join in (bot.join_club_via_coordinates, bot.join_club_via_pyautogui):
                    result = join('123456')
                    self.assertFalse(result['success'])
                    self.assertFalse(result['clicks_completed'])
                click.assert_not_called()
                search.assert_not_called()

    def test_join_requires_confirmed_disappearance_after_dismissal(self):
        # After dismissal the screen must read positively CLEAR to proceed. A
        # capture that never clears (stays unknown across all retries) blocks;
        # a single clear read proceeds. Retries are made hermetic and instant.
        with patch.object(bot, 'force_foreground_window'), \
             patch.object(bot, 'find_clubgg_hwnd', return_value=1), \
             patch.object(bot.time, 'sleep'):
            with patch.object(bot, 'promo_popup_state', side_effect=[True] + [None] * 5), \
                 patch.object(bot, 'dismiss_promo_popup', return_value=True):
                self.assertFalse(bot.prepare_join_screen())
            with patch.object(bot, 'promo_popup_state', side_effect=[True, False]), \
                 patch.object(bot, 'dismiss_promo_popup', return_value=True):
                self.assertTrue(bot.prepare_join_screen())

    def test_unknown_or_absent_overlay_never_clicks_even_with_legacy_override(self):
        for state in (None, False):
            with self.subTest(state=state), patch.object(bot, 'has_coordinates', return_value=True), \
                 patch.object(bot, 'promo_popup_state', return_value=state), \
                 patch.object(bot, 'click_coord') as click:
                self.assertFalse(bot.dismiss_promo_popup(when_unsure=True))
                click.assert_not_called()

    def test_capture_protection_is_unknown(self):
        with patch.object(bot, 'clubgg_capture_blocked', return_value=True):
            self.assertIsNone(bot.promo_popup_state())

    def test_dim_header_needs_promotion_text_marker(self):
        for text, expected in [('Unrelated dialog', None), ("Don't show today.", True)]:
            with self.subTest(text=text), patch.object(bot, 'clubgg_capture_blocked', return_value=False), \
                 patch.object(bot, 'focus_clubgg_window'), patch.object(bot, 'clubgg_is_focused', return_value=True), \
                 patch.object(bot, 'get_clubgg_client_area', return_value=(0, 0, 418, 780)), \
                 patch('PIL.ImageGrab.grab', return_value=Image.new('RGB', (418, 780), (77, 77, 77))), \
                 patch.object(bot, 'run_windows_ocr_on_pil_image', return_value=text):
                self.assertIs(expected, bot.promo_popup_state())

    def test_visible_promo_ticks_dont_show_then_clicks_neutral_not_confirm(self):
        with patch.object(bot, 'has_coordinates', return_value=True), \
             patch.object(bot, 'promo_popup_state', return_value=True), \
             patch.object(bot, 'click_coord') as click, patch.object(bot.time, 'sleep'):
            self.assertTrue(bot.dismiss_promo_popup())
            self.assertEqual([('login', 'promo_dont_show_today'), ('login', 'promo_dismiss')],
                             [call.args for call in click.call_args_list])

    def test_dismiss_never_clicks_confirm_coordinate(self):
        with patch.object(bot, 'has_coordinates', return_value=True), \
             patch.object(bot, 'promo_popup_state', return_value=True), \
             patch.object(bot, 'click_coord') as click, patch.object(bot.time, 'sleep'):
            bot.dismiss_promo_popup()
        self.assertNotIn(('login', 'promo_confirm'),
                         [call.args for call in click.call_args_list])

    def test_recorded_button_requires_exact_confirm_label(self):
        for text, expected in [('GET YOUR POKER IQ NOW', False), ('Confirm attendance', False),
                               ('Confirm', True), ('', False)]:
            with self.subTest(text=text), patch.object(bot, 'clubgg_capture_blocked', return_value=False), \
                 patch.object(bot, 'capture_clubgg_window_image', return_value=Image.new('RGB', (418, 780))), \
                 patch.object(bot, 'run_windows_ocr_on_pil_image', return_value=text):
                self.assertEqual(expected, bot.promo_confirm_visible())
