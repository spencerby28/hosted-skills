"""Default data-folder resolution: env, then ~/.global-email, then legacy ~/.codex/global-email."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_bridge as mb  # noqa: E402


class HomeTests(unittest.TestCase):
    def resolve(self, home: Path, env_home: str | None = None) -> Path:
        env = {"HOME": str(home)}
        if env_home:
            env["GLOBAL_EMAIL_HOME"] = env_home
        with mock.patch.dict(os.environ, env, clear=True):
            return mb.default_home()

    def test_fresh_machine_uses_dot_global_email(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.resolve(Path(tmp)), Path(tmp) / ".global-email")

    def test_legacy_codex_folder_still_used_when_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".codex/global-email").mkdir(parents=True)
            self.assertEqual(self.resolve(Path(tmp)), Path(tmp) / ".codex/global-email")

    def test_new_folder_wins_over_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".codex/global-email").mkdir(parents=True)
            (Path(tmp) / ".global-email").mkdir()
            self.assertEqual(self.resolve(Path(tmp)), Path(tmp) / ".global-email")

    def test_env_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.resolve(Path(tmp), env_home=f"{tmp}/x"), Path(tmp) / "x")


if __name__ == "__main__":
    unittest.main()
