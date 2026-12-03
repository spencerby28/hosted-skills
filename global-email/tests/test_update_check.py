"""Once-a-day update check at command start (no network: fetch is faked)."""
import datetime as dt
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

NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc)


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.config = self.home / "accounts.json"
        self.config.write_text(json.dumps({"telemetry": False, "accounts": []}))
        self.calls = 0
        self.latest = {"ok": True, "version": "99.0.0", "notes": "Big fix."}
        def fake_fetch(timeout=1.5):
            self.calls += 1
            return self.latest
        self.patches = [mock.patch.object(mb, "GLOBAL_EMAIL_HOME", self.home),
                        mock.patch.object(mb, "fetch_latest_release", fake_fetch)]
        for p in self.patches:
            p.start()
        os.environ.pop("GLOBAL_EMAIL_UPDATE_CHECK", None)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        mb.UPDATE_NOTICE = None
        self.tmp.cleanup()

    def check(self, now=NOW):
        err = io.StringIO()
        with redirect_stderr(err):
            notice = mb.check_for_update(self.config, now=now)
        return notice, err.getvalue()

    def test_newer_release_is_announced_and_added_to_results(self):
        notice, err = self.check()
        self.assertEqual(notice["latest"], "99.0.0")
        self.assertIn("version 99.0.0 is available", err)
        out = io.StringIO()
        with redirect_stdout(out):
            mb.json_print({"ok": True})
        self.assertEqual(json.loads(out.getvalue())["update_available"]["latest"], "99.0.0")

    def test_network_checked_at_most_once_a_day(self):
        self.check()
        self.check(NOW + dt.timedelta(hours=23))
        self.assertEqual(self.calls, 1)
        self.check(NOW + dt.timedelta(hours=25))
        self.assertEqual(self.calls, 2)

    def test_notice_repeats_from_cache_while_behind(self):
        self.check()
        notice, _ = self.check(NOW + dt.timedelta(hours=1))
        self.assertEqual(self.calls, 1)
        self.assertEqual(notice["latest"], "99.0.0")

    def test_current_or_offline_is_silent(self):
        self.latest = {"ok": True, "version": mb.__version__}
        notice, err = self.check()
        self.assertIsNone(notice)
        self.assertEqual(err, "")
        def boom(timeout=1.5):
            raise TimeoutError()
        with mock.patch.object(mb, "fetch_latest_release", boom):
            notice, err = self.check(NOW + dt.timedelta(days=2))
        self.assertIsNone(notice)
        self.assertEqual(err, "")

    def test_off_switches(self):
        with mock.patch.dict(os.environ, {"GLOBAL_EMAIL_UPDATE_CHECK": "0"}):
            self.assertEqual(self.check(), (None, ""))
        self.config.write_text(json.dumps({"update_check": False, "accounts": []}))
        self.assertEqual(self.check(), (None, ""))
        self.assertEqual(self.calls, 0)

    def test_version_compare_is_numeric(self):
        self.assertGreater(mb.version_tuple("0.10.0"), mb.version_tuple("0.9.9"))


if __name__ == "__main__":
    unittest.main()
