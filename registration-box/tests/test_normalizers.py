"""Dashboard-field normalizers and task-status predicates.

Pure helpers in clubgg_bot that sanitize verification codes, player IDs and
country codes coming from the dashboard, and classify worker/task statuses.
"""
import unittest

import clubgg_bot as bot


class NormalizeCodeTests(unittest.TestCase):
    def test_extracts_4_to_8_digit_group(self):
        self.assertEqual(bot.normalize_code("code: 1234"), "1234")
        self.assertEqual(bot.normalize_code("hi 4321 bye"), "4321")

    def test_rejects_too_short(self):
        self.assertIsNone(bot.normalize_code("12"))

    def test_rejects_overlong_digit_run(self):
        self.assertIsNone(bot.normalize_code("123456789"))

    def test_none_passes_through(self):
        self.assertIsNone(bot.normalize_code(None))


class NormalizePlayerIdTests(unittest.TestCase):
    def test_keeps_dashed_numeric_id(self):
        self.assertEqual(bot.normalize_player_id("7640-6585"), "7640-6585")

    def test_uppercases_and_keeps_alphanumeric(self):
        self.assertEqual(bot.normalize_player_id("id12"), "ID12")

    def test_rejects_too_short(self):
        self.assertIsNone(bot.normalize_player_id("abc"))

    def test_rejects_placeholder_words(self):
        self.assertIsNone(bot.normalize_player_id(" player "))

    def test_none_passes_through(self):
        self.assertIsNone(bot.normalize_player_id(None))


class NormalizeCountryCodeTests(unittest.TestCase):
    def test_passes_through_known_code(self):
        self.assertEqual(bot.normalize_country_code("us"), "us")

    def test_maps_country_name_to_code(self):
        self.assertEqual(bot.normalize_country_code("United States"), "us")

    def test_unknown_is_none(self):
        self.assertIsNone(bot.normalize_country_code("zz"))


class StatusPredicateTests(unittest.TestCase):
    def test_registration_pending_statuses_recognized(self):
        self.assertTrue(bot.is_pending_status("pending_email"))
        self.assertTrue(bot.is_pending_status("pending_verification"))

    def test_terminal_status_is_not_pending(self):
        self.assertFalse(bot.is_pending_status("registered"))

    def test_bot_task_pending_status(self):
        self.assertTrue(bot.is_pending_bot_task_status("queued"))
        self.assertFalse(bot.is_pending_bot_task_status("completed"))


if __name__ == "__main__":
    unittest.main()
