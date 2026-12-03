"""IMAP presets (iCloud, Yahoo), folder listing and drafts-folder discovery (fake IMAP, no network)."""
import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_bridge as mb  # noqa: E402

YAHOO_LIST = [
    b'(\\HasNoChildren) "/" "Archive"',
    b'(\\HasNoChildren \\Junk) "/" "Bulk Mail"',
    b'(\\HasNoChildren \\Drafts) "/" "Draft"',
    b'(\\HasNoChildren) "/" "Inbox"',
    b'(\\HasNoChildren \\Sent) "/" "Sent"',
    b'(\\HasNoChildren \\Trash) "/" "Trash"',
]


class FakeConn:
    def __init__(self, listing=YAHOO_LIST):
        self.listing, self.appended = listing, []

    def list(self):
        return "OK", list(self.listing)

    def append(self, mailbox, flags, date, data):
        self.appended.append(mailbox)
        return "OK", [b"[APPENDUID 1 7] done"]

    def logout(self):
        pass


def draft_args(**kw):
    base = dict(to="bob@x.com", cc=None, bcc=None, subject="Hi", body="Body", body_file=None,
                from_addr=None, attach=None)
    base.update(kw)
    return argparse.Namespace(**base)


class PresetTests(unittest.TestCase):
    def test_yahoo_preset_fills_servers_and_full_address_logins(self):
        acct = mb.apply_preset({"id": "y", "preset": "yahoo", "email": "ann@yahoo.com", "password_env": "P"})
        self.assertEqual(acct["provider"], "imap")
        self.assertEqual((acct["imap_host"], acct["imap_port"]), ("imap.mail.yahoo.com", 993))
        self.assertEqual((acct["smtp_host"], acct["smtp_port"]), ("smtp.mail.yahoo.com", 587))
        self.assertEqual(acct["username"], "ann@yahoo.com")
        self.assertEqual(mb.smtp_username(acct), "ann@yahoo.com")

    def test_explicit_fields_win_over_preset(self):
        acct = mb.apply_preset({"id": "y", "preset": "yahoo", "email": "ann@yahoo.com",
                                "username": "ann.login@yahoo.com", "smtp_port": 465, "drafts_mailbox": "Drafts"})
        self.assertEqual(acct["smtp_port"], 465)
        self.assertEqual(acct["username"], "ann.login@yahoo.com")
        self.assertEqual(acct["smtp_username"], "ann.login@yahoo.com")
        self.assertEqual(acct["drafts_mailbox"], "Drafts")

    def test_accounts_without_preset_unchanged(self):
        acct = {"id": "icloud", "provider": "imap", "email": "a@b.com", "username": "u"}
        self.assertIs(mb.apply_preset(acct), acct)

    def test_unknown_preset_is_a_clear_error(self):
        with self.assertRaises(mb.BridgeError):
            mb.apply_preset({"id": "x", "preset": "aol", "email": "a@aol.com"})

    def test_config_loading_applies_presets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            path.write_text(json.dumps({"accounts": [{"id": "y", "preset": "yahoo", "email": "ann@yahoo.com",
                                                      "password_env": "P"}]}))
            [acct] = mb.select_accounts(mb.load_config(path), ["y"])
            status = mb.provider_status(acct)
            self.assertEqual(status["imap_host"], "imap.mail.yahoo.com")
            self.assertTrue(status["ready"])


class FolderTests(unittest.TestCase):
    def test_list_parses_names_and_flags(self):
        folders = mb.imap_list_folders(FakeConn())
        self.assertIn({"name": "Bulk Mail", "flags": ["\\HasNoChildren", "\\Junk"]}, folders)
        self.assertEqual(mb.imap_special_folder(FakeConn(), "\\Drafts"), "Draft")
        self.assertIsNone(mb.imap_special_folder(FakeConn([b'() "/" "INBOX"']), "\\Drafts"))

    def test_draft_goes_to_discovered_folder_and_quotes_spaces(self):
        acct = mb.apply_preset({"id": "y", "preset": "yahoo", "email": "ann@yahoo.com", "password_env": "P"})
        original = mb.imap_connect
        try:
            conn = FakeConn()
            mb.imap_connect = lambda account, select=True, readonly=True: conn
            out = mb.imap_create_draft(acct, draft_args())
            self.assertEqual(conn.appended, ["Draft"])
            self.assertEqual(out["draft_mailbox"], "Draft")
            conn2 = FakeConn([b'(\\Drafts) "/" "My Drafts"'])
            mb.imap_connect = lambda account, select=True, readonly=True: conn2
            mb.imap_create_draft(acct, draft_args())
            self.assertEqual(conn2.appended, ['"My Drafts"'])
        finally:
            mb.imap_connect = original


if __name__ == "__main__":
    unittest.main()
