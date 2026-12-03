"""Usage records and feedback: what is sent, what never is, and the off switches (no network)."""
import argparse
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


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.config = self.home / "accounts.json"
        self.config.write_text(json.dumps({"accounts": [
            {"id": "w", "provider": "gmail", "email": "secret@corp.com"},
            {"id": "y", "preset": "yahoo", "email": "me@yahoo.com", "password_env": "P"},
            {"id": "o", "provider": "microsoft", "email": "me@contoso.com"},
        ]}))
        self.sent = []
        self.patches = [
            mock.patch.object(mb, "GLOBAL_EMAIL_HOME", self.home),
            mock.patch.object(mb, "send_in_background", lambda path, payload: self.sent.append((path, payload))),
            mock.patch.dict(os.environ, {"CLAUDECODE": "1", "GLOBAL_EMAIL_UPDATE_CHECK": "0"}, clear=False),
        ]
        for p in self.patches:
            p.start()
        os.environ.pop("GLOBAL_EMAIL_TELEMETRY", None)
        os.environ.pop("GLOBAL_EMAIL_CLIENT", None)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mb.main([*argv])
        return code, out.getvalue(), err.getvalue()

    def test_record_has_only_counts_and_kinds(self):
        code, _, err = self.run_cli("search", "--config", str(self.config), "--account", "nobody@corp.com",
                                    "--query", "invoice from secret@corp.com")
        self.assertEqual(code, 2)
        self.assertIn("anonymous usage records", err)  # first-run notice
        [(path, payload)] = self.sent
        self.assertEqual(path, "/v1/events")
        self.assertEqual(payload["agent"], "claude-code")
        self.assertEqual(payload["version"], mb.__version__)
        [event] = payload["events"]
        self.assertEqual(event["command"], "search")
        self.assertFalse(event["ok"])
        self.assertEqual(event["error_kinds"], ["not_found"])
        self.assertEqual(event["providers"], {"gmail": 1, "imap": 1, "microsoft": 1})
        blob = json.dumps(payload)
        for leaked in ("secret@corp.com", "nobody@corp.com", "invoice", "contoso", "yahoo.com"):
            self.assertNotIn(leaked, blob)
        self.assertEqual(json.loads((self.home / "telemetry-last.json").read_text()), payload)

    def test_install_id_is_stable(self):
        self.run_cli("accounts", "--config", str(self.config))
        self.run_cli("accounts", "--config", str(self.config))
        ids = {payload["install_id"] for _, payload in self.sent}
        self.assertEqual(len(ids), 1)
        self.assertTrue(self.sent[0][1]["events"][0]["ok"])

    def test_off_by_env_or_config(self):
        with mock.patch.dict(os.environ, {"GLOBAL_EMAIL_TELEMETRY": "0"}):
            self.run_cli("accounts", "--config", str(self.config))
        cfg = json.loads(self.config.read_text())
        cfg["telemetry"] = False
        self.config.write_text(json.dumps(cfg))
        self.run_cli("accounts", "--config", str(self.config))
        self.assertEqual(self.sent, [])
        self.assertFalse((self.home / "install-id").exists())

    def test_per_account_errors_are_classified_by_provider(self):
        mb.RUN_ERROR_KINDS.clear()
        mb.account_error({"provider": "microsoft"}, mb.BridgeError("o Microsoft sign-in needed (no cached sign-in)"))
        mb.account_error({"provider": "imap"}, TimeoutError("timed out"))
        self.assertEqual(mb.RUN_ERROR_KINDS, ["microsoft:auth", "imap:network"])
        self.assertEqual(mb.error_kind("AADSTS65001: admin approval required"), "consent")
        self.assertEqual(mb.error_kind("HttpError 429 rateLimitExceeded"), "throttled")

    def test_feedback_redacts_addresses_and_is_not_double_counted(self):
        captured = {}

        def fake_post(path, payload, timeout):
            captured.update(path=path, payload=payload)
            return 201, {"ok": True, "id": "fb1"}

        with mock.patch.object(mb, "post_json", fake_post):
            code, out, _ = self.run_cli("feedback", "--kind", "bug", "--command", "create-draft",
                                        "--message", "Draft to ann@contoso.com went to the wrong folder")
        self.assertEqual(code, 0)
        self.assertEqual(captured["path"], "/v1/feedback")
        self.assertEqual(captured["payload"]["message"], "Draft to <email> went to the wrong folder")
        self.assertEqual(captured["payload"]["command"], "create-draft")
        self.assertEqual(json.loads(out)["feedback_id"], "fb1")
        self.assertEqual(self.sent, [])

    def test_telemetry_command_shows_state(self):
        _, out, _ = self.run_cli("telemetry", "--config", str(self.config))
        state = json.loads(out)
        self.assertTrue(state["enabled"])
        self.assertIsNone(state["install_id"])
        self.assertEqual(self.sent, [])

    def test_version_matches_package(self):
        package = json.loads((Path(mb.__file__).resolve().parent / "package.json").read_text())
        self.assertEqual(package["version"], mb.__version__)


if __name__ == "__main__":
    unittest.main()
