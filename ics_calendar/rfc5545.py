"""Zero-dependency RFC 5545 iCalendar parser and deterministic RRULE expander.

Supports:
- RFC 5545 line unfolding, quoted parameters, text unescaping
- VTIMEZONE (STANDARD / DAYLIGHT offsets and yearly BYDAY RRULE transitions)
- VEVENT DATE and DATE-TIME values (UTC, TZID including Windows TZIDs, floating)
- DURATION (P/PT forms)
- RRULE: DAILY, WEEKLY, MONTHLY (monthday and ordinal BYDAY), YEARLY, INTERVAL,
  COUNT, UNTIL, BYDAY, BYMONTH, BYMONTHDAY, preserving local wall time across DST
- EXDATE (single and comma-separated), RDATE, RECURRENCE-ID overrides, STATUS:CANCELLED
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from .tz import RuleTimeZone, TransitionSpec, normalize_tzid, resolve_zone

_MAX_EXPANSION_ITERATIONS = 20_000
_DURATION_RE = re.compile(
    r"^([+-])?P(?:(\d+)W|(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?)$",
    re.IGNORECASE,
)
_OFFSET_RE = re.compile(r"^([+-])(\d{2})(\d{2})(?:\d{2})?$")
_BYDAY_TOKEN_RE = re.compile(r"^([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)$", re.IGNORECASE)
_ICS_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


@dataclass
class IcsProperty:
    name: str
    params: dict[str, str]
    value: str


@dataclass
class IcsComponent:
    name: str
    props: dict[str, list[IcsProperty]] = field(default_factory=dict)
    children: list[IcsComponent] = field(default_factory=list)

    def first(self, name: str) -> IcsProperty | None:
        items = self.props.get(name.upper())
        return items[0] if items else None

    def all(self, name: str) -> list[IcsProperty]:
        return self.props.get(name.upper(), [])


def unfold_lines(raw: bytes) -> list[str]:
    """Decode UTF-8 (with BOM strip) and unfold RFC 5545 continuation lines."""
    text = raw.decode("utf-8-sig", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for line in text.split("\n"):
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        elif line:
            out.append(line)
    return out


def _split_prop_line(line: str) -> IcsProperty | None:
    in_quote = False
    colon_idx = -1
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quote = not in_quote
        elif ch == ":" and not in_quote:
            colon_idx = idx
            break
    if colon_idx <= 0:
        return None
    head = line[:colon_idx]
    value = line[colon_idx + 1 :]

    parts: list[str] = []
    cur: list[str] = []
    in_quote = False
    for ch in head:
        if ch == '"':
            in_quote = not in_quote
            cur.append(ch)
        elif ch == ";" and not in_quote:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))

    name = parts[0].strip().upper()
    params: dict[str, str] = {}
    for raw_param in parts[1:]:
        if "=" in raw_param:
            k, v = raw_param.split("=", 1)
            params[k.strip().upper()] = v.strip().strip('"')
    return IcsProperty(name=name, params=params, value=value)


def unescape_text(value: str) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "\\" and i + 1 < n:
            nxt = value[i + 1]
            if nxt in ("n", "N"):
                out.append("\n")
            elif nxt in ("\\", ",", ";"):
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_ical(raw: bytes) -> IcsComponent:
    """Parse raw ICS bytes into a component tree rooted at VCALENDAR."""
    lines = unfold_lines(raw)
    stack: list[IcsComponent] = []
    root: IcsComponent | None = None

    for line in lines:
        prop = _split_prop_line(line)
        if prop is None:
            continue
        if prop.name == "BEGIN":
            comp = IcsComponent(name=prop.value.strip().upper())
            if stack:
                stack[-1].children.append(comp)
            else:
                root = comp
            stack.append(comp)
        elif prop.name == "END":
            if stack:
                stack.pop()
        elif stack:
            stack[-1].props.setdefault(prop.name, []).append(prop)

    if root is None or root.name != "VCALENDAR":
        raise ValueError("Input is not a valid VCALENDAR payload")
    return root


def _parse_utc_offset(raw: str) -> timedelta | None:
    m = _OFFSET_RE.match(raw.strip())
    if not m:
        return None
    sign = 1 if m.group(1) == "+" else -1
    return timedelta(hours=int(m.group(2)), minutes=int(m.group(3))) * sign


def _parse_rrule_dict(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in raw.strip().split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip().upper()] = v.strip()
    return out


def _transition_from_subcomp(comp: IcsComponent) -> tuple[timedelta | None, TransitionSpec | None]:
    off_prop = comp.first("TZOFFSETTO")
    if off_prop is None:
        return None, None
    off_to = _parse_utc_offset(off_prop.value)
    if off_to is None:
        return None, None
    rrule_prop = comp.first("RRULE")
    dtstart_prop = comp.first("DTSTART")
    if rrule_prop is None or dtstart_prop is None:
        return off_to, None
    rr = _parse_rrule_dict(rrule_prop.value)
    if rr.get("FREQ", "").upper() != "YEARLY":
        return off_to, None
    bymonth = rr.get("BYMONTH")
    byday = rr.get("BYDAY")
    if not bymonth or not byday:
        return off_to, None
    m = _BYDAY_TOKEN_RE.match(byday.split(",")[0].strip())
    if not m or not m.group(1):
        return off_to, None
    s = dtstart_prop.value.strip()
    hour = int(s[9:11]) if len(s) >= 13 and "T" in s else 2
    minute = int(s[11:13]) if len(s) >= 13 and "T" in s else 0
    return off_to, TransitionSpec(
        month=int(bymonth.split(",")[0]),
        weekday=_ICS_WEEKDAYS[m.group(2).upper()],
        nth=int(m.group(1)),
        hour=hour,
        minute=minute,
        in_utc=False,
    )


def build_vtimezones(cal: IcsComponent) -> dict[str, tzinfo]:
    """Extract VTIMEZONE definitions into a lookup dict keyed by raw and normalized TZID."""
    zones: dict[str, tzinfo] = {}
    for child in cal.children:
        if child.name != "VTIMEZONE":
            continue
        tzid_prop = child.first("TZID")
        if tzid_prop is None:
            continue
        raw_id = tzid_prop.value.strip().strip('"')
        norm_id = normalize_tzid(raw_id) or raw_id
        # Prefer authoritative ZoneInfo / built-in IANA rule when the normalized name resolves cleanly.
        try:
            resolved = resolve_zone(norm_id)
            zones[raw_id] = resolved
            zones[norm_id] = resolved
            continue
        except ValueError:
            pass

        std_off: timedelta | None = None
        std_spec: TransitionSpec | None = None
        dst_off: timedelta | None = None
        dst_spec: TransitionSpec | None = None
        for sub in child.children:
            if sub.name == "STANDARD":
                std_off, std_spec = _transition_from_subcomp(sub)
            elif sub.name == "DAYLIGHT":
                dst_off, dst_spec = _transition_from_subcomp(sub)
        if std_off is not None:
            rtz = RuleTimeZone(
                norm_id,
                std_offset=std_off,
                dst_offset=dst_off if dst_off is not None else std_off,
                dst_start=dst_spec,
                dst_end=std_spec,
            )
            zones[raw_id] = rtz
            zones[norm_id] = rtz
    return zones


def parse_duration(raw: str) -> timedelta:
    m = _DURATION_RE.match(raw.strip())
    if not m:
        raise ValueError(f"Invalid RFC 5545 DURATION: {raw!r}")
    sign = -1 if m.group(1) == "-" else 1
    weeks = int(m.group(2) or 0)
    days = int(m.group(3) or 0)
    hours = int(m.group(4) or 0)
    minutes = int(m.group(5) or 0)
    seconds = int(m.group(6) or 0)
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds) * sign


def parse_ics_datetime(
    prop: IcsProperty,
    default_tz: tzinfo,
    vtimezones: dict[str, tzinfo],
) -> tuple[datetime, bool, tzinfo]:
    """Parse an ICS DATE or DATE-TIME property into ``(aware_dt, is_all_day, source_tz)``."""
    val = prop.value.strip()
    is_date_param = prop.params.get("VALUE", "").upper() == "DATE"
    if is_date_param or (len(val) == 8 and val.isdigit()):
        d = date(int(val[0:4]), int(val[4:6]), int(val[6:8]))
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=default_tz), True, default_tz

    if len(val) < 15 or val[8] != "T":
        raise ValueError(f"Unsupported ICS datetime: {val!r}")
    y, mo, d = int(val[0:4]), int(val[4:6]), int(val[6:8])
    hh, mm, ss = int(val[9:11]), int(val[11:13]), int(val[13:15])
    if val.endswith(("Z", "z")):
        return datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc), False, timezone.utc

    tzid = prop.params.get("TZID")
    if tzid:
        try:
            src_tz = resolve_zone(tzid, vtimezones=vtimezones)
        except ValueError:
            src_tz = default_tz
    else:
        src_tz = default_tz
    return datetime(y, mo, d, hh, mm, ss, tzinfo=src_tz), False, src_tz


def _parse_until(raw: str, src_tz: tzinfo) -> datetime:
    val = raw.strip()
    if len(val) == 8 and val.isdigit():
        return datetime(int(val[0:4]), int(val[4:6]), int(val[6:8]), 23, 59, 59, tzinfo=src_tz)
    y, mo, d = int(val[0:4]), int(val[4:6]), int(val[6:8])
    hh, mm, ss = int(val[9:11]), int(val[11:13]), int(val[13:15])
    if val.endswith(("Z", "z")):
        return datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc)
    return datetime(y, mo, d, hh, mm, ss, tzinfo=src_tz)


def _month_candidates(
    year: int,
    month: int,
    bymonthday: list[int],
    byday: list[tuple[int | None, int]],
    anchor_day: int,
) -> list[date]:
    _, dim = calendar.monthrange(year, month)
    if bymonthday:
        days = sorted({d if d > 0 else (dim + 1 + d) for d in bymonthday if 1 <= (d if d > 0 else dim + 1 + d) <= dim})
        return [date(year, month, d) for d in days]
    if byday:
        result: set[date] = set()
        for nth, wd in byday:
            matching = [date(year, month, d) for d in range(1, dim + 1) if date(year, month, d).weekday() == wd]
            if nth is None:
                result.update(matching)
            elif nth > 0 and nth <= len(matching):
                result.add(matching[nth - 1])
            elif nth < 0 and abs(nth) <= len(matching):
                result.add(matching[nth])
        return sorted(result)
    if 1 <= anchor_day <= dim:
        return [date(year, month, anchor_day)]
    return []


def _expand_rrule(
    dtstart: datetime,
    src_tz: tzinfo,
    rrule_raw: str,
    window_start: datetime,
    window_end: datetime,
) -> list[datetime]:
    """Expand an RFC 5545 RRULE up to *window_end*, keeping wall-clock time across DST."""
    rr = _parse_rrule_dict(rrule_raw)
    freq = rr.get("FREQ", "").upper()
    if freq not in {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}:
        return [dtstart]

    interval = max(1, int(rr.get("INTERVAL", "1")))
    count = int(rr["COUNT"]) if "COUNT" in rr and rr["COUNT"].isdigit() else None
    until = _parse_until(rr["UNTIL"], src_tz) if "UNTIL" in rr else None

    byday: list[tuple[int | None, int]] = []
    if "BYDAY" in rr:
        for tok in rr["BYDAY"].split(","):
            m = _BYDAY_TOKEN_RE.match(tok.strip())
            if m:
                byday.append((int(m.group(1)) if m.group(1) else None, _ICS_WEEKDAYS[m.group(2).upper()]))

    bymonth = [int(x) for x in rr["BYMONTH"].split(",") if x.strip().isdigit()] if "BYMONTH" in rr else []
    bymonthday = [
        int(x) for x in rr["BYMONTHDAY"].split(",") if x.strip().lstrip("+-").isdigit()
    ] if "BYMONTHDAY" in rr else []

    wall_h, wall_m, wall_s = dtstart.hour, dtstart.minute, dtstart.second
    start_date = dtstart.date()
    win_start_local_date = window_start.astimezone(src_tz).date()
    limit_utc = window_end.astimezone(timezone.utc)
    if until is not None:
        until_utc = until.astimezone(timezone.utc)
        if until_utc < limit_utc:
            limit_utc = until_utc

    out: list[datetime] = []
    emitted = 0
    iters = 0

    def _emit_date(d: date) -> bool:
        nonlocal emitted
        cand = datetime(d.year, d.month, d.day, wall_h, wall_m, wall_s, tzinfo=src_tz)
        if cand < dtstart:
            return True
        if cand.astimezone(timezone.utc) > limit_utc:
            return False
        out.append(cand)
        emitted += 1
        if count is not None and emitted >= count:
            return False
        return True

    if freq == "DAILY":
        cur = start_date
        if count is None:
            jump_to = win_start_local_date - timedelta(days=2)
            if jump_to > cur:
                steps = (jump_to - cur).days // interval
                cur += timedelta(days=steps * interval)
        byday_wds = {wd for _, wd in byday}
        while iters < _MAX_EXPANSION_ITERATIONS:
            iters += 1
            if (not bymonth or cur.month in bymonth) and (not byday_wds or cur.weekday() in byday_wds):
                if not _emit_date(cur):
                    break
            elif datetime(cur.year, cur.month, cur.day, wall_h, wall_m, wall_s, tzinfo=src_tz).astimezone(timezone.utc) > limit_utc:
                break
            cur += timedelta(days=interval)

    elif freq == "WEEKLY":
        wds = sorted({wd for _, wd in byday}) if byday else [start_date.weekday()]
        wkst = _ICS_WEEKDAYS.get(rr.get("WKST", "MO").upper(), 0)
        offset_to_wkst = (start_date.weekday() - wkst) % 7
        week_start = start_date - timedelta(days=offset_to_wkst)
        if count is None:
            jump_to = win_start_local_date - timedelta(days=14)
            if jump_to > week_start:
                weeks_diff = (jump_to - week_start).days // 7
                steps = weeks_diff // interval
                week_start += timedelta(weeks=steps * interval)
        while iters < _MAX_EXPANSION_ITERATIONS:
            iters += 1
            days_in_week = sorted(week_start + timedelta(days=(wd - wkst) % 7) for wd in wds)
            stop = False
            for d in days_in_week:
                if bymonth and d.month not in bymonth:
                    continue
                if not _emit_date(d):
                    stop = True
                    break
            if stop:
                break
            week_start += timedelta(weeks=interval)
            if datetime(week_start.year, week_start.month, week_start.day, 0, 0, tzinfo=src_tz).astimezone(timezone.utc) > limit_utc:
                break

    elif freq == "MONTHLY":
        ym = start_date.year * 12 + (start_date.month - 1)
        if count is None:
            target_ym = win_start_local_date.year * 12 + (win_start_local_date.month - 1) - 2
            if target_ym > ym:
                steps = (target_ym - ym) // interval
                ym += steps * interval
        while iters < _MAX_EXPANSION_ITERATIONS:
            iters += 1
            year, month = divmod(ym, 12)
            month += 1
            if not bymonth or month in bymonth:
                stop = False
                for d in _month_candidates(year, month, bymonthday, byday, start_date.day):
                    if not _emit_date(d):
                        stop = True
                        break
                if stop:
                    break
            ym += interval
            ny, nm = divmod(ym, 12)
            if datetime(ny, nm + 1, 1, 0, 0, tzinfo=src_tz).astimezone(timezone.utc) > limit_utc:
                break

    elif freq == "YEARLY":
        year = start_date.year
        if count is None:
            target_year = win_start_local_date.year - 1
            if target_year > year:
                steps = (target_year - year) // interval
                year += steps * interval
        months = sorted(set(bymonth)) if bymonth else [start_date.month]
        while iters < _MAX_EXPANSION_ITERATIONS:
            iters += 1
            stop = False
            for month in months:
                for d in _month_candidates(year, month, bymonthday, byday, start_date.day):
                    if not _emit_date(d):
                        stop = True
                        break
                if stop:
                    break
            if stop:
                break
            year += interval
            if datetime(year, 1, 1, 0, 0, tzinfo=src_tz).astimezone(timezone.utc) > limit_utc:
                break

    return out


def _event_duration(comp: IcsComponent, dtstart: datetime, all_day: bool, default_tz: tzinfo, vtimezones: dict[str, tzinfo]) -> timedelta:
    dtend_prop = comp.first("DTEND")
    if dtend_prop is not None:
        end_dt, _, _ = parse_ics_datetime(dtend_prop, default_tz, vtimezones)
        diff = end_dt - dtstart
        return diff if diff >= timedelta(0) else timedelta(0)
    dur_prop = comp.first("DURATION")
    if dur_prop is not None:
        diff = parse_duration(dur_prop.value)
        return diff if diff >= timedelta(0) else timedelta(0)
    return timedelta(days=1) if all_day else timedelta(0)


def _exdate_keys(comp: IcsComponent, default_tz: tzinfo, vtimezones: dict[str, tzinfo]) -> set[tuple[str, Any]]:
    """Build match keys (UTC epoch seconds + local date) for all EXDATE entries."""
    keys: set[tuple[str, Any]] = set()
    for prop in comp.all("EXDATE"):
        for token in prop.value.split(","):
            tok = token.strip()
            if not tok:
                continue
            sub = IcsProperty(name="EXDATE", params=prop.params, value=tok)
            try:
                dt, is_all_day, _ = parse_ics_datetime(sub, default_tz, vtimezones)
            except ValueError:
                continue
            if is_all_day:
                keys.add(("date", dt.date()))
            else:
                keys.add(("utc", int(dt.astimezone(timezone.utc).timestamp())))
    return keys


@dataclass(frozen=True)
class RawOccurrence:
    uid: str
    start: datetime
    end: datetime
    all_day: bool
    summary: str
    location: str
    description: str
    status: str
    transp: str
    ms_busy: str


def expand_vcalendar(
    raw_ics: bytes,
    window_start: datetime,
    window_end: datetime,
    target_tz: tzinfo,
) -> list[RawOccurrence]:
    """Parse raw ICS bytes and expand all VEVENT occurrences intersecting ``[window_start, window_end)``."""
    cal = parse_ical(raw_ics)
    vtimezones = build_vtimezones(cal)
    vevents = [c for c in cal.children if c.name == "VEVENT"]

    # Index RECURRENCE-ID overrides by UID so master series suppress replaced instances.
    overrides_by_uid: dict[str, set[tuple[str, Any]]] = {}
    override_comps: list[IcsComponent] = []
    master_comps: list[IcsComponent] = []

    for comp in vevents:
        rec_prop = comp.first("RECURRENCE-ID")
        uid_prop = comp.first("UID")
        uid = uid_prop.value.strip() if uid_prop else ""
        if rec_prop is not None and uid:
            try:
                rec_dt, rec_all_day, _ = parse_ics_datetime(rec_prop, target_tz, vtimezones)
                key = ("date", rec_dt.date()) if rec_all_day else ("utc", int(rec_dt.astimezone(timezone.utc).timestamp()))
                overrides_by_uid.setdefault(uid, set()).add(key)
            except ValueError:
                pass
            override_comps.append(comp)
        else:
            master_comps.append(comp)

    results: list[RawOccurrence] = []

    def _prop_text(comp: IcsComponent, name: str, default: str = "") -> str:
        p = comp.first(name)
        return unescape_text(p.value) if p is not None else default

    def _add_occurrence(comp: IcsComponent, occ_start: datetime, dur: timedelta, all_day: bool) -> None:
        if all_day:
            # Preserve exact calendar date boundaries in target_tz
            s_local = datetime(occ_start.year, occ_start.month, occ_start.day, 0, 0, 0, tzinfo=target_tz)
            days = max(1, int(round(dur.total_seconds() / 86400))) if dur > timedelta(0) else 1
            e_local = s_local + timedelta(days=days)
        else:
            s_local = occ_start.astimezone(target_tz)
            e_local = (occ_start.astimezone(timezone.utc) + dur).astimezone(target_tz)

        if e_local <= window_start and not (s_local == e_local and window_start <= s_local < window_end):
            return
        if s_local >= window_end:
            return

        results.append(
            RawOccurrence(
                uid=_prop_text(comp, "UID"),
                start=s_local,
                end=e_local,
                all_day=all_day,
                summary=_prop_text(comp, "SUMMARY", "(No title)"),
                location=_prop_text(comp, "LOCATION"),
                description=_prop_text(comp, "DESCRIPTION"),
                status=_prop_text(comp, "STATUS", "CONFIRMED").strip().upper(),
                transp=_prop_text(comp, "TRANSP", "OPAQUE").strip().upper(),
                ms_busy=_prop_text(comp, "X-MICROSOFT-CDO-BUSYSTATUS").strip().upper(),
            )
        )

    for comp in master_comps:
        dtstart_prop = comp.first("DTSTART")
        if dtstart_prop is None:
            continue
        try:
            dtstart, all_day, src_tz = parse_ics_datetime(dtstart_prop, target_tz, vtimezones)
            dur = _event_duration(comp, dtstart, all_day, target_tz, vtimezones)
        except ValueError:
            continue

        uid = _prop_text(comp, "UID").strip()
        excluded = _exdate_keys(comp, target_tz, vtimezones) | overrides_by_uid.get(uid, set())

        rrule_prop = comp.first("RRULE")
        if rrule_prop is not None:
            occ_starts = _expand_rrule(dtstart, src_tz, rrule_prop.value, window_start, window_end)
        else:
            occ_starts = [dtstart]

        # Add any explicit RDATE occurrences
        for rprop in comp.all("RDATE"):
            for tok in rprop.value.split(","):
                tok = tok.strip()
                if not tok:
                    continue
                try:
                    rdt, _, _ = parse_ics_datetime(IcsProperty("RDATE", rprop.params, tok), target_tz, vtimezones)
                    if rdt not in occ_starts:
                        occ_starts.append(rdt)
                except ValueError:
                    continue

        for occ_start in occ_starts:
            key = ("date", occ_start.date()) if all_day else ("utc", int(occ_start.astimezone(timezone.utc).timestamp()))
            if key in excluded:
                continue
            _add_occurrence(comp, occ_start, dur, all_day)

    for comp in override_comps:
        dtstart_prop = comp.first("DTSTART")
        if dtstart_prop is None:
            continue
        try:
            dtstart, all_day, _ = parse_ics_datetime(dtstart_prop, target_tz, vtimezones)
            dur = _event_duration(comp, dtstart, all_day, target_tz, vtimezones)
        except ValueError:
            continue
        _add_occurrence(comp, dtstart, dur, all_day)

    return results
