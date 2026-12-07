"""Offline tests for the Microsoft Graph provider (fake transport, no MSAL or network)."""
import argparse
import base64
import email
import json
import sys
import tempfile
import unittest
import urllib.parse
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_bridge as mb  # noqa: E402

ACCOUNT = {"id": "outlook", "provider": "microsoft", "email": "me@contoso.com"}


def item(i, conv, when, read=True, subject="Hello"):
    return {
        "id": i,
        "conversationId": conv,
        "receivedDateTime": when,
        "from": {"emailAddress": {"name": "Ann", "address": "ann@x.com"}},
        "toRecipients": [{"emailAddress": {"name": "", "address": "me@contoso.com"}}],
        "ccRecipients": [],
        "bccRecipients": [],
        "subject": subject,
        "bodyPreview": "preview " + i,
        "isRead": read,
        "isDraft": False,
        "internetMessageId": f"<{i}@x.com>",
    }


class FakeGraph:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method, url, headers, data):
        parsed = urllib.parse.urlsplit(url)
        self.calls.append({"method": method, "path": parsed.path, "query": dict(urllib.parse.parse_qsl(parsed.query)),
                           "headers": headers, "data": data})
        for (m, suffix), response in self.routes.items():
            if m == method and parsed.path.endswith(suffix):
                result = response(self.calls[-1]) if callable(response) else response
                status, body = result
                return status, {}, body if isinstance(body, bytes) else json.dumps(body).encode()
        return 404, {}, json.dumps({"error": {"code": "NotFound", "message": url}}).encode()


def search_args(**kw):
    base = dict(query=None, sender=None, subject=None, recipient=None, since=None, until=None, days=None, unread=False,
                limit=25, scan_limit=100, messages_per_thread=3)
    base.update(kw)
    return argparse.Namespace(**base)


def send_args(**kw):
    base = dict(to="bob@x.com", cc=None, bcc=None, subject="Hi", body="Line one\n\nLine two", body_file=None,
                from_addr=None, attach=None, reply_message_id=None, thread_id=None)
    base.update(kw)
    return argparse.Namespace(**base)


class GraphTests(unittest.TestCase):
    def setUp(self):
        self._token, self._transport = mb.graph_access_token, mb.GRAPH_TRANSPORT
        mb.graph_access_token = lambda account: "tok"

    def tearDown(self):
        mb.graph_access_token, mb.GRAPH_TRANSPORT = self._token, self._transport

    def use(self, routes):
        fake = FakeGraph(routes)
        mb.GRAPH_TRANSPORT = fake
        return fake

    def test_plain_listing_uses_filter_and_order(self):
        fake = self.use({("GET", "/me/messages"): (200, {"value": [item("a", "c1", "2026-12-01T10:00:00Z", read=False)]})})
        out = mb.graph_search(ACCOUNT, search_args(since="2026-11-01", unread=True))
        q = fake.calls[0]["query"]
        self.assertEqual(q["$filter"], "receivedDateTime ge 2026-11-01T00:00:00Z and isRead eq false")
        self.assertEqual(q["$orderby"], "receivedDateTime desc")
        self.assertNotIn("$search", q)
        self.assertEqual(fake.calls[0]["headers"]["Prefer"], 'IdType="ImmutableId"')
        self.assertEqual(out[0]["provider"], "microsoft")
        self.assertEqual(out[0]["from"], "Ann <ann@x.com>")
        self.assertEqual(out[0]["thread_id"], "c1")
        self.assertEqual(out[0]["labels"], ["UNREAD"])
        self.assertEqual(out[0]["date_iso"], "2026-12-01T10:00:00+00:00")

    def test_results_say_which_folder_and_whether_sent(self):
        mine = {**item("a", "c1", "2026-12-01T10:00:00Z"), "parentFolderId": "F-sent"}
        theirs = {**item("b", "c1", "2026-12-01T09:00:00Z"), "parentFolderId": "F-inbox"}
        self.use({("GET", "/me/messages"): (200, {"value": [mine, theirs]}),
                  ("GET", "/me/mailFolders/sentitems"): (200, {"id": "F-sent"})})
        out = mb.graph_search(ACCOUNT, search_args())
        self.assertEqual([(m["folder_id"], m["is_sent"]) for m in out], [("F-sent", True), ("F-inbox", False)])

    def test_is_sent_falls_back_to_sender_address_when_folder_lookup_fails(self):
        mine = {**item("a", "c1", "2026-12-01T10:00:00Z"),
                "from": {"emailAddress": {"name": "Me", "address": "ME@contoso.com"}}}
        self.use({("GET", "/me/messages"): (200, {"value": [mine, item("b", "c1", "2026-12-01T09:00:00Z")]})})
        out = mb.graph_search(ACCOUNT, search_args())  # no sentitems route: Graph answers 404
        self.assertEqual([m["is_sent"] for m in out], [True, False])

    def test_text_filters_use_kql_search_and_client_side_unread(self):
        fake = self.use({("GET", "/me/messages"): (200, {"value": [
            item("a", "c1", "2026-12-01T10:00:00Z", read=True),
            item("b", "c2", "2026-12-02T10:00:00Z", read=False),
        ]})})
        out = mb.graph_search(ACCOUNT, search_args(sender="ann@x.com", subject="Q4 plan", recipient=["me@contoso.com"],
                                                   since="2026-11-01", unread=True))
        q = fake.calls[0]["query"]
        self.assertEqual(
            q["$search"],
            '"from:ann@x.com AND subject:\\"Q4 plan\\" AND (recipients:me@contoso.com) AND received>=2026-11-01"',
        )
        self.assertNotIn("$orderby", q)
        self.assertEqual([m["message_id"] for m in out], ["b"])

    def test_until_bounds_both_search_and_plain_listing(self):
        kql = mb.graph_query_params(search_args(query="invoice", since="2026-01-01", until="2026-01-04"), 50)
        self.assertEqual(kql["$search"], '"invoice AND received>=2026-01-01 AND received<2026-01-04"')
        plain = mb.graph_query_params(search_args(since="2026-01-01", until="2026-01-04"), 50)
        self.assertEqual(plain["$filter"],
                         "receivedDateTime ge 2026-01-01T00:00:00Z and receivedDateTime lt 2026-01-04T00:00:00Z")
        with self.assertRaises(mb.BridgeError):
            mb.graph_query_params(search_args(until="soon"), 50)

    def test_until_for_gmail_and_imap(self):
        self.assertIn("before:2026/01/04", mb.build_gmail_query(search_args(until="2026-01-04")))
        self.assertEqual(mb.imap_criteria(search_args(until="2026-01-04"))[-2:], ["BEFORE", "04-Jan-2026"])

    def test_search_warns_when_graph_stops_at_its_cap(self):
        args = search_args(query="invoice", limit=1000)
        self.assertIsNone(mb.graph_search_cap_warning(ACCOUNT, args, 100))
        self.assertIsNone(mb.graph_search_cap_warning(ACCOUNT, search_args(limit=1000), 275))  # plain listing pages fully
        self.assertIsNone(mb.graph_search_cap_warning(ACCOUNT, search_args(query="x", limit=275), 275))  # limit reached
        warning = mb.graph_search_cap_warning(ACCOUNT, args, 275)
        self.assertIn("--until", warning["warning"])

    def test_paging_follows_next_link_until_limit(self):
        next_url = mb.GRAPH_BASE + "/me/messages?$skiptoken=page2"
        pages = iter([
            (200, {"value": [item("a", "c1", "2026-12-02T10:00:00Z")], "@odata.nextLink": next_url}),
            (200, {"value": [item("b", "c2", "2026-12-01T10:00:00Z")], "@odata.nextLink": next_url}),
        ])
        fake = self.use({("GET", "/me/messages"): lambda call: next(pages)})
        out = mb.graph_search(ACCOUNT, search_args(limit=2))
        self.assertEqual([m["message_id"] for m in out], ["a", "b"])
        self.assertEqual(len([c for c in fake.calls if c["path"].endswith("/me/messages")]), 2)
        self.assertEqual(fake.calls[1]["query"], {"$skiptoken": "page2"})

    def test_recent_groups_by_conversation(self):
        self.use({("GET", "/me/messages"): (200, {"value": [
            item("a", "c1", "2026-12-03T10:00:00Z", subject="RE: Plan"),
            item("b", "c2", "2026-12-02T10:00:00Z"),
            item("c", "c1", "2026-12-01T10:00:00Z", subject="Plan"),
        ]})})
        threads = mb.graph_recent_threads(ACCOUNT, search_args(limit=5))
        self.assertEqual([t["thread_id"] for t in threads], ["c1", "c2"])
        self.assertEqual(threads[0]["message_count"], 2)
        self.assertFalse(threads[0]["approximate_thread"])
        self.assertEqual([m["message_id"] for m in threads[0]["context"]], ["c", "a"])

    def test_read_parses_mime_and_saves_attachments(self):
        mime = EmailMessage()
        mime["From"], mime["To"], mime["Subject"] = "Ann <ann@x.com>", "me@contoso.com", "Hello"
        mime["Message-ID"] = "<a@x.com>"
        mime.set_content("The body text.")
        mime.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="../quote.pdf")
        self.use({
            ("GET", "/me/messages/a%2Fb%3D"): (200, item("a/b=", "c1", "2026-12-01T10:00:00Z")),
            ("GET", "/me/messages/a%2Fb%3D/$value"): (200, mime.as_bytes()),
        })
        with tempfile.TemporaryDirectory() as tmp:
            out = mb.graph_read(ACCOUNT, "a/b=", save_dir=tmp)
            self.assertEqual(out["body"], "The body text.")
            self.assertEqual(out["message_id_header"], "<a/b=@x.com>")
            self.assertEqual(len(out["attachments"]), 1)
            self.assertEqual(Path(out["attachments"][0]["path"]).name, "quote.pdf")
            self.assertTrue(Path(out["attachments"][0]["path"]).is_relative_to(tmp))

    def test_create_draft_posts_base64_mime_with_reply_headers(self):
        fake = self.use({
            ("GET", "/me/messages/orig"): (200, {"internetMessageId": "<orig@x.com>", "internetMessageHeaders": [
                {"name": "References", "value": "<root@x.com>"}]}),
            ("POST", "/me/messages"): (201, {"id": "draft1", "conversationId": "c9", "webLink": "https://outlook/x"}),
        })
        out = mb.graph_create_draft(ACCOUNT, send_args(reply_message_id="orig"))
        post = [c for c in fake.calls if c["method"] == "POST"][0]
        self.assertEqual(post["headers"]["Content-Type"], "text/plain")
        msg = email.message_from_bytes(base64.b64decode(post["data"]))
        self.assertEqual(msg["From"], "me@contoso.com")
        self.assertEqual(msg["In-Reply-To"], "<orig@x.com>")
        self.assertEqual(msg["References"], "<root@x.com> <orig@x.com>")
        self.assertEqual(out["draft_id"], "draft1")
        self.assertEqual(out["provider"], "microsoft")

    def test_send_posts_to_sendmail_once_even_when_throttled(self):
        fake = self.use({("POST", "/me/sendMail"): (429, {"error": {"code": "TooManyRequests", "message": "slow"}})})
        with self.assertRaises(mb.BridgeError) as ctx:
            mb.graph_send(ACCOUNT, send_args())
        self.assertIn("TooManyRequests", str(ctx.exception))
        self.assertEqual(len([c for c in fake.calls if c["path"].endswith("/me/sendMail")]), 1)

    def test_send_success(self):
        fake = self.use({("POST", "/me/sendMail"): (202, b"")})
        out = mb.graph_send(ACCOUNT, send_args(cc="c@x.com"))
        msg = email.message_from_bytes(base64.b64decode(fake.calls[0]["data"]))
        self.assertEqual(msg["Cc"], "c@x.com")
        self.assertEqual(out["to"], "bob@x.com")

    def test_reads_retry_on_throttle(self):
        responses = iter([(429, {"error": {"code": "TooManyRequests"}}), (200, {"value": []})])
        mb_time_sleep = __import__("time").sleep
        __import__("time").sleep = lambda s: None
        try:
            fake = self.use({("GET", "/me/messages"): lambda call: next(responses)})
            self.assertEqual(mb.graph_search(ACCOUNT, search_args()), [])
            self.assertEqual(len(fake.calls), 2)
        finally:
            __import__("time").sleep = mb_time_sleep

    def test_provider_status_and_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            account = {**ACCOUNT, "token_path": str(Path(tmp) / "t.json")}
            self.assertFalse(mb.provider_status(account)["ready"])
            Path(tmp, "t.json").write_text("{}")
            status = mb.provider_status(account)
            self.assertTrue(status["ready"])
            self.assertEqual(status["client_id"], mb.GRAPH_DEFAULT_CLIENT_ID)

    def test_missing_signin_names_setup_command(self):
        mb.graph_access_token = self._token
        try:
            import msal  # noqa: F401
        except ImportError:
            self.skipTest("msal not installed")
        with tempfile.TemporaryDirectory() as tmp:
            account = {**ACCOUNT, "token_path": str(Path(tmp) / "none.json")}
            with self.assertRaises(mb.BridgeError) as ctx:
                mb.graph_access_token(account)
            self.assertIn("setup-microsoft --account outlook", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
