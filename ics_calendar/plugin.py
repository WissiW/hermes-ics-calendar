"""Hermes Agent plugin controller and tool registration for ``ics-calendar``.

Uses only documented public Hermes plugin APIs:
- ``ctx.register_tool``, ``ctx.get_config``, ``ctx.state.data_dir``
- ``agent.secret_scope.get_secret`` (for ``ICS_CALENDAR_FEEDS``)
- ``agent.redact.redact_sensitive_text`` (for error scrubbing)
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .engine import (
    collect_events,
    compute_free_slots,
    find_conflicts,
    parse_hhmm,
    parse_working_days,
)
from .feeds import FeedStore
from .security import (
    FeedSpec,
    parse_local_file_specs,
    parse_secret_feeds,
    read_hermes_secret,
    redact_error_text,
)
from .tz import parse_iso_datetime, resolve_zone, utc_now

TOOLSET_NAME = "ics-calendar"
SECRET_ENV_NAME = "ICS_CALENDAR_FEEDS"


def _json_out(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _parse_bool(value: Any, *, default: bool = False, on_unknown: bool | None = None) -> bool:
    """Parse boolean config/tool values strictly without Python's truthy ``bool('false')`` trap."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off", ""):
            return False
    return default if on_unknown is None else on_unknown


class ICSCalendarPlugin:
    """Stateless per-call controller wired to Hermes's ``PluginContext``."""

    def __init__(self, ctx: Any, *, store: FeedStore | None = None) -> None:
        self.ctx = ctx
        self._injected_store = store

    def _cfg(self, key: str, default: Any = None) -> Any:
        try:
            val = self.ctx.get_config(key, default)
            return default if val is None else val
        except Exception:
            return default

    def _cache_dir(self) -> Path | None:
        try:
            data_dir = self.ctx.state.data_dir
            return Path(data_dir) / "cache"
        except Exception:
            return None

    def _all_feed_specs(self) -> list[FeedSpec]:
        secret_raw = read_hermes_secret(SECRET_ENV_NAME)
        remote = parse_secret_feeds(secret_raw)
        existing = {s.alias for s in remote}
        local = parse_local_file_specs(self._cfg("local_files", []), existing_aliases=existing)
        return remote + local

    def _store(self) -> FeedStore:
        if self._injected_store is not None:
            return self._injected_store
        ttl = int(self._cfg("cache_ttl_seconds", 300) or 0)
        return FeedStore(self._cache_dir(), ttl_seconds=ttl)

    def _resolve_tz(self, override: str | None) -> Any:
        fallback = str(self._cfg("default_timezone", "UTC") or "UTC")
        return resolve_zone(override or fallback, fallback="UTC")

    def _privacy(self, requested: Any) -> bool:
        """Resolve effective privacy mode monotonically.

        Configured ``privacy_mode: true`` is a strict floor across all event-returning
        tools and cannot be disabled by a tool call. Config read failures or invalid
        configured values fail closed to ``True``. Individual calls may still opt into
        extra privacy when configured ``privacy_mode`` is ``False``.
        """
        try:
            raw_cfg = self.ctx.get_config("privacy_mode", False)
        except Exception:
            return True
        configured = _parse_bool(raw_cfg, default=False, on_unknown=True)
        if configured:
            return True
        return _parse_bool(requested, default=False, on_unknown=True)

    def _no_feeds_error(self) -> str:
        return _json_out(
            {
                "ok": False,
                "error": (
                    "No ICS feeds configured. Set ICS_CALENDAR_FEEDS in Desktop "
                    "Settings -> Plugins -> ics-calendar (or `hermes plugins config ics-calendar`), "
                    "or add paths under local_files."
                ),
            }
        )

    def handle_agenda(self, args: dict[str, Any] | None = None, **kwargs: Any) -> str:
        params = args or {}
        specs = self._all_feed_specs()
        if not specs:
            return self._no_feeds_error()
        try:
            tz = self._resolve_tz(params.get("timezone"))
            now_local = utc_now().astimezone(tz)
            start_raw = params.get("start")
            end_raw = params.get("end")
            if start_raw:
                start_dt = parse_iso_datetime(str(start_raw), tz, end_of_day=False)
            else:
                start_dt = datetime(now_local.year, now_local.month, now_local.day, 0, 0, 0, tzinfo=tz)
            if end_raw:
                end_dt = parse_iso_datetime(str(end_raw), tz, end_of_day=True)
            else:
                end_dt = start_dt + timedelta(days=1)
            if end_dt <= start_dt:
                return _json_out({"ok": False, "error": "end must be after start"})

            selected = params.get("feeds")
            loaded = self._store().load_all(specs, selected_aliases=selected if isinstance(selected, list) else None)
            events, statuses, partial = collect_events(loaded, start_dt, end_dt, tz)
            privacy = self._privacy(params.get("privacy_mode"))
            include_desc = _parse_bool(params.get("include_descriptions"), default=False) and not privacy
            return _json_out(
                {
                    "ok": True,
                    "timezone": str(tz),
                    "window": {"start": start_dt.isoformat(), "end": end_dt.isoformat()},
                    "partial": partial,
                    "feed_statuses": statuses,
                    "event_count": len(events),
                    "events": [e.to_dict(privacy_mode=privacy, include_descriptions=include_desc) for e in events],
                }
            )
        except Exception as exc:
            return _json_out({"ok": False, "error": redact_error_text(str(exc))})

    def handle_next_event(self, args: dict[str, Any] | None = None, **kwargs: Any) -> str:
        params = args or {}
        specs = self._all_feed_specs()
        if not specs:
            return self._no_feeds_error()
        try:
            tz = self._resolve_tz(params.get("timezone"))
            within_days = max(1, min(90, int(params.get("within_days", 14))))
            include_in_progress = _parse_bool(params.get("include_in_progress"), default=True)
            now_local = utc_now().astimezone(tz)
            end_dt = now_local + timedelta(days=within_days)

            selected = params.get("feeds")
            loaded = self._store().load_all(specs, selected_aliases=selected if isinstance(selected, list) else None)
            events, statuses, partial = collect_events(loaded, now_local, end_dt, tz)
            privacy = self._privacy(params.get("privacy_mode"))

            candidates = [
                e for e in events
                if (e.end > now_local if include_in_progress else e.start >= now_local)
            ]
            if not candidates:
                return _json_out(
                    {
                        "ok": True,
                        "timezone": str(tz),
                        "now": now_local.isoformat(),
                        "partial": partial,
                        "feed_statuses": statuses,
                        "next_event": None,
                    }
                )

            nxt = candidates[0]
            in_progress = nxt.start <= now_local < nxt.end
            minutes_until = 0 if in_progress else int((nxt.start - now_local).total_seconds() // 60)
            return _json_out(
                {
                    "ok": True,
                    "timezone": str(tz),
                    "now": now_local.isoformat(),
                    "partial": partial,
                    "feed_statuses": statuses,
                    "in_progress": in_progress,
                    "minutes_until_start": minutes_until,
                    "next_event": nxt.to_dict(privacy_mode=privacy, include_descriptions=False),
                }
            )
        except Exception as exc:
            return _json_out({"ok": False, "error": redact_error_text(str(exc))})

    def handle_free_slots(self, args: dict[str, Any] | None = None, **kwargs: Any) -> str:
        params = args or {}
        specs = self._all_feed_specs()
        if not specs:
            return self._no_feeds_error()
        try:
            tz = self._resolve_tz(params.get("timezone"))
            now_local = utc_now().astimezone(tz)
            start_raw = params.get("start")
            end_raw = params.get("end")
            if start_raw:
                start_dt = parse_iso_datetime(str(start_raw), tz, end_of_day=False)
            else:
                start_dt = now_local
            if end_raw:
                end_dt = parse_iso_datetime(str(end_raw), tz, end_of_day=True)
            else:
                end_dt = start_dt + timedelta(days=5)
            if end_dt <= start_dt:
                return _json_out({"ok": False, "error": "end must be after start"})

            duration_minutes = int(params.get("duration_minutes", 30))
            work_start = parse_hhmm(str(params.get("working_hours_start") or self._cfg("working_hours_start", "09:00")))
            work_end = parse_hhmm(str(params.get("working_hours_end") or self._cfg("working_hours_end", "18:00")))
            working_days = parse_working_days(params.get("working_days") or self._cfg("working_days", "mon,tue,wed,thu,fri"))
            buffer_minutes = int(
                params["buffer_minutes"]
                if params.get("buffer_minutes") is not None
                else self._cfg("buffer_minutes", 0)
            )
            max_slots = max(1, min(100, int(params.get("max_slots", 30))))
            treat_tentative = _parse_bool(params.get("treat_tentative_as_busy"), default=True)

            selected = params.get("feeds")
            pad = timedelta(minutes=max(0, buffer_minutes))
            loaded = self._store().load_all(specs, selected_aliases=selected if isinstance(selected, list) else None)
            events, statuses, partial = collect_events(
                loaded, start_dt - pad, end_dt + pad, tz, treat_tentative_as_busy=treat_tentative
            )
            slots = compute_free_slots(
                events,
                start_dt,
                end_dt,
                tz,
                duration_minutes=duration_minutes,
                work_start=work_start,
                work_end=work_end,
                working_days=working_days,
                buffer_minutes=buffer_minutes,
                max_slots=max_slots,
            )
            payload: dict[str, Any] = {
                "ok": True,
                "timezone": str(tz),
                "window": {"start": start_dt.isoformat(), "end": end_dt.isoformat()},
                "duration_minutes": duration_minutes,
                "buffer_minutes": buffer_minutes,
                "partial": partial,
                "feed_statuses": statuses,
                "slot_count": len(slots),
                "free_slots": slots,
            }
            if partial:
                payload["warning"] = (
                    "One or more calendar feeds failed or used stale cache. "
                    "Availability may be incomplete: verify failed feeds before promising slots."
                )
            return _json_out(payload)
        except Exception as exc:
            return _json_out({"ok": False, "error": redact_error_text(str(exc))})

    def handle_conflicts(self, args: dict[str, Any] | None = None, **kwargs: Any) -> str:
        params = args or {}
        specs = self._all_feed_specs()
        if not specs:
            return self._no_feeds_error()
        try:
            tz = self._resolve_tz(params.get("timezone"))
            start_raw = params.get("start")
            end_raw = params.get("end")
            if not start_raw or not end_raw:
                return _json_out({"ok": False, "error": "Both start and end ISO datetimes are required"})
            start_dt = parse_iso_datetime(str(start_raw), tz, end_of_day=False)
            end_dt = parse_iso_datetime(str(end_raw), tz, end_of_day=False)
            if end_dt <= start_dt:
                return _json_out({"ok": False, "error": "end must be after start"})

            buffer_minutes = int(
                params["buffer_minutes"]
                if params.get("buffer_minutes") is not None
                else self._cfg("buffer_minutes", 0)
            )
            treat_tentative = _parse_bool(params.get("treat_tentative_as_busy"), default=True)
            pad = timedelta(minutes=max(0, buffer_minutes))
            selected = params.get("feeds")
            loaded = self._store().load_all(specs, selected_aliases=selected if isinstance(selected, list) else None)
            events, statuses, partial = collect_events(
                loaded, start_dt - pad, end_dt + pad, tz, treat_tentative_as_busy=treat_tentative
            )
            hits = find_conflicts(events, start_dt, end_dt, buffer_minutes=buffer_minutes)
            privacy = self._privacy(params.get("privacy_mode"))
            payload: dict[str, Any] = {
                "ok": True,
                "timezone": str(tz),
                "proposed": {"start": start_dt.isoformat(), "end": end_dt.isoformat()},
                "has_conflict": len(hits) > 0,
                "partial": partial,
                "feed_statuses": statuses,
                "conflicts": [e.to_dict(privacy_mode=privacy, include_descriptions=False) for e in hits],
            }
            if partial:
                payload["warning"] = (
                    "One or more calendar feeds failed or used stale cache. "
                    "A clean conflict check cannot be guaranteed until all feeds succeed."
                )
            return _json_out(payload)
        except Exception as exc:
            return _json_out({"ok": False, "error": redact_error_text(str(exc))})


_AGENDA_SCHEMA = {
    "name": "ics_agenda",
    "description": "List calendar events across configured ICS feeds and local .ics files in a date/time window.",
    "parameters": {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "Window start (ISO date YYYY-MM-DD or ISO datetime; defaults to today 00:00)."},
            "end": {"type": "string", "description": "Window end (ISO date YYYY-MM-DD or ISO datetime; defaults to start + 1 day)."},
            "timezone": {"type": "string", "description": "Target IANA timezone (e.g. Europe/Dublin). Defaults to plugin setting."},
            "feeds": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of feed aliases to query."},
            "include_descriptions": {"type": "boolean", "description": "Include truncated event descriptions (default false; ignored when privacy_mode is active)."},
            "privacy_mode": {"type": "boolean", "description": "Set true to request free/busy-only event output for this call. Cannot disable privacy_mode enabled in plugin settings."},
        },
        "required": [],
    },
}

_NEXT_EVENT_SCHEMA = {
    "name": "ics_next_event",
    "description": "Return the current in-progress or next upcoming event across configured ICS calendars.",
    "parameters": {
        "type": "object",
        "properties": {
            "timezone": {"type": "string", "description": "Target IANA timezone (defaults to plugin setting)."},
            "within_days": {"type": "integer", "description": "Look-ahead window in days (1 to 90, default 14)."},
            "include_in_progress": {"type": "boolean", "description": "Include an event currently in progress (default true)."},
            "feeds": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of feed aliases to query."},
            "privacy_mode": {"type": "boolean", "description": "Set true to request free/busy-only event output for this call. Cannot disable privacy_mode enabled in plugin settings."},
        },
        "required": [],
    },
}

_FREE_SLOTS_SCHEMA = {
    "name": "ics_free_slots",
    "description": "Find open availability windows across all configured ICS calendars, respecting working hours, buffers, DST, and recurring events.",
    "parameters": {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "Search window start (ISO date or datetime; defaults to now)."},
            "end": {"type": "string", "description": "Search window end (ISO date or datetime; defaults to start + 5 days)."},
            "duration_minutes": {"type": "integer", "description": "Minimum slot length in minutes (default 30)."},
            "timezone": {"type": "string", "description": "Target IANA timezone for working hours and output."},
            "working_hours_start": {"type": "string", "description": "Daily working start HH:MM (24-hour, default plugin setting 09:00)."},
            "working_hours_end": {"type": "string", "description": "Daily working end HH:MM (24-hour, default plugin setting 18:00)."},
            "working_days": {"type": "string", "description": "Comma-separated weekdays (e.g. mon,tue,wed,thu,fri)."},
            "buffer_minutes": {"type": "integer", "description": "Minutes of buffer before/after busy meetings."},
            "treat_tentative_as_busy": {"type": "boolean", "description": "Whether TENTATIVE events block free slots (default true)."},
            "feeds": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of feed aliases to check."},
            "max_slots": {"type": "integer", "description": "Maximum slots to return (1 to 100, default 30)."},
        },
        "required": [],
    },
}

_CONFLICTS_SCHEMA = {
    "name": "ics_conflicts",
    "description": "Check whether a proposed time slot conflicts with any busy event across configured ICS calendars.",
    "parameters": {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "Proposed start ISO datetime (required)."},
            "end": {"type": "string", "description": "Proposed end ISO datetime (required)."},
            "timezone": {"type": "string", "description": "Target IANA timezone for naive inputs and output."},
            "buffer_minutes": {"type": "integer", "description": "Optional padding in minutes around existing busy events."},
            "treat_tentative_as_busy": {"type": "boolean", "description": "Whether TENTATIVE events count as conflicts (default true)."},
            "feeds": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of feed aliases to check."},
            "privacy_mode": {"type": "boolean", "description": "Set true to request free/busy-only conflict output for this call. Cannot disable privacy_mode enabled in plugin settings."},
        },
        "required": ["start", "end"],
    },
}


def register(ctx: Any) -> None:
    """Register the four read-only ICS calendar tools with Hermes."""
    plugin = ICSCalendarPlugin(ctx)
    ctx.register_tool(
        name="ics_agenda",
        toolset=TOOLSET_NAME,
        schema=_AGENDA_SCHEMA,
        handler=plugin.handle_agenda,
        description=_AGENDA_SCHEMA["description"],
    )
    ctx.register_tool(
        name="ics_next_event",
        toolset=TOOLSET_NAME,
        schema=_NEXT_EVENT_SCHEMA,
        handler=plugin.handle_next_event,
        description=_NEXT_EVENT_SCHEMA["description"],
    )
    ctx.register_tool(
        name="ics_free_slots",
        toolset=TOOLSET_NAME,
        schema=_FREE_SLOTS_SCHEMA,
        handler=plugin.handle_free_slots,
        description=_FREE_SLOTS_SCHEMA["description"],
    )
    ctx.register_tool(
        name="ics_conflicts",
        toolset=TOOLSET_NAME,
        schema=_CONFLICTS_SCHEMA,
        handler=plugin.handle_conflicts,
        description=_CONFLICTS_SCHEMA["description"],
    )
