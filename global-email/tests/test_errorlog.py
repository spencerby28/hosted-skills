"""Errors are never silent: logged locally, flagged to the agent when unexplained, reportable on purpose."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_bridge as mb  # noqa: E402


class ErrorLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.config = self.home / "accounts.json"
        self.config.write_text(json.dumps({"accounts": [{"id": "g", "provider": "gmail", "email": "me@corp.com"}]}))
        patches = [
            mock.patch.object(mb, "GLOBAL_EMAIL_HOME", self.home),
            mock.patch.object(mb, "send_in_background", lambda path, payload: None),
            mock.patch.object(mb, "CURRENT_COMMAND", "search"),
            mock.patch.dict(os.environ, {"GLOBAL_EMAIL_UPDATE_CHECK": "0", "GLOBAL_EMAIL_TELEMETRY": "0"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mb.main([*argv])
        return code, out.getvalue(), err.getvalue()

    def fail_search_with(self, exc):
        with mock.patch.object(mb, "gmail_search", side_effect=exc):
            return self.run_cli("search", "--config", str(self.config), "--account", "g")

    def log(self):
        return [json.loads(line) for line in (self.home / "errors.jsonl").read_text().splitlines()]

    def test_unexplained_error_is_logged_and_flagged_in_the_result(self):
        _, out, _ = self.fail_search_with(KeyError("labelIds"))
        result = json.loads(out)
        self.assertIn("feedback --last-error", result["report_hint"])
        [entry] = self.log()
        self.assertEqual((entry["command"], entry["kind"], entry["type"]), ("search", "other", "KeyError"))
        self.assertTrue(any("mail_bridge.py" in w or "test_errorlog.py" in w for w in entry["where"]))

    def test_explained_error_is_logged_but_not_flagged(self):
        _, out, _ = self.fail_search_with(RuntimeError("HTTP 401 unauthorized"))
        self.assertNotIn("report_hint", json.loads(out))
        self.assertEqual(self.log()[0]["kind"], "auth")

    def test_log_redacts_addresses_ids_and_home_paths(self):
        secret_id = "AAMkAGI2NGVhZTVlLTI1OTItNDJjOS1iYjQ5LWM5ZDUxZjY2"
        self.fail_search_with(RuntimeError(f"bad thing for ann@example.com id {secret_id} in {Path.home()}/x.json"))
        error = self.log()[0]["error"]
        self.assertNotIn("ann@example.com", error)
        self.assertNotIn(secret_id, error)
        self.assertNotIn(str(Path.home()), error)
        self.assertIn("<email>", error)
        self.assertIn("<id>", error)

    def test_log_keeps_only_the_last_fifty(self):
        for i in range(55):
            mb.log_local_error(f"odd failure {i}")
        entries = self.log()
        self.assertEqual(len(entries), mb.ERROR_LOG_MAX)
        self.assertEqual(entries[-1]["error"], "odd failure 54")

    def test_success_leaves_no_hint_and_no_log(self):
        with mock.patch.object(mb, "gmail_search", return_value=[]):
            _, out, _ = self.run_cli("search", "--config", str(self.config), "--account", "g")
        self.assertNotIn("report_hint", json.loads(out))
        self.assertFalse((self.home / "errors.jsonl").exists())

    def test_top_level_failure_is_logged_too(self):
        code, out, _ = self.run_cli("read", "--config", str(self.config), "--account", "nobody@x.com",
                                    "--message-id", "m1")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.log()[0]["command"], "read")

    def test_feedback_last_error_sends_the_logged_detail_on_purpose(self):
        self.fail_search_with(KeyError("labelIds"))
        captured = {}

        def fake_post(path, payload, timeout):
            captured.update(path=path, payload=payload)
            return 200, {"ok": True, "id": "fb1"}

        with mock.patch.object(mb, "post_json", fake_post):
            code, out, _ = self.run_cli("feedback", "--last-error")
        self.assertEqual(code, 0)
        payload = captured["payload"]
        self.assertEqual((captured["path"], payload["kind"], payload["command"]), ("/v1/feedback", "bug", "search"))
        self.assertIn("type=KeyError", payload["message"])
        self.assertEqual(json.loads(out)["sent"]["message"], payload["message"])  # shown in full

    def test_feedback_last_error_with_nothing_logged_says_so(self):
        code, out, _ = self.run_cli("feedback", "--last-error")
        self.assertEqual(code, 2)
        self.assertIn("nothing to attach", json.loads(out)["error"])

    def test_a_failed_report_does_not_become_the_last_error(self):
        self.fail_search_with(KeyError("labelIds"))
        with mock.patch.object(mb, "post_json", side_effect=OSError("offline")):
            self.run_cli("feedback", "--last-error")
        self.assertEqual(len(self.log()), 1)

    def test_telemetry_command_names_the_local_log(self):
        _, out, _ = self.run_cli("telemetry", "--config", str(self.config))
        self.assertIn("errors.jsonl", json.loads(out)["local_error_log"])


if __name__ == "__main__":
    unittest.main()
