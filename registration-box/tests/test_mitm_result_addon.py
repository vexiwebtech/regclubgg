"""Pure helpers in the MITM result addon.

The addon decodes ClubGG/GGPass API responses captured via mitmproxy. These
tests cover its side-effect-free helpers. If mitmproxy is not installed the
whole case is skipped rather than failing the suite.
"""
import unittest

try:
    from registration_flow import mitm_result_addon as addon
    ADDON_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - depends on optional mitmproxy dep
    addon = None
    ADDON_IMPORT_ERROR = exc


@unittest.skipUnless(addon is not None, f"mitm_result_addon unavailable: {ADDON_IMPORT_ERROR}")
class MitmResultAddonHelperTests(unittest.TestCase):
    def test_looks_like_code_accepts_numeric_string(self):
        self.assertTrue(addon._looks_like_code("123456"))

    def test_looks_like_code_rejects_text(self):
        self.assertFalse(addon._looks_like_code("hello"))

    def test_parse_json_body_returns_mapping(self):
        parsed = addon._parse_body('{"a": 1}', "application/json")
        self.assertIsInstance(parsed, dict)
        self.assertIn("a", parsed)


if __name__ == "__main__":
    unittest.main()
