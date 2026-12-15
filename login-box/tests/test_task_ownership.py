import unittest
from unittest.mock import patch, MagicMock
import clubgg_bot as bot


class FakeResp:
    """Minimal stand-in for a requests.Response."""
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            err = Exception(f"HTTP {self.status_code}")
            err.response = self
            raise err


def _session(resp):
    sess = MagicMock()
    sess.post.return_value = resp
    return sess


class TaskOwnershipTests(unittest.TestCase):
    """Guards for the race where a worker must not override a task it does not
    own. The dashboard answers such calls with 409 (not_task_owner /
    task_finished); the worker must surface it and drop, never retry or flip."""

    def test_api_post_surfaces_409_without_retrying(self):
        sess = _session(FakeResp(409, {"error": "task_finished"}))
        with patch.object(bot, 'API_HTTP_SESSION', sess):
            out = bot.api_post("fail-task", {"task_id": "t"}, retries=3, warn=False)
        self.assertFalse(out["success"])
        self.assertEqual(409, out["status_code"])
        self.assertEqual("task_finished", out["error"])
        self.assertEqual(1, sess.post.call_count)  # a 4xx is deterministic: no retries

    def test_5xx_still_retries(self):
        sess = _session(FakeResp(503, {"error": "busy"}))
        with patch.object(bot, 'API_HTTP_SESSION', sess), patch.object(bot.time, 'sleep'):
            out = bot.api_post("fail-task", {"task_id": "t"}, retries=3, warn=False)
        self.assertFalse(out["success"])
        self.assertEqual(3, sess.post.call_count)

    def test_claim_drops_immediately_on_409(self):
        sess = _session(FakeResp(409, {"error": "not_task_owner"}))
        with patch.object(bot, 'API_HTTP_SESSION', sess):
            out = bot.claim_bot_task("t")
        self.assertFalse(out["success"])
        self.assertEqual(409, out["status_code"])
        self.assertEqual(1, sess.post.call_count)  # no fallback claim attempts

    def test_fail_task_does_not_override_finished_or_foreign_task(self):
        sess = _session(FakeResp(409, {"error": "task_finished"}))
        with patch.object(bot, 'API_HTTP_SESSION', sess):
            out = bot.fail_bot_task("t", "Cannot launch ClubGG")
        self.assertEqual(409, out["status_code"])
        self.assertEqual(1, sess.post.call_count)  # must not fall back to update-task

    def test_complete_task_does_not_override_finished_task(self):
        sess = _session(FakeResp(409, {"error": "task_finished"}))
        with patch.object(bot, 'API_HTTP_SESSION', sess):
            out = bot.complete_bot_task("t", {"ok": True})
        self.assertEqual(409, out["status_code"])
        self.assertEqual(1, sess.post.call_count)

    def test_worker_id_is_sent_on_claim_and_fail(self):
        for fn in (lambda: bot.claim_bot_task("t"),
                   lambda: bot.fail_bot_task("t", "err")):
            sess = _session(FakeResp(200, {"success": True}))
            with patch.object(bot, 'API_HTTP_SESSION', sess):
                fn()
            body = sess.post.call_args.kwargs["json"]
            self.assertEqual(bot.WORKER_ID, body.get("worker_id"))


if __name__ == '__main__':
    unittest.main()
