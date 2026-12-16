"""Nickname normalization and candidate generation.

These are pure functions in clubgg_bot: they turn dashboard-supplied names,
emails and preferred usernames into ClubGG-valid nicknames (alphanumeric,
starting with a letter, capped at NICKNAME_MAX_LENGTH). No screen, window or
network access is involved, so the tests run offline.
"""
import unittest

import clubgg_bot as bot


class NormalizeNicknameTests(unittest.TestCase):
    def test_strips_non_alphanumeric(self):
        self.assertEqual(bot.normalize_nickname("john doe!!"), "johndoe")

    def test_leading_digit_gets_letter_prefix(self):
        self.assertEqual(bot.normalize_nickname("123abc"), "P123abc")

    def test_empty_or_symbol_only_falls_back_to_player(self):
        self.assertEqual(bot.normalize_nickname(""), "Player")
        self.assertEqual(bot.normalize_nickname("!!!"), "Player")
        self.assertEqual(bot.normalize_nickname(None), "Player")

    def test_truncated_to_max_length(self):
        out = bot.normalize_nickname("abcdefghijklmnopqrstuvwxyz")
        self.assertEqual(out, "abcdefghijklmno")
        self.assertEqual(len(out), bot.NICKNAME_MAX_LENGTH)

    def test_output_is_always_valid(self):
        # Whatever junk comes in, the result must be a non-empty, alphanumeric
        # string that starts with a letter and fits the length limit.
        for raw in ["", "   ", "99", "@@@", "9lives", "---", "a"]:
            out = bot.normalize_nickname(raw)
            self.assertTrue(out, raw)
            self.assertTrue(out.isalnum(), raw)
            self.assertTrue(out[0].isalpha(), raw)
            self.assertLessEqual(len(out), bot.NICKNAME_MAX_LENGTH, raw)


class NicknameGenerationTests(unittest.TestCase):
    def test_name_base_combines_first_and_last(self):
        self.assertEqual(bot._name_nickname_base("john smith"), "JohnSmith")

    def test_name_base_single_word(self):
        self.assertEqual(bot._name_nickname_base("madonna"), "Madonna")

    def test_name_base_blank_is_none(self):
        self.assertIsNone(bot._name_nickname_base("   "))

    def test_email_base_two_words(self):
        self.assertEqual(bot._email_nickname_base("ahsan.wilson@example.com"), "AhsanWilson")

    def test_email_base_single_word(self):
        self.assertEqual(bot._email_nickname_base("coolguy@example.com"), "Coolguy")

    def test_append_suffix_respects_max_length(self):
        out = bot._append_nickname_suffix("VeryLongNicknameHere", "12")
        self.assertEqual(out, "VeryLongNickn12")
        self.assertTrue(out.endswith("12"))
        self.assertLessEqual(len(out), bot.NICKNAME_MAX_LENGTH)

    def test_shortened_variants_are_all_valid(self):
        variants = bot._shortened_nickname_variants("SuperLongNicknameValue")
        self.assertIn("SuperLongNic", variants)
        for v in variants:
            self.assertTrue(v.isalnum(), v)
            self.assertLessEqual(len(v), bot.NICKNAME_MAX_LENGTH, v)

    def test_candidates_prefer_preferred_username(self):
        self.assertEqual(
            bot.nickname_candidates_for_animator({"preferred_username": "Cool Guy!"}),
            ["CoolGuy"],
        )

    def test_candidates_fall_back_to_name(self):
        self.assertEqual(
            bot.nickname_candidates_for_animator({"name": "Jane Roe"}),
            ["JaneRoe"],
        )

    def test_generate_unique_returns_first_candidate(self):
        self.assertEqual(bot.generate_unique_nickname({"preferred_username": "Zeta"}), "Zeta")


if __name__ == "__main__":
    unittest.main()
