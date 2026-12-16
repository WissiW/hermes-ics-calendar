"""Deterministic RFC 5545 parsing, recurrence expansion, and availability calculations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo
from typing import Any

from .feeds import LoadedFeed
from .rfc5545 import expand_vcalendar
from .security import MAX_DESCRIPTION_CHARS, MAX_LOCATION_CHARS, MAX_TITLE_CHARS, sanitize_event_text

_WEEKDAY_MAP: dict[str, int] = {
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}


@dataclass(frozen=True)
class CalendarEvent:
    """One expanded event occurrence in a concrete timezone."""

    feed: str
    uid: str
    start: datetime
    end: datetime
    all_day: bool
    summary: str
    location: str
    description: str
    status: str  # CONFIRMED | TENTATIVE | CANCELLED
    busy: bool

    def to_dict(self, *, privacy_mode: bool = False, include_descriptions: bool = False) -> dict[str, Any]:
        base: dict[str, Any] = {
            "feed": self.feed,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "all_day": self.all_day,
            "status": self.status,
            "busy": self.busy,
        }
        if privacy_mode:
            return base
        base["summary"] = self.summary
        if self.location:
            base["location"] = self.location
        if include_descriptions and self.description:
            base["description"] = self.description
        return base


def expand_feed_events(
    feed: LoadedFeed,
    window_start: datetime,
    window_end: datetime,
    tz: tzinfo,
    *,
    treat_tentative_as_busy: bool = True,
) -> tuple[list[CalendarEvent], str | None]:
    """Parse and expand recurring events from one ``LoadedFeed`` inside ``[window_start, window_end)``."""
    if feed.data is None:
        return [], feed.error or "No data"
    try:
        occurrences = expand_vcalendar(feed.data, window_start, window_end, tz)
    except Exception as exc:
        return [], f"Failed to parse ICS data: {exc}"

    events: list[CalendarEvent] = []
    for occ in occurrences:
        if occ.status == "CANCELLED":
            continue
        if occ.transp == "TRANSPARENT" or occ.ms_busy == "FREE":
            is_busy = False
        elif occ.status == "TENTATIVE" or occ.ms_busy == "TENTATIVE":
            is_busy = treat_tentative_as_busy
        else:
            is_busy = True

        events.append(
            CalendarEvent(
                feed=feed.alias,
                uid=sanitize_event_text(occ.uid, max_chars=128),
                start=occ.start,
                end=occ.end,
                all_day=occ.all_day,
                summary=sanitize_event_text(occ.summary or "(No title)", max_chars=MAX_TITLE_CHARS),
                location=sanitize_event_text(occ.location, max_chars=MAX_LOCATION_CHARS),
                description=sanitize_event_text(occ.description, max_chars=MAX_DESCRIPTION_CHARS),
                status=occ.status or "CONFIRMED",
                busy=is_busy,
            )
        )

    events.sort(key=lambda e: (e.start, e.end, e.feed, e.summary))
    return events, None


def collect_events(
    loaded_feeds: list[LoadedFeed],
    window_start: datetime,
    window_end: datetime,
    tz: tzinfo,
    *,
    treat_tentative_as_busy: bool = True,
) -> tuple[list[CalendarEvent], list[dict[str, Any]], bool]:
    """Expand all feeds and return ``(events, feed_statuses, partial)``.

    ``partial`` is ``True`` whenever any feed failed to load, failed to parse, or
    fell back to a stale cached copy, so callers never mistake a dead feed for
    free time.
    """
    all_events: list[CalendarEvent] = []
    statuses: list[dict[str, Any]] = []
    partial = False

    for feed in loaded_feeds:
        if feed.status == "error":
            partial = True
            statuses.append({"feed": feed.alias, "status": "error", "error": feed.error or "Unknown error"})
            continue

        evs, parse_err = expand_feed_events(
            feed, window_start, window_end, tz, treat_tentative_as_busy=treat_tentative_as_busy
        )
        if parse_err is not None:
            partial = True
            statuses.append({"feed": feed.alias, "status": "error", "error": parse_err})
            continue

        if feed.status == "stale":
            partial = True
        entry: dict[str, Any] = {"feed": feed.alias, "status": feed.status, "event_count": len(evs)}
        if feed.error:
            entry["warning"] = feed.error
        statuses.append(entry)
        all_events.extend(evs)

    all_events.sort(key=lambda e: (e.start, e.end, e.feed, e.summary))
    return all_events, statuses, partial


def parse_working_days(spec: str | list[str] | None) -> set[int]:
    if not spec:
        return {0, 1, 2, 3, 4}
    tokens = spec.split(",") if isinstance(spec, str) else list(spec)
    days: set[int] = set()
    for tok in tokens:
        key = str(tok).strip().lower()
        if key in _WEEKDAY_MAP:
            days.add(_WEEKDAY_MAP[key])
    return days or {0, 1, 2, 3, 4}


def parse_hhmm(value: str) -> time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Expected HH:MM time, got {value!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid HH:MM time: {value!r}")
    return time(hour, minute)


def merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def compute_free_slots(
    events: list[CalendarEvent],
    window_start: datetime,
    window_end: datetime,
    tz: tzinfo,
    *,
    duration_minutes: int,
    work_start: time,
    work_end: time,
    working_days: set[int],
    buffer_minutes: int = 0,
    max_slots: int = 50,
) -> list[dict[str, Any]]:
    """Compute available slots across all busy events, clipped to DST-safe daily working hours."""
    if duration_minutes <= 0:
        raise ValueError("duration_minutes must be positive")
    if work_end <= work_start:
        raise ValueError("working_hours_end must be after working_hours_start")

    buf = timedelta(minutes=max(0, buffer_minutes))
    min_dur = timedelta(minutes=duration_minutes)

    busy_raw: list[tuple[datetime, datetime]] = []
    for ev in events:
        if not ev.busy:
            continue
        b_start = ev.start - buf if not ev.all_day else ev.start
        b_end = ev.end + buf if not ev.all_day else ev.end
        if b_end > window_start and b_start < window_end:
            busy_raw.append((max(b_start, window_start), min(b_end, window_end)))
    busy = merge_intervals(busy_raw)

    slots: list[dict[str, Any]] = []
    cur_date = window_start.astimezone(tz).date()
    end_date = window_end.astimezone(tz).date()

    while cur_date <= end_date and len(slots) < max_slots:
        if cur_date.weekday() in working_days:
            day_open = datetime.combine(cur_date, work_start, tzinfo=tz)
            day_close = datetime.combine(cur_date, work_end, tzinfo=tz)
            seg_start = max(day_open, window_start)
            seg_end = min(day_close, window_end)
            if seg_end > seg_start:
                cursor = seg_start
                for b_start, b_end in busy:
                    if b_end <= cursor:
                        continue
                    if b_start >= seg_end:
                        break
                    if b_start > cursor:
                        gap = b_start - cursor
                        if gap >= min_dur:
                            slots.append(
                                {
                                    "start": cursor.isoformat(),
                                    "end": b_start.isoformat(),
                                    "duration_minutes": int(gap.total_seconds() // 60),
                                }
                            )
                            if len(slots) >= max_slots:
                                break
                    if b_end > cursor:
                        cursor = b_end
                if len(slots) < max_slots and seg_end > cursor:
                    gap = seg_end - cursor
                    if gap >= min_dur:
                        slots.append(
                            {
                                "start": cursor.isoformat(),
                                "end": seg_end.isoformat(),
                                "duration_minutes": int(gap.total_seconds() // 60),
                            }
                        )
        cur_date += timedelta(days=1)

    return slots


def find_conflicts(
    events: list[CalendarEvent],
    proposed_start: datetime,
    proposed_end: datetime,
    *,
    buffer_minutes: int = 0,
) -> list[CalendarEvent]:
    """Return all busy events overlapping ``[proposed_start, proposed_end)`` (with optional buffer)."""
    buf = timedelta(minutes=max(0, buffer_minutes))
    hits: list[CalendarEvent] = []
    for ev in events:
        if not ev.busy:
            continue
        eff_start = ev.start - buf if not ev.all_day else ev.start
        eff_end = ev.end + buf if not ev.all_day else ev.end
        if eff_start < proposed_end and eff_end > proposed_start:
            hits.append(ev)
    return hits
