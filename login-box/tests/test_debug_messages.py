import importlib.util
import unittest

spec = importlib.util.spec_from_file_location("debug_messages", "ops/watch_club_debug.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class DebugTests(unittest.TestCase):
    def test_extracts_only_protocol_fields(self):
        event = module.extract('P_Club_Join_Approve_INFO club_no=924529 is_approve=true token=SECRET')
        self.assertEqual({"club_no":"924529", "is_approve":"true"}, event["fields"])
        self.assertNotIn("SECRET", str(event))
        self.assertFalse(event["verified"])

    def test_unrelated_debug_message_is_ignored(self):
        self.assertIsNone(module.extract('account password=SECRET'))

    def test_definition_without_values_is_not_confirmation(self):
        event = module.extract('P_Club_Join_RES err_cd is_auto_approve')
        self.assertEqual({}, event["fields"])
        self.assertFalse(event["verified"])
