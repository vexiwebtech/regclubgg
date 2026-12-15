import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from join_verification import JoinVerifier, read_events, verify_events


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()-20
        self.verifier = JoinVerifier("924529", "session-A", self.now, [0])

    def event(self, message, fields, direction="server", **extra):
        return {"message":message, "fields":fields, "direction":direction,
                "source":"native_decoder", "decoded":True, "checksum_valid":True, "build_validated":True, "session_id":"session-A",
                "captured_at":self.now+1, **extra}

    def request(self):
        self.verifier.feed(self.event("P_Club_Join_REQ", {"club_no":12}, "client", request_id=41, club_code="924529"))

    def test_correlated_validated_autoapproval_confirms_join(self):
        self.request()
        self.verifier.feed(self.event("P_Club_Join_RES", {"err_cd":0,"is_auto_approve":True}, request_id=41))
        self.assertEqual("confirmed", self.verifier.result()["verification_status"])
        self.assertTrue(self.verifier.result()["success"])

    def test_confirmation_requires_target_mapping(self):
        self.verifier.feed(self.event("P_Club_Join_INFO", {"club_no":924529}))
        self.assertFalse(self.verifier.result()["success"])
        self.request()
        self.verifier.feed(self.event("P_Club_Join_INFO", {"club_no":99}))
        self.assertFalse(self.verifier.result()["success"])
        self.verifier.feed(self.event("P_Club_Join_INFO", {"club_no":12}))
        self.assertTrue(self.verifier.result()["verified"])

    def test_approval_and_later_rejection(self):
        self.request()
        self.verifier.feed(self.event("P_Club_Join_Approve_INFO", {"club_no":12,"is_approve":True}))
        self.assertTrue(self.verifier.result()["verified"])
        self.verifier.feed(self.event("P_Club_Join_Approve_INFO", {"club_no":12,"is_approve":False}, captured_at=self.now+2))
        self.assertEqual("rejected", self.verifier.result()["verification_status"])

    def test_wrong_session_stale_client_or_untrusted_cannot_confirm(self):
        self.request()
        for changes in ({"session_id":"other"},{"captured_at":self.now-1}, {"direction":"client"},{"source":"debug"},{"decoded":False},{"checksum_valid":False},{"build_validated":False},{"captured_at":float("nan")},{"captured_at":True}):
            self.verifier.feed(self.event("P_Club_Join_INFO", {"club_no":12}, **changes))
        self.assertFalse(self.verifier.result()["verified"])

    def test_response_requires_request_correlation_and_known_success_code(self):
        self.verifier.feed(self.event("P_Club_Join_RES", {"err_cd":0}, request_id=41))
        self.assertEqual("unconfirmed",self.verifier.result()["verification_status"])
        self.request()
        self.verifier.feed(self.event("P_Club_Join_RES", {"err_cd":100}, request_id=41))
        self.assertEqual("rejected",self.verifier.result()["verification_status"])

    def test_string_true_is_not_boolean_approval(self):
        self.request()
        self.verifier.feed(self.event("P_Club_Join_Approve_INFO", {"club_no":12,"is_approve":"true"}))
        self.assertFalse(self.verifier.result()["verified"])

    def test_partial_jsonl_and_out_of_order_records(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"events.jsonl"
            request = self.event("P_Club_Join_REQ", {"club_no":12}, "client", request_id=41, club_code="924529")
            reply = self.event("P_Club_Join_INFO", {"club_no":12}, captured_at=self.now+2)
            path.write_text(json.dumps(reply)+"\n"+json.dumps(request)+"\n{partial")
            self.assertEqual(2,len(read_events(path)))
            self.assertTrue(verify_events(path,"924529","session-A",self.now,[0])["verified"])

    def test_clicks_cannot_mark_joined_when_mitm_disabled(self):
        import clubgg_bot as bot
        result = bot.apply_join_verification({"success":True,"verified":True}, {"success":False,"verification_status":"unconfirmed"})
        self.assertFalse(result["success"])
        self.assertEqual("join_unconfirmed",result["error_code"])


class JoinFlowTests(unittest.TestCase):
    def setUp(self):
        import clubgg_bot as bot
        self.capture_setting = patch.object(bot, "NATIVE_CAPTURE_ENABLED", False)
        self.capture_setting.start()
        self.addCleanup(self.capture_setting.stop)

    def run_flow(self, evidence):
        import clubgg_bot as bot
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name, value in {"extract_join_club_target":{"club_code":"924529"},
                                "ensure_session_for_club_task":{"success":True},
                                "has_coordinates":True,
                                "join_club_native_ui":{"success":True,"verified":False},
                                "confirm_join_in_lobby":{"confirmed":False,"reason":"test default"},
                                "wait_for_join_evidence":evidence}.items():
                stack.enter_context(patch.object(bot,name,return_value=value))
            stack.enter_context(patch.object(bot,"DISABLE_PYAUTOGUI_FALLBACK",False))
            stack.enter_context(patch.object(bot,"PYAUTOGUI_OK",True))
            stack.enter_context(patch.object(bot,"USE_COORDINATES",True))
            stack.enter_context(patch.object(bot,"USE_MITMPROXY",False))
            stack.enter_context(patch.object(bot.time,"sleep"))
            return bot.perform_join_club({"name":"test"},{"action":"join_club"})

    def test_unconfirmed_is_not_joined_after_completed_clicks(self):
        result=self.run_flow({"success":False,"verified":False,"verification_status":"unconfirmed"})
        self.assertFalse(result["success"])
        self.assertEqual("unconfirmed",result["club_join_status"])

    def test_confirmed_is_joined(self):
        result=self.run_flow({"success":True,"verified":True,"verification_status":"confirmed"})
        self.assertTrue(result["success"])
        self.assertEqual("joined",result["club_join_status"])

    def test_pending_is_terminal_pending_approval_not_a_failure(self):
        # An admin-approval club accepts the request but reports is_auto_approve=False,
        # which the verifier surfaces as "pending". That is a successful terminal
        # outcome (request submitted, awaiting an admin) reported as pending_approval,
        # NOT a failure, so the task completes and the dashboard can show "Awaiting
        # approval" instead of re-triggering the join.
        result=self.run_flow({"success":False,"verified":False,"verification_status":"pending"})
        self.assertTrue(result["success"])
        self.assertTrue(result["pending_approval"])
        self.assertFalse(result["verified"])
        self.assertEqual("pending_approval",result["club_join_status"])

    def test_lobby_confirmation_marks_joined_without_traffic(self):
        # The join rides a socket no traffic reader can see, so the club appearing
        # on a lobby card must confirm "joined" on its own, even when the traffic
        # evidence stays unconfirmed.
        import clubgg_bot as bot
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name, value in {"extract_join_club_target":{"club_code":"924529"},
                                "ensure_session_for_club_task":{"success":True},
                                "has_coordinates":True,
                                "join_club_native_ui":{"success":True,"verified":False},
                                "confirm_join_in_lobby":{"confirmed":True,
                                    "message":"Club 924529 present on a lobby card (after 0 swipe(s))",
                                    "evidence":[{"source":"lobby_vision","club_code":"924529","swipes":0}]},
                                "wait_for_join_evidence":{"success":False,"verified":False,
                                    "verification_status":"unconfirmed"}}.items():
                stack.enter_context(patch.object(bot,name,return_value=value))
            stack.enter_context(patch.object(bot,"DISABLE_PYAUTOGUI_FALLBACK",False))
            stack.enter_context(patch.object(bot,"PYAUTOGUI_OK",True))
            stack.enter_context(patch.object(bot,"USE_COORDINATES",True))
            stack.enter_context(patch.object(bot,"USE_MITMPROXY",False))
            stack.enter_context(patch.object(bot.time,"sleep"))
            result=bot.perform_join_club({"name":"test"},{"action":"join_club"})
        self.assertTrue(result["success"])
        self.assertEqual("joined",result["club_join_status"])
        self.assertEqual("lobby_vision",result["join_verification"]["source"])

    def test_later_proxy_rejection_overrides_earlier_success(self):
        import clubgg_bot as bot
        records=[{"url":"https://clubgg.com/clubs/924529/join", "status":200, "payload":{"joined":True}},
                 {"url":"https://clubgg.com/clubs/924529/join", "status":403, "payload":{"joined":False}}]
        self.assertFalse(bot.summarize_proxy_verification(records,"join","924529")["success"])

    def test_sessions_rotate_and_publish_decoder_context(self):
        import clubgg_bot as bot
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"events.jsonl"
            with patch.object(bot,"NATIVE_EVENTS_PATH",str(path)):
                bot.begin_verification_session()
                first=bot._native_session_id
                bot.begin_verification_session()
                second=bot._native_session_id
            self.assertNotEqual(first,second)
            context=json.loads(Path(str(path)+".session.json").read_text())
            self.assertEqual(second,context["session_id"])
            self.assertTrue(context["wire_decoder_available"])


class ClubStatusWriteTests(unittest.TestCase):
    # A plain join makes the account a MEMBER ("Club Joined"); only entering a club
    # room is "in_club". The two must write different worker_status, and a join must
    # carry club_code so the dashboard can show/record which club.
    def _captured(self, result, current_task):
        import clubgg_bot as bot
        with patch.object(bot, "update_animator_fields") as writer:
            bot.update_animator_for_club_access_success(
                "animator-1", result, task_id="t1", current_task=current_task)
        self.assertEqual(1, writer.call_count)
        return writer.call_args.kwargs

    def test_join_writes_joined_not_in_club_with_club_code(self):
        fields = self._captured(
            {"club_code": "924529", "club_id": "uuid-9", "club_name": "NPN MASSIV"},
            "join_club")
        self.assertEqual("joined", fields["worker_status"])
        self.assertEqual("joined", fields["club_join_status"])
        self.assertEqual("924529", fields["club_code"])

    def test_enter_writes_in_club(self):
        fields = self._captured(
            {"club_code": "924529", "club_action": "enter_club"}, "enter_club")
        self.assertEqual("in_club", fields["worker_status"])
        self.assertEqual("joined", fields["club_join_status"])


class PrepareJoinScreenTests(unittest.TestCase):
    # The join must not be false-blocked by a single unreadable capture frame
    # (None). It should re-read, treat a clear screen (False) as go, and dismiss
    # a positively-visible promo (True) before proceeding.
    def _run(self, states, dismiss=True):
        import clubgg_bot as bot
        seq = list(states)
        with ExitStack() as stack:
            stack.enter_context(patch.object(bot, "force_foreground_window"))
            stack.enter_context(patch.object(bot, "find_clubgg_hwnd", return_value=1))
            stack.enter_context(patch.object(bot.time, "sleep"))
            stack.enter_context(patch.object(bot, "dismiss_promo_popup", return_value=dismiss))
            stack.enter_context(patch.object(bot, "promo_popup_state", side_effect=seq))
            return bot.prepare_join_screen()

    def test_clear_screen_proceeds(self):
        self.assertTrue(self._run([False]))

    def test_transient_unknown_then_clear_proceeds(self):
        # One/two glitchy frames then a clear read must still proceed.
        self.assertTrue(self._run([None, None, False]))

    def test_persistent_unknown_blocks(self):
        self.assertFalse(self._run([None, None, None, None, None]))

    def test_visible_promo_dismissed_then_clear_proceeds(self):
        self.assertTrue(self._run([True, False], dismiss=True))

    def test_visible_promo_not_cleared_blocks(self):
        self.assertFalse(self._run([True, True, True, True, True, True], dismiss=True))


class GamePortDetectionTests(unittest.TestCase):
    # The club protocol moved from TCP 7010 (older builds) to 7000 (2026-10-31). The
    # decoder detects the game port from the capture instead of hard-coding one, so a
    # future port move does not silently blind native join verification again.
    def _pkt(self, source_port, target_port, payload=b"x"):
        from tcp_capture import Packet
        return Packet("1.1.1.1", "2.2.2.2", source_port, target_port, 0, 0, payload, 0.0)

    def test_detects_7000_club_socket(self):
        from club_native_decoder import _detect_game_port
        packets = [self._pkt(64262, 7000), self._pkt(7000, 64262), self._pkt(64262, 7000)]
        self.assertEqual(7000, _detect_game_port(packets))

    def test_prefers_known_club_port_over_cdn_noise(self):
        from club_native_decoder import _detect_game_port
        packets = [self._pkt(50001, 443), self._pkt(443, 50001), self._pkt(64262, 7010)]
        self.assertEqual(7010, _detect_game_port(packets))

    def test_443_is_never_the_game_port(self):
        from club_native_decoder import _detect_game_port
        self.assertIsNone(_detect_game_port([self._pkt(50001, 443), self._pkt(443, 50001)]))


class LoginEvidenceTests(unittest.TestCase):
    def test_blocked_screenshot_is_not_login_evidence(self):
        import clubgg_bot as bot
        with patch.object(bot,"USE_MITMPROXY",False), patch.object(bot,"image_visible",return_value=False), patch.object(bot,"login_form_still_visible",return_value=False), patch.object(bot,"clubgg_capture_blocked",return_value=True), patch.object(bot.time,"sleep"), patch.object(bot.log,"info"), patch.object(bot.time,"time",side_effect=[0,0,0.1,1]):
            self.assertFalse(bot.detect_logged_in_home(timeout=0.5)[0])

    def test_session_reuse_requires_explicit_confirmation(self):
        import clubgg_bot as bot
        with patch.object(bot,"focus_clubgg_window"), patch.object(bot,"detect_logged_in_home",return_value=(False,"unconfirmed")), patch.object(bot,"USE_MITMPROXY",False):
            self.assertFalse(bot.current_clubgg_session_ready()[0])


class NativeJoinIntegrationTests(unittest.TestCase):
    run_flow = JoinFlowTests.run_flow
    def test_capture_unavailable_falls_back_to_mitm_verification(self):
        import clubgg_bot as bot
        # A ClubGG auto-update breaks the native decoder build. Native netsh
        # capture is a redundant evidence source, so its failure must NOT block
        # the join: the clicks still run and MITM-decrypted traffic
        # (wait_for_join_evidence) confirms the join on its own.
        with patch.object(bot,"NATIVE_CAPTURE_ENABLED",True), patch.object(bot,"NativeCapture") as manager:
            manager.return_value.start.return_value={"success":False,"error":"Client build differs from the validated native decoder build"}
            result=self.run_flow({"success":True,"verified":True,"verification_status":"confirmed"})
            self.assertTrue(result["success"])
            self.assertEqual("joined",result["club_join_status"])
            # Native capture was skipped entirely, so it is never stopped.
            manager.return_value.stop.assert_not_called()

    def test_capture_is_stopped_after_join_attempt(self):
        import clubgg_bot as bot
        with patch.object(bot,"NATIVE_CAPTURE_ENABLED",True), patch.object(bot,"NativeCapture") as manager:
            manager.return_value.start.return_value={"success":True}
            manager.return_value.stop.return_value={"success":True}
            result=self.run_flow({"success":True,"verified":True,"verification_status":"confirmed"})
            self.assertTrue(result["verified"])
            manager.return_value.stop.assert_called_once()
