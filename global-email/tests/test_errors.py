"""Offline tests for how failures are reported (fake transports only)."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_bridge as mb  # noqa: E402


class HttpError(Exception):
    """Stands in for googleapiclient's HttpError, which is not a BridgeError."""


class FakeImap:
    def __init__(self, data):
        self.data = data

    def uid(self, *args):
        return "OK", self.data

    def logout(self):
        pass


class ErrorReportingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "accounts.json"
        self.config.write_text(json.dumps({"accounts": [
            {"id": "g", "provider": "gmail", "email": "g@example.com"},
            {"id": "i", "provider": "imap", "email": "i@example.com"},
        ]}))

    def run_read(self, account, message_id):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(mb, "check_for_update"), mock.patch.object(mb, "record_run") as record, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mb.main(["read", "--config", str(self.config), "--account", account, "--message-id", message_id])
        top_error = record.call_args.args[2]
        return code, json.loads(out.getvalue()), err.getvalue(), top_error

    def test_provider_library_error_is_reported_as_json(self):
        boom = HttpError('<HttpError 404 returned "Requested entity was not found.">')
        with mock.patch.object(mb, "gmail_read", side_effect=boom):
            code, result, stderr, top_error = self.run_read("g", "abc")
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertIn("Requested entity was not found", result["error"])
        self.assertIn("Traceback", stderr)
        self.assertEqual(mb.error_kind(top_error), "not_found")

    def test_missing_imap_message_says_not_found(self):
        with mock.patch.object(mb, "imap_connect", return_value=FakeImap([None])):
            code, result, _, top_error = self.run_read("i", "77")
        self.assertEqual(code, 2)
        self.assertIn("Message not found", result["error"])
        self.assertIn("UID 77", result["error"])
        self.assertEqual(mb.error_kind(top_error), "not_found")

    def test_unreadable_imap_response_is_still_called_malformed(self):
        with mock.patch.object(mb, "imap_connect", return_value=FakeImap([b")"])):
            _, result, _, _ = self.run_read("i", "77")
        self.assertIn("Malformed IMAP read response", result["error"])


if __name__ == "__main__":
    unittest.main()
