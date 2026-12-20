"""Comprehensive unittest/pytest suite for hermes-ics-calendar (Windows TZIDs, DST, RRULE, SSRF, secrets)."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import types
import unittest
import urllib.request
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

from ics_calendar.engine import collect_events, compute_free_slots, find_conflicts
from ics_calendar.feeds import FeedStore, LoadedFeed
from ics_calendar.plugin import ICSCalendarPlugin, register
from ics_calendar.security import (
    FeedSpec,
    UnsafeFeedURLError,
    _SafeRedirectHandler,
    normalize_feed_url,
    parse_local_file_specs,
    parse_secret_feeds,
    redact_error_text,
    sanitize_event_text,
    validate_feed_url_dns,
)
from ics_calendar.tz import normalize_tzid, resolve_zone

# Golden nasty Exchange/Outlook ICS fixture covering:
# - Windows TZID ("GMT Standard Time", "W. Europe Standard Time", "Eastern Standard Time")
# - Weekly RRULE crossing Europe/London spring-forward DST (2026-03-29)
# - EXDATE cancellation
# - RECURRENCE-ID moved instance + RECURRENCE-ID cancelled instance
# - RDATE explicit extra occurrence
# - STATUS:CANCELLED event (must be excluded)
# - TRANSP:TRANSPARENT all-day birthday (must NOT block free slots)
# - OPAQUE all-day Out of Office (MUST block free slots)
# - Folded lines + RFC 5545 escaped commas/newlines
# - Control characters in title/description (untrusted input hygiene)
OUTLOOK_NASTY_ICS = b"""BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Test Outlook Fixture//EN\r
BEGIN:VTIMEZONE\r
TZID:GMT Standard Time\r
BEGIN:STANDARD\r
DTSTART:16010101T020000\r
TZOFFSETFROM:+0100\r
TZOFFSETTO:+0000\r
RRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=10\r
END:STANDARD\r
BEGIN:DAYLIGHT\r
DTSTART:16010101T010000\r
TZOFFSETFROM:+0000\r
TZOFFSETTO:+0100\r
RRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=3\r
END:DAYLIGHT\r
END:VTIMEZONE\r
BEGIN:VEVENT\r
UID:weekly-standup@test\r
DTSTART;TZID="GMT Standard Time":20260323T100000\r
DTEND;TZID="GMT Standard Time":20260323T103000\r
RRULE:FREQ=WEEKLY;COUNT=5\r
EXDATE;TZID="GMT Standard Time":20260406T100000\r
RDATE;TZID="GMT Standard Time":20260408T100000\r
SUMMARY:Weekly Standup\x00\x07\r
LOCATION:Room A\\, Floor 2\r
DESCRIPTION:Agenda\x01 line 1\\n\r
 line 2\r
STATUS:CONFIRMED\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:weekly-standup@test\r
RECURRENCE-ID;TZID="GMT Standard Time":20260330T100000\r
DTSTART;TZID="GMT Standard Time":20260330T140000\r
DTEND;TZID="GMT Standard Time":20260330T144500\r
SUMMARY:Weekly Standup (Moved)\r
STATUS:CONFIRMED\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:weekly-standup@test\r
RECURRENCE-ID;TZID="GMT Standard Time":20260420T100000\r
DTSTART;TZID="GMT Standard Time":20260420T100000\r
DTEND;TZID="GMT Standard Time":20260420T103000\r
SUMMARY:Weekly Standup (Cancelled Instance)\r
STATUS:CANCELLED\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:cancelled-call@test\r
DTSTART;TZID=W. Europe Standard Time:20260323T110000\r
DTEND;TZID=W. Europe Standard Time:20260323T120000\r
SUMMARY:Cancelled Sync\r
STATUS:CANCELLED\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:birthday-free@test\r
DTSTART;VALUE=DATE:20260324\r
DTEND;VALUE=DATE:20260325\r
SUMMARY:Alex Birthday\r
TRANSP:TRANSPARENT\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:ooo-busy@test\r
DTSTART;VALUE=DATE:20260325\r
DTEND;VALUE=DATE:20260326\r
SUMMARY:Out of Office\r
TRANSP:OPAQUE\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:monthly-review@test\r
DTSTART;TZID=Europe/Dublin:20260303T150000\r
DURATION:PT45M\r
RRULE:FREQ=MONTHLY;BYDAY=1TU;COUNT=3\r
SUMMARY:First Tuesday Review\r
STATUS:CONFIRMED\r
END:VEVENT\r
END:VCALENDAR\r
"""

SECOND_FEED_ICS = b"""BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//Personal Calendar//EN\r
BEGIN:VEVENT\r
UID:dentist@personal\r
DTSTART;TZID=Eastern Standard Time:20260323T100000\r
DTEND;TZID=Eastern Standard Time:20260323T110000\r
SUMMARY:Dentist Appointment\r
STATUS:CONFIRMED\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:gym@personal\r
DTSTART;TZID=Europe/Dublin:20260323T070000\r
DTEND;TZID=Europe/Dublin:20260323T080000\r
RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20260328T235959Z\r
SUMMARY:Morning Gym\r
STATUS:CONFIRMED\r
END:VEVENT\r
END:VCALENDAR\r
"""


class TestICSCalendar(unittest.TestCase):
    def test_windows_tzid_normalization_and_dst_transitions(self):
        self.assertEqual(normalize_tzid("GMT Standard Time"), "Europe/London")
        self.assertEqual(normalize_tzid('"W. Europe Standard Time"'), "Europe/Berlin")
        self.assertEqual(normalize_tzid("Eastern Standard Time"), "America/New_York")
        self.assertEqual(normalize_tzid("/mozilla.org/20050126_1/Europe/Dublin"), "Europe/Dublin")

        dublin = resolve_zone("Europe/Dublin")
        london = resolve_zone("GMT Standard Time")
        ny = resolve_zone("Eastern Standard Time")
        self.assertEqual(str(dublin), "Europe/Dublin")
        self.assertEqual(str(london), "Europe/London")
        self.assertEqual(str(ny), "America/New_York")

        def _off(dt: datetime) -> float:
            off = dt.utcoffset()
            assert off is not None
            return off.total_seconds()

        # EU spring-forward (29 Mar 2026) and fall-back (25 Oct 2026)
        self.assertEqual(_off(datetime(2026, 3, 23, 10, 0, tzinfo=dublin)), 0)
        self.assertEqual(_off(datetime(2026, 3, 30, 10, 0, tzinfo=dublin)), 3600)
        self.assertEqual(_off(datetime(2026, 10, 24, 10, 0, tzinfo=dublin)), 3600)
        self.assertEqual(_off(datetime(2026, 10, 26, 10, 0, tzinfo=dublin)), 0)
        # US spring-forward (8 Mar 2026)
        self.assertEqual(_off(datetime(2026, 1, 15, 10, 0, tzinfo=ny)), -5 * 3600)
        self.assertEqual(_off(datetime(2026, 3, 23, 10, 0, tzinfo=ny)), -4 * 3600)

    def test_outlook_recurrence_dst_exdate_rdate_overrides_and_allday(self):
        tz = resolve_zone("Europe/Dublin")
        feed = LoadedFeed(alias="work", status="ok", data=OUTLOOK_NASTY_ICS)
        start = datetime(2026, 3, 23, 0, 0, tzinfo=tz)
        end = datetime(2026, 4, 25, 0, 0, tzinfo=tz)

        events, statuses, partial = collect_events([feed], start, end, tz)
        self.assertFalse(partial)
        self.assertEqual(statuses[0]["status"], "ok")

        summaries = [e.summary for e in events]
        self.assertNotIn("Cancelled Sync", summaries)
        self.assertNotIn("Weekly Standup (Cancelled Instance)", summaries)

        # Series COUNT=5: 23 Mar, 30 Mar (moved), 6 Apr (EXDATE), 13 Apr, 20 Apr (cancelled override) + 8 Apr (RDATE)
        standups = [e for e in events if e.uid == "weekly-standup@test"]
        self.assertEqual(len(standups), 4)

        self.assertEqual(standups[0].summary, "Weekly Standup")
        self.assertEqual(standups[0].location, "Room A, Floor 2")
        self.assertEqual(standups[0].description, "Agenda line 1\nline 2")
        self.assertEqual(standups[0].start, datetime(2026, 3, 23, 10, 0, tzinfo=tz))

        self.assertEqual(standups[1].summary, "Weekly Standup (Moved)")
        self.assertEqual(standups[1].start, datetime(2026, 3, 30, 14, 0, tzinfo=tz))
        self.assertEqual(standups[1].end, datetime(2026, 3, 30, 14, 45, tzinfo=tz))

        # Explicit RDATE on 8 Apr
        self.assertEqual(standups[2].start, datetime(2026, 4, 8, 10, 0, tzinfo=tz))
        # Post-DST 13 Apr keeps 10:00 local wall time
        self.assertEqual(standups[3].start, datetime(2026, 4, 13, 10, 0, tzinfo=tz))

        # Monthly ordinal BYDAY=1TU (7 Apr 2026, 15:00-15:45 IST)
        monthly = [e for e in events if e.uid == "monthly-review@test"]
        self.assertEqual(len(monthly), 1)
        self.assertEqual(monthly[0].start, datetime(2026, 4, 7, 15, 0, tzinfo=tz))
        self.assertEqual(monthly[0].end, datetime(2026, 4, 7, 15, 45, tzinfo=tz))

        birthday = next(e for e in events if e.uid == "birthday-free@test")
        ooo = next(e for e in events if e.uid == "ooo-busy@test")
        self.assertTrue(birthday.all_day and not birthday.busy)
        self.assertTrue(ooo.all_day and ooo.busy)

    def test_weekly_byday_until_and_multifeed_free_slots_with_buffers(self):
        tz = resolve_zone("Europe/Dublin")
        feeds = [
            LoadedFeed(alias="work", status="ok", data=OUTLOOK_NASTY_ICS),
            LoadedFeed(alias="personal", status="ok", data=SECOND_FEED_ICS),
        ]
        start = datetime(2026, 3, 23, 0, 0, tzinfo=tz)
        end = datetime(2026, 3, 29, 0, 0, tzinfo=tz)
        events, _, partial = collect_events(feeds, start, end, tz)
        self.assertFalse(partial)

        # Weekly BYDAY=MO,WE,FR with UNTIL=20260328 -> Mon 23, Wed 25, Fri 27
        gym = [e for e in events if e.uid == "gym@personal"]
        self.assertEqual([e.start.date().isoformat() for e in gym], ["2026-03-23", "2026-03-25", "2026-03-27"])

        slots = compute_free_slots(
            events,
            datetime(2026, 3, 23, 0, 0, tzinfo=tz),
            datetime(2026, 3, 26, 0, 0, tzinfo=tz),
            tz,
            duration_minutes=60,
            work_start=time(9, 0),
            work_end=time(18, 0),
            working_days={0, 1, 2, 3, 4},
            buffer_minutes=15,
        )
        got = [(s["start"], s["end"], s["duration_minutes"]) for s in slots]
        self.assertEqual(
            got,
            [
                ("2026-03-23T10:45:00+00:00", "2026-03-23T13:45:00+00:00", 180),
                ("2026-03-23T15:15:00+00:00", "2026-03-23T18:00:00+00:00", 165),
                ("2026-03-24T09:00:00+00:00", "2026-03-24T18:00:00+00:00", 540),
            ],
        )

        hits = find_conflicts(
            events,
            datetime(2026, 3, 23, 10, 35, tzinfo=tz),
            datetime(2026, 3, 23, 11, 0, tzinfo=tz),
            buffer_minutes=15,
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].uid, "weekly-standup@test")

    def test_ssrf_url_and_redirect_security(self):
        self.assertEqual(normalize_feed_url("webcal://example.com/cal.ics"), "https://example.com/cal.ics")
        self.assertEqual(normalize_feed_url("https://example.com/secret/cal.ics"), "https://example.com/secret/cal.ics")

        for bad in (
            "http://example.com/cal.ics",
            "file:///etc/passwd",
            "https://localhost/cal.ics",
            "https://127.0.0.1/cal.ics",
            "https://[::1]/cal.ics",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.1/internal.ics",
            "https://192.168.1.5/cal.ics",
            "https://printer.local/cal.ics",
            "https://user:pass@example.com/cal.ics",
        ):
            with self.assertRaises(UnsafeFeedURLError, msg=f"Should have blocked {bad}"):
                normalize_feed_url(bad)

        # Redirect handler blocks HTTP downgrade and private IP redirect hops
        handler = _SafeRedirectHandler(max_redirects=2)
        req = urllib.request.Request("https://example.com/cal.ics")
        with self.assertRaises(UnsafeFeedURLError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://example.com/cal.ics")
        handler2 = _SafeRedirectHandler(max_redirects=2)
        with self.assertRaises(UnsafeFeedURLError):
            handler2.redirect_request(req, None, 302, "Found", {}, "https://127.0.0.1/cal.ics")

    def test_dns_ssrf_blocks_private_resolution(self):
        fake = lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]
        with patch.object(socket, "getaddrinfo", fake):
            with self.assertRaises(UnsafeFeedURLError):
                validate_feed_url_dns("https://evil.example.com/cal.ics")

    def test_malformed_ics_fails_closed(self):
        tz = resolve_zone("UTC")
        bad_feed = LoadedFeed(alias="corrupt", status="ok", data=b"not an ics file at all")
        events, statuses, partial = collect_events(
            [bad_feed],
            datetime(2026, 3, 23, 0, 0, tzinfo=tz),
            datetime(2026, 3, 24, 0, 0, tzinfo=tz),
            tz,
        )
        self.assertEqual(events, [])
        self.assertTrue(partial)
        self.assertEqual(statuses[0]["status"], "error")

    def test_long_running_unbounded_rrule_fast_forward_and_multiday_overlap(self):
        tz = resolve_zone("Europe/Dublin")
        long_ics = b"""BEGIN:VCALENDAR\r
VERSION:2.0\r
BEGIN:VEVENT\r
UID:daily-1970@test\r
DTSTART;TZID=Europe/Dublin:19700101T090000\r
DTEND;TZID=Europe/Dublin:19700101T093000\r
RRULE:FREQ=DAILY;INTERVAL=2\r
SUMMARY:Every Other Day Since 1970\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:weekly-1970@test\r
DTSTART;TZID=Europe/Dublin:19700105T110000\r
DTEND;TZID=Europe/Dublin:19700105T113000\r
RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO\r
SUMMARY:Biweekly Since 1970\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:conf-overlap@test\r
DTSTART;VALUE=DATE:20261214\r
DTEND;VALUE=DATE:20261218\r
SUMMARY:Multi-Day Conference\r
TRANSP:OPAQUE\r
END:VEVENT\r
END:VCALENDAR\r
"""
        feed = LoadedFeed(alias="long", status="ok", data=long_ics)
        start = datetime(2026, 12, 14, 0, 0, tzinfo=tz)
        end = datetime(2026, 12, 20, 0, 0, tzinfo=tz)
        events, _, partial = collect_events([feed], start, end, tz)
        self.assertFalse(partial)

        # 1970-01-01 to 2026-12-14 is 20801 days (odd), so INTERVAL=2 hits even offsets: 15, 17, 19 Dec
        daily = [e.start.date().isoformat() for e in events if e.uid == "daily-1970@test"]
        self.assertEqual(daily, ["2026-12-15", "2026-12-17", "2026-12-19"])

        # 1970-01-05 (Mon) to 2026-12-14 (Mon) is 2971 weeks (odd), so biweekly hits 1970 + 2972w -> 21 Dec (0 in 14..20),
        # and checking 20..23 Dec finds 21 Dec!
        events2, _, _ = collect_events(
            [feed],
            datetime(2026, 12, 20, 0, 0, tzinfo=tz),
            datetime(2026, 12, 23, 0, 0, tzinfo=tz),
            tz,
        )
        weekly = [e.start.date().isoformat() for e in events2 if e.uid == "weekly-1970@test"]
        self.assertEqual(weekly, ["2026-12-21"])

        # Multi-day conference overlapping a narrower single-day window still appears
        mid, _, _ = collect_events(
            [feed],
            datetime(2026, 12, 16, 0, 0, tzinfo=tz),
            datetime(2026, 12, 17, 0, 0, tzinfo=tz),
            tz,
        )
        self.assertTrue(any(e.uid == "conf-overlap@test" for e in mid))

    def test_feed_store_etag_cache_and_secret_url_never_on_disk_or_errors(self):
        secret_url = "https://example.com/private/super-secret-token-xyz123/calendar.ics?token=abc999"
        calls: list[dict] = []

        def fake_fetcher(url, *, etag=None, last_modified=None, timeout=12.0, max_bytes=10_000_000):
            calls.append({"etag": etag, "last_modified": last_modified})
            if len(calls) == 1:
                return 200, OUTLOOK_NASTY_ICS, {"etag": '"v1"', "last-modified": "Mon, 23 Mar 2026 09:00:00 GMT"}
            if len(calls) == 2:
                self.assertEqual(etag, '"v1"')
                return 304, None, {}
            raise RuntimeError(f"Connection reset for {url}")

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            store = FeedStore(tmp_path / "cache", ttl_seconds=60, fetcher=fake_fetcher)
            spec = FeedSpec(alias="work", kind="https", target=secret_url)

            r1 = store.load_one(spec, now=1000.0)
            self.assertEqual(r1.status, "ok")
            r_hit = store.load_one(spec, now=1030.0)
            self.assertEqual(r_hit.status, "cached")
            self.assertEqual(len(calls), 1)
            r2 = store.load_one(spec, now=1100.0)
            self.assertEqual(r2.status, "cached")
            self.assertEqual(len(calls), 2)
            r3 = store.load_one(spec, now=1200.0)
            self.assertEqual(r3.status, "stale")
            self.assertNotIn("super-secret-token-xyz123", r3.error or "")
            self.assertNotIn("abc999", r3.error or "")

            for p in (tmp_path / "cache").rglob("*"):
                self.assertNotIn("super-secret-token", p.name)
                if p.is_file():
                    content = p.read_bytes()
                    self.assertNotIn(b"super-secret-token", content)
                    self.assertNotIn(b"abc999", content)

    def test_secret_parsing_and_local_files_windows_drive(self):
        specs = parse_secret_feeds("work=https://example.com/a.ics\npersonal=webcal://example.com/b.ics\n")
        self.assertEqual([(s.alias, s.kind) for s in specs], [("work", "https"), ("personal", "https")])

        json_specs = parse_secret_feeds('{"family": "https://example.com/f.ics"}')
        self.assertEqual(len(json_specs), 1)
        self.assertEqual(json_specs[0].alias, "family")

        local = parse_local_file_specs([r"C:\Users\demo\cal.ics", "club=/tmp/club.ics"])
        self.assertEqual(local[0].target, r"C:\Users\demo\cal.ics")
        self.assertEqual(local[1].alias, "club")
        self.assertEqual(local[1].target, "/tmp/club.ics")

    def test_plugin_tools_end_to_end_fail_closed_privacy_and_conflicts(self):
        secret_url = "https://example.com/super-secret-broken-feed-987654.ics"
        fake_agent = types.ModuleType("agent")
        fake_scope = types.ModuleType("agent.secret_scope")
        setattr(
            fake_scope,
            "get_secret",
            lambda name, default=None: f"broken={secret_url}" if name == "ICS_CALENDAR_FEEDS" else default,
        )

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ics_file = tmp_path / "work.ics"
            ics_file.write_bytes(OUTLOOK_NASTY_ICS)

            class _FakeState:
                def __init__(self, d: Path):
                    self.data_dir = d

            class _FakeCtx:
                def __init__(self, d: Path):
                    self.state = _FakeState(d)
                    self.tools: dict[str, dict] = {}
                    self._cfg = {
                        "local_files": [f"work={ics_file}"],
                        "default_timezone": "Europe/Dublin",
                        "working_hours_start": "09:00",
                        "working_hours_end": "18:00",
                        "working_days": "mon,tue,wed,thu,fri",
                        "buffer_minutes": 0,
                        "privacy_mode": False,
                        "cache_ttl_seconds": 0,
                    }

                def get_config(self, key: str, default=None):
                    return self._cfg.get(key, default)

                def register_tool(self, **kwargs):
                    self.tools[kwargs["name"]] = kwargs

            with patch.dict(sys.modules, {"agent": fake_agent, "agent.secret_scope": fake_scope}):
                ctx = _FakeCtx(tmp_path / "data")
                register(ctx)
                self.assertEqual(
                    set(ctx.tools.keys()),
                    {"ics_agenda", "ics_next_event", "ics_free_slots", "ics_conflicts"},
                )

                def failing_fetcher(url, **kwargs):
                    raise RuntimeError(f"403 Forbidden for {url}")

                store = FeedStore(tmp_path / "data" / "cache", ttl_seconds=0, fetcher=failing_fetcher)
                plugin = ICSCalendarPlugin(ctx, store=store)

                # 1. Free slots fail-closed + zero secret URL leak
                raw = plugin.handle_free_slots({"start": "2026-03-23", "end": "2026-03-23", "duration_minutes": 60})
                out = json.loads(raw)
                self.assertTrue(out["ok"] and out["partial"])
                self.assertIn("warning", out)
                self.assertNotIn("super-secret-broken-feed-987654", raw)

                # 2. Privacy mode strips titles/locations/descriptions
                priv_raw = plugin.handle_agenda(
                    {"start": "2026-03-23", "end": "2026-03-23", "feeds": ["work"], "privacy_mode": True}
                )
                priv = json.loads(priv_raw)
                self.assertTrue(priv["ok"] and not priv["partial"])
                self.assertEqual(priv["event_count"], 1)
                ev = priv["events"][0]
                self.assertNotIn("summary", ev)
                self.assertNotIn("location", ev)
                self.assertNotIn("description", ev)
                self.assertNotIn("Weekly Standup", priv_raw)

                # 3. Conflict tool with buffer
                conf_raw = plugin.handle_conflicts(
                    {
                        "start": "2026-03-23T10:35:00+00:00",
                        "end": "2026-03-23T11:00:00+00:00",
                        "buffer_minutes": 10,
                        "feeds": ["work"],
                    }
                )
                conf = json.loads(conf_raw)
                self.assertTrue(conf["ok"] and conf["has_conflict"] and not conf["partial"])
                self.assertEqual(len(conf["conflicts"]), 1)

                # 4. Next event tool (mocking utc_now to 2026-03-23 09:40 UTC)
                with patch("ics_calendar.plugin.utc_now", return_value=datetime(2026, 3, 23, 9, 40, tzinfo=resolve_zone("UTC"))):
                    nxt_raw = plugin.handle_next_event({"feeds": ["work"], "timezone": "Europe/Dublin"})
                nxt = json.loads(nxt_raw)
                self.assertTrue(nxt["ok"] and not nxt["in_progress"])
                self.assertEqual(nxt["minutes_until_start"], 20)
                self.assertEqual(nxt["next_event"]["summary"], "Weekly Standup")

                # 5. Redaction & control char helpers
                scrubbed = redact_error_text(f"Failed fetching {secret_url}", [secret_url])
                self.assertNotIn("987654", scrubbed)
                self.assertEqual(sanitize_event_text("Hello\x00World\x1b", max_chars=20), "HelloWorld")

    def test_configured_privacy_mode_is_binding_across_all_three_event_tools(self):
        secret_markers = ("SECRET_BOARD_TITLE", "SECRET_VAULT_ROOM", "SECRET_MERGER_NOTES", "secret-uid-42")
        sensitive_ics = (
            b"BEGIN:VCALENDAR\r\n"
            b"VERSION:2.0\r\n"
            b"BEGIN:VEVENT\r\n"
            b"UID:secret-uid-42@example.com\r\n"
            b"DTSTART:20260323T100000Z\r\n"
            b"DTEND:20260323T103000Z\r\n"
            b"SUMMARY:SECRET_BOARD_TITLE\r\n"
            b"LOCATION:SECRET_VAULT_ROOM\r\n"
            b"DESCRIPTION:SECRET_MERGER_NOTES\r\n"
            b"STATUS:CONFIRMED\r\n"
            b"END:VEVENT\r\n"
            b"END:VCALENDAR\r\n"
        )
        private_keys = {"feed", "start", "end", "all_day", "status", "busy"}

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ics_file = tmp_path / "work.ics"
            ics_file.write_bytes(sensitive_ics)

            class _FakeState:
                def __init__(self, d: Path):
                    self.data_dir = d

            class _FakeCtx:
                def __init__(self, d: Path, privacy_cfg):
                    self.state = _FakeState(d)
                    self._cfg = {
                        "local_files": [f"work={ics_file}"],
                        "default_timezone": "UTC",
                        "buffer_minutes": 0,
                        "privacy_mode": privacy_cfg,
                        "cache_ttl_seconds": 0,
                    }

                def get_config(self, key: str, default=None):
                    return self._cfg.get(key, default)

            def _run_all_three(cfg_val, call_override):
                ctx = _FakeCtx(tmp_path / "data", cfg_val)
                plugin = ICSCalendarPlugin(ctx, store=FeedStore(tmp_path / "data" / "cache", ttl_seconds=0))

                agenda_args = {
                    "start": "2026-03-23",
                    "end": "2026-03-23",
                    "feeds": ["work"],
                    "include_descriptions": True,
                }
                next_args = {"feeds": ["work"], "timezone": "UTC"}
                conf_args = {
                    "start": "2026-03-23T10:10:00+00:00",
                    "end": "2026-03-23T10:20:00+00:00",
                    "feeds": ["work"],
                }
                if call_override is not _UNSET:
                    agenda_args["privacy_mode"] = call_override
                    next_args["privacy_mode"] = call_override
                    conf_args["privacy_mode"] = call_override

                agenda_raw = plugin.handle_agenda(agenda_args)
                with patch(
                    "ics_calendar.plugin.utc_now",
                    return_value=datetime(2026, 3, 23, 9, 40, tzinfo=resolve_zone("UTC")),
                ):
                    next_raw = plugin.handle_next_event(next_args)
                conf_raw = plugin.handle_conflicts(conf_args)
                return (
                    (agenda_raw, json.loads(agenda_raw)["events"][0]),
                    (next_raw, json.loads(next_raw)["next_event"]),
                    (conf_raw, json.loads(conf_raw)["conflicts"][0]),
                )

            _UNSET = object()
            # (configured, call_arg, expected_private)
            matrix = [
                (True, _UNSET, True),
                (True, False, True),
                (True, "false", True),
                (True, 0, True),
                (True, True, True),
                ("true", False, True),
                ("invalid-value", False, True),  # invalid configured value fails closed
                (False, _UNSET, False),
                (False, False, False),
                (False, "false", False),
                ("false", _UNSET, False),
                ("false", "false", False),
                (False, True, True),
                (False, "true", True),
                ("false", True, True),
            ]
            for cfg_val, call_arg, expected_private in matrix:
                results = _run_all_three(cfg_val, call_arg)
                for raw, ev in results:
                    if expected_private:
                        self.assertEqual(set(ev.keys()), private_keys, f"cfg={cfg_val!r} call={call_arg!r}")
                        for marker in secret_markers:
                            self.assertNotIn(marker, raw, f"leaked {marker} for cfg={cfg_val!r} call={call_arg!r}")
                    else:
                        self.assertEqual(ev["summary"], "SECRET_BOARD_TITLE", f"cfg={cfg_val!r} call={call_arg!r}")
                        self.assertEqual(ev["location"], "SECRET_VAULT_ROOM")

            # Also verify string "false" on include_descriptions does not enable descriptions
            ctx_false = _FakeCtx(tmp_path / "data", False)
            plugin_false = ICSCalendarPlugin(ctx_false, store=FeedStore(tmp_path / "data" / "cache", ttl_seconds=0))
            out_desc = json.loads(
                plugin_false.handle_agenda(
                    {"start": "2026-03-23", "end": "2026-03-23", "feeds": ["work"], "include_descriptions": "false"}
                )
            )
            self.assertNotIn("description", out_desc["events"][0])

    def test_privacy_mode_config_exception_fails_closed_and_parse_errors_do_not_leak(self):
        sensitive_ics = (
            b"BEGIN:VCALENDAR\r\n"
            b"VERSION:2.0\r\n"
            b"BEGIN:VEVENT\r\n"
            b"UID:fail-closed-1@example.com\r\n"
            b"DTSTART:20260323T100000Z\r\n"
            b"DTEND:20260323T103000Z\r\n"
            b"SUMMARY:TOP_SECRET_DEAL\r\n"
            b"LOCATION:BOARDROOM_9\r\n"
            b"DESCRIPTION:CONFIDENTIAL_TERMS\r\n"
            b"END:VEVENT\r\n"
            b"END:VCALENDAR\r\n"
        )
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ics_file = tmp_path / "work.ics"
            ics_file.write_bytes(sensitive_ics)

            class _FailingPrivacyCtx:
                class _State:
                    def __init__(self, d: Path):
                        self.data_dir = d

                def __init__(self, d: Path):
                    self.state = self._State(d)

                def get_config(self, key: str, default=None):
                    if key == "privacy_mode":
                        raise RuntimeError("config backend unavailable")
                    if key == "local_files":
                        return [f"work={ics_file}"]
                    return default

            plugin = ICSCalendarPlugin(
                _FailingPrivacyCtx(tmp_path / "data"),
                store=FeedStore(tmp_path / "data" / "cache", ttl_seconds=0),
            )
            agenda_raw = plugin.handle_agenda(
                {"start": "2026-03-23", "end": "2026-03-23", "feeds": ["work"], "privacy_mode": False}
            )
            self.assertNotIn("TOP_SECRET_DEAL", agenda_raw)
            self.assertNotIn("BOARDROOM_9", agenda_raw)
            self.assertNotIn("CONFIDENTIAL_TERMS", agenda_raw)

            # Parse error must never echo raw parser exception text into feed_statuses on any tool
            def _exploding_parser(*args, **kwargs):
                raise ValueError("Malformed line near SUMMARY:TOP_SECRET_DEAL")

            with patch("ics_calendar.engine.expand_vcalendar", side_effect=_exploding_parser):
                outputs = [
                    plugin.handle_agenda({"start": "2026-03-23", "end": "2026-03-23", "feeds": ["work"]}),
                    plugin.handle_free_slots({"start": "2026-03-23", "end": "2026-03-23", "feeds": ["work"]}),
                    plugin.handle_conflicts(
                        {"start": "2026-03-23T10:00:00+00:00", "end": "2026-03-23T10:30:00+00:00", "feeds": ["work"]}
                    ),
                ]
                with patch(
                    "ics_calendar.plugin.utc_now",
                    return_value=datetime(2026, 3, 23, 9, 40, tzinfo=resolve_zone("UTC")),
                ):
                    outputs.append(plugin.handle_next_event({"feeds": ["work"]}))

            for raw in outputs:
                self.assertNotIn("TOP_SECRET_DEAL", raw)
                parsed = json.loads(raw)
                self.assertEqual(parsed["feed_statuses"][0]["error"], "Failed to parse ICS data")

    def test_whitespace_in_feed_url_rejected_without_echoing_secret_and_free_slots_window_buffer(self):
        # Whitespace or control characters in secret URL must be rejected cleanly with zero path leak
        for bad in (
            "https://example.com/secret-token-xyz/cal .ics",
            "https://example.com/secret-token-xyz/cal\n.ics",
            "https://example.com/secret-token-xyz/cal\t.ics",
        ):
            with self.assertRaises(UnsafeFeedURLError) as cm:
                normalize_feed_url(bad)
            self.assertNotIn("secret-token-xyz", str(cm.exception))

        # A timed meeting ending just BEFORE the requested free-slot window must still push its buffer inside
        boundary_ics = (
            b"BEGIN:VCALENDAR\r\n"
            b"VERSION:2.0\r\n"
            b"BEGIN:VEVENT\r\n"
            b"UID:edge-before@example.com\r\n"
            b"DTSTART:20260323T084500Z\r\n"
            b"DTEND:20260323T085500Z\r\n"
            b"SUMMARY:Early Sync\r\n"
            b"STATUS:CONFIRMED\r\n"
            b"END:VEVENT\r\n"
            b"BEGIN:VEVENT\r\n"
            b"UID:edge-after@example.com\r\n"
            b"DTSTART:20260323T100500Z\r\n"
            b"DTEND:20260323T103000Z\r\n"
            b"SUMMARY:Next Sync\r\n"
            b"STATUS:CONFIRMED\r\n"
            b"END:VEVENT\r\n"
            b"END:VCALENDAR\r\n"
        )
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ics_file = tmp_path / "work.ics"
            ics_file.write_bytes(boundary_ics)

            class _Ctx:
                class _State:
                    def __init__(self, d: Path):
                        self.data_dir = d

                def __init__(self, d: Path):
                    self.state = self._State(d)
                    self._cfg = {
                        "local_files": [f"work={ics_file}"],
                        "default_timezone": "UTC",
                        "working_hours_start": "09:00",
                        "working_hours_end": "10:00",
                        "working_days": "mon,tue,wed,thu,fri",
                        "buffer_minutes": 15,
                        "privacy_mode": False,
                        "cache_ttl_seconds": 0,
                    }

                def get_config(self, key: str, default=None):
                    return self._cfg.get(key, default)

            plugin = ICSCalendarPlugin(_Ctx(tmp_path / "data"), store=FeedStore(tmp_path / "data" / "cache", ttl_seconds=0))
            out = json.loads(
                plugin.handle_free_slots(
                    {
                        "start": "2026-03-23T09:00:00+00:00",
                        "end": "2026-03-23T10:00:00+00:00",
                        "duration_minutes": 30,
                        "feeds": ["work"],
                    }
                )
            )
            self.assertTrue(out["ok"] and not out["partial"])
            # 08:55 + 15m = 09:10; 10:05 - 15m = 09:50 -> single 40-minute free slot [09:10, 09:50]
            self.assertEqual(len(out["free_slots"]), 1)
            self.assertTrue(out["free_slots"][0]["start"].startswith("2026-03-23T09:10:00"))
            self.assertTrue(out["free_slots"][0]["end"].startswith("2026-03-23T09:50:00"))
            self.assertEqual(out["free_slots"][0]["duration_minutes"], 40)


if __name__ == "__main__":
    unittest.main()
