import os
import unittest
from unittest.mock import patch


class TestMitmProxySupport(unittest.TestCase):
    def test_observed_login_requires_nonempty_token_and_redacts_it(self):
        import importlib.util
        import json
        import tempfile
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("live_login_addon", "registration_flow/mitm_result_addon.py")
        addon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(addon)
        with tempfile.TemporaryDirectory() as directory:
            addon.RESULT_PATH = os.path.join(directory, "results.json")
            flow = SimpleNamespace(request=SimpleNamespace(pretty_url="https://signin01.plservice01.com/v1/onepass/auth/login", method="POST", content=b"{}"), response=SimpleNamespace(status_code=201, content=b'{"accessToken":"TEST_SECRET"}'))
            addon.response(flow)
            with open(addon.RESULT_PATH) as handle:
                text = handle.read()
            self.assertNotIn("TEST_SECRET", text)
            self.assertTrue(json.loads(text)["records"][-1]["payload"]["authenticated"])
            flow.response.content = b'{"accessToken":""}'
            addon.response(flow)
            with open(addon.RESULT_PATH) as handle:
                self.assertFalse(json.load(handle)["records"][-1]["payload"].get("authenticated", False))

    def test_mitm_login_does_not_use_blocked_capture(self):
        import clubgg_bot as bot
        with patch.object(bot, "USE_MITMPROXY", True), patch.object(bot, "read_proxy_verification", return_value={"success": True}), patch.object(bot, "clubgg_capture_blocked") as capture:
            self.assertTrue(bot.detect_logged_in_home(timeout=1)[0])
            capture.assert_not_called()

    def test_old_capture_cannot_verify_new_session(self):
        import io
        import clubgg_bot as bot
        data = '{"records":[{"url":"https://clubgg.com/login","status":200,"payload":{"authenticated":true},"captured_at":10}]}'
        with patch.object(bot, "USE_MITMPROXY", True), patch.object(bot, "_mitm_session_started", 20), patch("builtins.open", return_value=io.StringIO(data)):
            self.assertFalse(bot.read_proxy_verification()["success"])

    def test_rule_maps_nested_verdict_and_request_club(self):
        import importlib.util
        import json
        import tempfile
        from urllib.parse import urlsplit
        spec = importlib.util.spec_from_file_location("rules_addon", "registration_flow/mitm_result_addon.py")
        addon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(addon)
        with tempfile.TemporaryDirectory() as directory:
            addon.RULES_PATH = os.path.join(directory, "rules.json")
            with open(addon.RULES_PATH, "w") as handle:
                json.dump([{"kind":"join", "host":"clubgg.com", "path":"/rpc", "success_path":"result.code", "success_value":0, "club_source":"request", "club_path":"clubCode"}], handle)
            parts = urlsplit("https://clubgg.com/rpc")
            self.assertEqual("XYZ", addon.apply_rules(parts, 200, {"result":{"code":0}}, b'{"clubCode":"XYZ"}')["club_code"])
            self.assertIsNone(addon.apply_rules(parts, 200, {"result":{"code":1}}, b'{"clubCode":"XYZ"}'))
            self.assertIsNone(addon.apply_rules(parts, 500, {"result":{"code":0}}, b'{"clubCode":"XYZ"}'))

    def test_capture_filters_secrets_and_hosts(self):
        import importlib.util
        import json
        import tempfile
        from types import SimpleNamespace
        spec = importlib.util.spec_from_file_location("capture_addon", "registration_flow/mitm_result_addon.py")
        addon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(addon)
        with tempfile.TemporaryDirectory() as directory:
            addon.RESULT_PATH = os.path.join(directory, "results.json")
            flow = SimpleNamespace(request=SimpleNamespace(pretty_url="https://clubgg.com/session?token=secret", method="POST"), response=SimpleNamespace(status_code=200, content=b'{"authenticated":true,"token":"secret","password":"secret"}'))
            addon.response(flow)
            with open(addon.RESULT_PATH) as handle:
                saved = handle.read()
            self.assertNotIn("secret", saved)
            self.assertEqual({"authenticated": True}, json.loads(saved)["records"][0]["payload"])
            flow.request.pretty_url = "https://unrelated.example/login"
            addon.response(flow)
            with open(addon.RESULT_PATH) as handle:
                self.assertEqual(1, len(json.load(handle)["records"]))

    def test_detect_clubgg_launcher_path_prefers_real_install_folder(self):
        import clubgg_bot

        with patch.object(clubgg_bot.os.path, "isfile", side_effect=lambda p: p == r"C:\Program Files\ClubGG\ClubGG.exe"):
            self.assertEqual(r"C:\Program Files\ClubGG\ClubGG.exe", clubgg_bot.detect_clubgg_launcher_path())

    def test_get_mitmproxy_server_uses_env_values(self):
        from clubgg_bot import get_mitmproxy_server

        self.assertEqual("http://127.0.0.1:8080", get_mitmproxy_server("127.0.0.1", 8080))
        self.assertEqual("http://localhost:9000", get_mitmproxy_server("localhost", 9000))

    def test_find_free_port_skips_in_use_ports(self):
        from clubgg_bot import find_free_port

        port = find_free_port(8080)
        self.assertIsInstance(port, int)
        self.assertGreater(port, 0)

    def test_resolve_webview_proxy_prefers_mitmproxy_when_enabled(self):
        from clubgg_bot import find_free_port, resolve_webview_proxy

        port = find_free_port(8080, "127.0.0.1")
        self.assertEqual(
            f"http://127.0.0.1:{port}",
            resolve_webview_proxy(mitmproxy_enabled=True, mitmproxy_host="127.0.0.1", mitmproxy_port=port),
        )

    def test_resolve_webview_proxy_falls_back_to_dashboard_proxy(self):
        from clubgg_bot import resolve_webview_proxy

        self.assertEqual(
            "http://example-proxy:8080",
            resolve_webview_proxy(
                animator={"proxy": "example-proxy:8080"},
                dashboard_proxy_enabled=True,
                mitmproxy_enabled=False,
            ),
        )

    def test_summarize_proxy_verification_login_success(self):
        from clubgg_bot import summarize_proxy_verification

        events = [{
            "url": "https://clubgg.example/api/session",
            "method": "GET",
            "status_code": 200,
            "response": {"body": {"authenticated": True, "user": {"id": "abc123"}, "session": {"active": True}}},
        }]

        result = summarize_proxy_verification(events, kind="login")
        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "verified")

    def test_summarize_proxy_verification_join_success(self):
        from clubgg_bot import summarize_proxy_verification

        events = [{
            "url": "https://clubgg.example/api/clubs/XYZ123/membership",
            "method": "POST",
            "status_code": 200,
            "response": {"body": {"success": True, "joined": True, "club_id": "XYZ123"}},
        }]

        result = summarize_proxy_verification(events, kind="join", club_code="XYZ123")
        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "verified")

    @patch("proxy_preflight.check_proxy", return_value={"success": True})
    @patch("mitm_system_proxy.enable")
    @patch("mitm_system_proxy.restore")
    @patch("clubgg_bot.socket.create_connection")
    @patch("clubgg_bot.subprocess.Popen")
    def test_start_mitm_forwarder_builds_command(self, popen, connection, restore, enable, preflight):
        popen.return_value.poll.return_value = None
        from clubgg_bot import find_free_port, start_mitm_forwarder

        listen_port = find_free_port(8080, "127.0.0.1")
        info = start_mitm_forwarder(
            proxy_server="http://42.42.42.42:8080",
            listen_host="127.0.0.1",
            listen_port=listen_port,
            addon_path="C:/tmp/mitm_result_addon.py",
        )

        self.assertIn("mitmdump", os.path.basename(info["command"][0]).lower())
        self.assertIn("-s", info["command"])
        self.assertTrue(any("mitm_result_addon.py" in str(part) for part in info["command"]))
        self.assertEqual(str(listen_port), info["command"][4])
        self.assertEqual("http://42.42.42.42:8080", info["upstream_proxy"])

    def test_rejects_negative_login_and_wrong_club(self):
        from clubgg_bot import summarize_proxy_verification
        self.assertFalse(summarize_proxy_verification([{"url": "https://clubgg.com/login", "status": 200, "payload": {"authenticated": False}}])["success"])
        self.assertFalse(summarize_proxy_verification([{"url": "https://clubgg.com/club", "status": 200, "payload": {"joined": True, "club_code": "OTHER"}}], kind="join", club_code="TARGET")["success"])

    @patch("clubgg_bot.subprocess.Popen")
    def test_proxy_exit_is_failure(self, popen):
        from clubgg_bot import start_mitm_forwarder, find_free_port
        popen.return_value.poll.return_value = 1
        self.assertFalse(start_mitm_forwarder(listen_port=find_free_port(8080))["success"])

    def test_addon_payload_format(self):
        from clubgg_bot import summarize_proxy_verification
        self.assertTrue(summarize_proxy_verification([{"url": "https://clubgg.com/session", "status": 200, "payload": {"authenticated": True}}])["success"])

    def test_launch_clubgg_with_cdp_starts_mitm_forwarder(self):
        import clubgg_bot

        with patch.object(clubgg_bot.os.path, "isfile", return_value=True), \
             patch.object(clubgg_bot, "REQUIRE_DASHBOARD_PROXY", False), \
             patch.object(clubgg_bot, "USE_MITMPROXY", True), \
             patch.object(clubgg_bot, "kill_clubgg"), \
             patch.object(clubgg_bot, "is_windows_admin", return_value=True), \
             patch.object(clubgg_bot, "get_webview_profile_dir", return_value="C:/tmp/clubgg-profile"), \
             patch.object(clubgg_bot, "get_device_fingerprint", return_value=None), \
             patch.object(clubgg_bot, "start_mitm_forwarder", return_value={"success": True, "listen_url": "http://127.0.0.1:9090", "listen_port": 9090}) as start_mitm_mock, \
             patch.object(clubgg_bot.subprocess, "Popen") as popen_mock:
            result = clubgg_bot.launch_clubgg_with_cdp()

        self.assertTrue(result)
        start_mitm_mock.assert_called_once()
        self.assertIn("--proxy-server=http://127.0.0.1:9090", popen_mock.call_args.kwargs["env"]["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"])


if __name__ == "__main__":
    unittest.main()
