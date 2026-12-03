"""Calendar: provider-neutral command layer and the Microsoft Graph provider (fake transport)."""
import argparse
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mail_bridge as mb  # noqa: E402

ACCOUNT = {"id": "work", "provider": "microsoft", "email": "me@contoso.com"}


def graph_item(i, subject, start, end, all_day=False, cancelled=False, attendees=()):
    return {
        "id": i, "subject": subject, "isAllDay": all_day, "isCancelled": cancelled,
        "start": {"dateTime": start, "timeZone": "UTC"}, "end": {"dateTime": end, "timeZone": "UTC"},
        "location": {"displayName": "Room 4"}, "organizer": {"emailAddress": {"name": "Ann", "address": "ann@x.com"}},
        "attendees": [{"emailAddress": {"name": n, "address": a}, "status": {"response": "accepted"}} for n, a in attendees],
        "responseStatus": {"response": "organizer"}, "onlineMeeting": {"joinUrl": "https://teams/x"},
        "showAs": "busy", "webLink": "https://outlook/e", "bodyPreview": "Quarterly review", "originalStartTimeZone": "Pacific Standard Time",
    }


class FakeGraph:
    def __init__(self, response):
        self.response, self.calls = response, []

    def __call__(self, method, url, headers, data):
        parsed = urllib.parse.urlsplit(url)
        self.calls.append({"method": method, "path": parsed.path, "query": dict(urllib.parse.parse_qsl(parsed.query)),
                           "headers": headers, "body": json.loads(data) if data else None})
        status, body = self.response(self.calls[-1]) if callable(self.response) else self.response
        return status, {}, json.dumps(body).encode()


def list_args(**kw):
    base = dict(start="2026-12-07", days=7, query=None, attendee=None, include_cancelled=False, limit=200)
    base.update(kw)
    return argparse.Namespace(**base)


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            mock.patch.object(mb, "graph_access_token", lambda account: "tok"),
            mock.patch.dict(os.environ, {"GLOBAL_EMAIL_TZ": "America/Los_Angeles"}),
        ]
        for p in self.patches:
            p.start()
        self._transport = mb.GRAPH_TRANSPORT

    def tearDown(self):
        mb.GRAPH_TRANSPORT = self._transport
        for p in self.patches:
            p.stop()

    def use(self, response):
        fake = FakeGraph(response)
        mb.GRAPH_TRANSPORT = fake
        return fake

    def test_lists_window_in_utc_and_returns_local_times(self):
        fake = self.use((200, {"value": [
            graph_item("e1", "Review", "2026-12-08T17:00:00.0000000", "2026-12-08T18:00:00.0000000",
                       attendees=[("Bob", "bob@x.com")]),
            graph_item("e2", "Offsite", "2026-12-09T00:00:00.0000000", "2026-12-10T00:00:00.0000000", all_day=True),
        ]}))
        events = mb.graph_list_events(ACCOUNT, list_args())
        call = fake.calls[0]
        self.assertEqual(call["path"], "/v1.0/me/calendarView")
        self.assertEqual(call["query"]["startDateTime"], "2026-12-07T08:00:00Z")   # local midnight PST
        self.assertEqual(call["query"]["endDateTime"], "2026-12-14T08:00:00Z")
        self.assertIn('outlook.timezone="UTC"', call["headers"]["Prefer"])
        review, offsite = events
        self.assertEqual(review["start"], "2026-12-08T09:00-08:00")
        self.assertEqual(review["end"], "2026-12-08T10:00-08:00")
        self.assertEqual(review["organizer"], "Ann <ann@x.com>")
        self.assertEqual(review["attendees"], [{"email": "bob@x.com", "name": "Bob", "response": "accepted"}])
        self.assertEqual(review["online_meeting_url"], "https://teams/x")
        self.assertEqual((offsite["start"], offsite["all_day"]), ("2026-12-09", True))

    def test_follows_paging(self):
        nxt = mb.GRAPH_BASE + "/me/calendarView?$skiptoken=2"
        pages = iter([(200, {"value": [graph_item("a", "A", "2026-12-08T17:00:00", "2026-12-08T18:00:00")], "@odata.nextLink": nxt}),
                      (200, {"value": [graph_item("b", "B", "2026-12-09T17:00:00", "2026-12-09T18:00:00")]})])
        self.use(lambda call: next(pages))
        self.assertEqual([e["event_id"] for e in mb.graph_list_events(ACCOUNT, list_args())], ["a", "b"])

    def test_command_merges_accounts_filters_and_reports_skips(self):
        self.use((200, {"value": [
            graph_item("e1", "Review", "2026-12-08T17:00:00", "2026-12-08T18:00:00", attendees=[("Bob", "bob@x.com")]),
            graph_item("e2", "Lunch", "2026-12-08T20:00:00", "2026-12-08T21:00:00"),
            graph_item("e3", "Old", "2026-12-08T15:00:00", "2026-12-08T16:00:00", cancelled=True),
        ]}))
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "accounts.json"
            config.write_text(json.dumps({"accounts": [ACCOUNT, {"id": "gm", "provider": "gmail", "email": "g@x.com"}]}))
            out = io.StringIO()
            with redirect_stdout(out):
                mb.cmd_calendar(argparse.Namespace(config=str(config), account=None, **vars(list_args(attendee="bob"))))
        result = json.loads(out.getvalue())
        self.assertEqual([e["event_id"] for e in result["events"]], ["e1"])
        self.assertEqual(result["accounts_without_calendar"], ["gm"])
        self.assertTrue(result["ok"])

    def test_create_event_posts_utc_times_and_reports_invites(self):
        fake = self.use(lambda call: (201, {**graph_item("new", call["body"]["subject"], call["body"]["start"]["dateTime"],
                                                          call["body"]["end"]["dateTime"])}))
        args = argparse.Namespace(title="Call", start="2026-12-08T09:30", end=None, minutes=45, location="Zoom",
                                  description="Agenda", attendees="bob@x.com, cy@x.com", online=True)
        event = mb.graph_create_event(ACCOUNT, args)
        body = fake.calls[0]["body"]
        self.assertEqual(fake.calls[0]["path"], "/v1.0/me/events")
        self.assertEqual(body["start"], {"dateTime": "2026-12-08T17:30:00", "timeZone": "UTC"})
        self.assertEqual(body["end"], {"dateTime": "2026-12-08T18:15:00", "timeZone": "UTC"})
        self.assertEqual([a["emailAddress"]["address"] for a in body["attendees"]], ["bob@x.com", "cy@x.com"])
        self.assertTrue(body["isOnlineMeeting"])
        self.assertEqual(event["invitations_sent_to"], ["bob@x.com", "cy@x.com"])
        self.assertEqual(event["start"], "2026-12-08T09:30-08:00")

    def test_create_event_rejects_bad_times(self):
        self.use((201, {}))
        args = argparse.Namespace(title="x", start="2026-12-08T09:30", end="2026-12-08T09:00", minutes=None,
                                  location=None, description=None, attendees=None, online=False)
        with self.assertRaises(mb.BridgeError):
            mb.graph_create_event(ACCOUNT, args)
        args.start, args.end = "tomorrow", None
        with self.assertRaises(mb.BridgeError):
            mb.graph_create_event(ACCOUNT, args)

    def test_registry_is_the_only_switch(self):
        self.assertIn("microsoft", mb.CALENDAR_PROVIDERS)
        self.assertIsNone(mb.calendar_provider({"provider": "gmail"}))
        self.assertIsNone(mb.calendar_provider({**ACCOUNT, "calendar": False}))
        with mock.patch.dict(mb.CALENDAR_PROVIDERS, {"gmail": ("list", "create")}):
            self.assertEqual(mb.calendar_provider({"provider": "gmail"}), ("list", "create"))
        self.assertTrue(mb.provider_status(ACCOUNT)["calendar"])

    def test_scopes_include_calendar(self):
        self.assertIn("Calendars.ReadWrite", mb.GRAPH_SCOPES)


if __name__ == "__main__":
    unittest.main()
