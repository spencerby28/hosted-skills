"""Offline tests for `global-email update` (a local folder stands in for the update site)."""
import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_bridge as mb  # noqa: E402

NEW_BRIDGE = '__version__ = "9.9.9"\nMARK = "new"\n'
OLD_BRIDGE = '__version__ = "0.0.1"\nMARK = "old"\n'


def make_zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.site, self.install, self.home = root / "site", root / "install", root / "home"
        for folder in (self.site, self.install, self.home):
            folder.mkdir()
        (self.install / "bin").mkdir()
        (self.install / "mail_bridge.py").write_text(OLD_BRIDGE)
        (self.install / "requirements.txt").write_text("old-dep\n")
        (self.install / "global-email").write_text("#!/bin/sh\necho old\n")
        os.chmod(self.install / "global-email", 0o755)
        (self.install / "accounts.json").write_text('{"keep": true}')  # user data next to the code
        self.latest = {"version": "9.9.9", "notes": "New things"}
        self.installed_deps = []
        self.patches = [
            (mb, "UPDATE_BASE_URL", self.site.as_uri()),
            (mb, "GLOBAL_EMAIL_HOME", self.home),
            (mb, "fetch_latest_release", lambda timeout=1.5: self.latest),
            (mb, "update_install_dir", lambda: self.install),
            (mb, "update_install_requirements", lambda path: self.installed_deps.append(path.read_text())),
        ]
        self.saved = [(obj, name, getattr(obj, name)) for obj, name, _ in self.patches]
        for obj, name, value in self.patches:
            setattr(obj, name, value)
        self.publish({"mail_bridge.py": NEW_BRIDGE, "requirements.txt": "new-dep\n",
                      "global-email": "#!/bin/sh\necho new\n", "CHANGELOG.md": "# Changelog\n"})

    def tearDown(self):
        for obj, name, value in self.saved:
            setattr(obj, name, value)
        self.tmp.cleanup()

    def publish(self, files, digest=None):
        data = make_zip(files)
        (self.site / mb.UPDATE_ZIP_NAME).write_bytes(data)
        (self.site / (mb.UPDATE_ZIP_NAME + ".sha256")).write_text(
            f"{digest or hashlib.sha256(data).hexdigest()}  {mb.UPDATE_ZIP_NAME}\n")

    def run_update(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            mb.cmd_update(argparse.Namespace(check=kw.get("check", False), force=kw.get("force", False)))
        return json.loads(out.getvalue())

    def test_replaces_code_keeps_user_data_and_backs_up(self):
        result = self.run_update()
        self.assertEqual((result["updated"], result["from"], result["to"]), (True, mb.__version__, "9.9.9"))
        self.assertEqual((self.install / "mail_bridge.py").read_text(), NEW_BRIDGE)
        self.assertIn("echo new", (self.install / "global-email").read_text())
        self.assertTrue(os.access(self.install / "global-email", os.X_OK))
        self.assertEqual((self.install / "accounts.json").read_text(), '{"keep": true}')
        self.assertEqual((self.install / ".update-backup" / "mail_bridge.py").read_text(), OLD_BRIDGE)
        self.assertEqual(self.installed_deps, ["new-dep\n"])  # requirements changed, so they were installed
        self.assertEqual(sorted(p.name for p in self.install.iterdir()),
                         [".update-backup", "accounts.json", "bin", "global-email", "mail_bridge.py", "requirements.txt"])

    def test_only_replaces_optional_files_the_install_already_has(self):
        self.run_update()
        self.assertFalse((self.install / "CHANGELOG.md").exists())
        self.assertFalse((self.install / "bin" / "global-email").exists())

    def test_up_to_date_changes_nothing(self):
        self.latest = {"version": "0.0.1", "notes": ""}
        mb_version = mb.__version__
        mb.__version__ = "0.0.1"
        try:
            result = self.run_update()
        finally:
            mb.__version__ = mb_version
        self.assertFalse(result["updated"])
        self.assertEqual((self.install / "mail_bridge.py").read_text(), OLD_BRIDGE)

    def test_check_only_reports(self):
        result = self.run_update(check=True)
        self.assertEqual((result["update_available"], result["latest"]), (True, "9.9.9"))
        self.assertEqual((self.install / "mail_bridge.py").read_text(), OLD_BRIDGE)

    def test_wrong_checksum_installs_nothing(self):
        self.publish({"mail_bridge.py": NEW_BRIDGE}, digest="0" * 64)
        with self.assertRaisesRegex(mb.BridgeError, "checksum"):
            self.run_update()
        self.assertEqual((self.install / "mail_bridge.py").read_text(), OLD_BRIDGE)

    def test_zip_older_than_the_release_installs_nothing(self):
        self.latest = {"version": "10.0.0", "notes": ""}  # the site still serves 9.9.9
        with self.assertRaisesRegex(mb.BridgeError, "10.0.0"):
            self.run_update()
        self.assertEqual((self.install / "mail_bridge.py").read_text(), OLD_BRIDGE)

    def test_new_code_that_does_not_load_installs_nothing(self):
        self.publish({"mail_bridge.py": "__version__ = ("})
        with self.assertRaisesRegex(mb.BridgeError, "does not load"):
            self.run_update()
        self.assertEqual((self.install / "mail_bridge.py").read_text(), OLD_BRIDGE)

    def test_failed_requirements_install_rolls_back(self):
        def boom(path):
            raise mb.BridgeError("pip failed")
        mb.update_install_requirements = boom
        with self.assertRaisesRegex(mb.BridgeError, "pip failed"):
            self.run_update()
        self.assertEqual((self.install / "mail_bridge.py").read_text(), OLD_BRIDGE)
        self.assertEqual((self.install / "requirements.txt").read_text(), "old-dep\n")
        self.assertIn("echo old", (self.install / "global-email").read_text())

    def test_unlisted_zip_members_are_ignored(self):
        self.publish({"mail_bridge.py": NEW_BRIDGE, "../evil.txt": "x", "accounts.json": "{}"})
        self.run_update()
        self.assertEqual((self.install / "accounts.json").read_text(), '{"keep": true}')
        self.assertFalse((self.install.parent / "evil.txt").exists())

    def test_source_checkout_is_refused(self):
        (self.install / "scripts").mkdir()
        (self.install / "scripts" / "release.py").write_text("")
        with self.assertRaisesRegex(mb.BridgeError, "source checkout"):
            self.run_update()

    def test_force_reinstalls_the_same_version(self):
        (self.install / "mail_bridge.py").write_text('__version__ = "9.9.9"\nMARK = "damaged"\n')
        saved = mb.__version__
        mb.__version__ = "9.9.9"
        try:
            self.assertTrue(self.run_update(force=True)["updated"])
        finally:
            mb.__version__ = saved
        self.assertEqual((self.install / "mail_bridge.py").read_text(), NEW_BRIDGE)


if __name__ == "__main__":
    unittest.main()
