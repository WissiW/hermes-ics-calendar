"""Timezone resolution with CLDR Windows TZID mapping and stdlib DST fallback.

On macOS and Linux (or Windows with ``tzdata`` installed), ``zoneinfo.ZoneInfo``
is used directly. On minimal Windows Python environments where ``tzdata`` is
absent, this module falls back cleanly to parsed ``VTIMEZONE`` definitions and
built-in IANA DST rules so calendar expansion never crashes on Windows x64/ARM64.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Standard CLDR Windows -> IANA primary territory ("001") mappings.
WINDOWS_TO_IANA: dict[str, str] = {
    "Dateline Standard Time": "Etc/GMT+12",
    "UTC-11": "Etc/GMT+11",
    "Aleutian Standard Time": "America/Adak",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Marquesas Standard Time": "Pacific/Marquesas",
    "Alaskan Standard Time": "America/Anchorage",
    "UTC-09": "Etc/GMT+9",
    "Pacific Standard Time (Mexico)": "America/Tijuana",
    "UTC-08": "Etc/GMT+8",
    "Pacific Standard Time": "America/Los_Angeles",
    "US Mountain Standard Time": "America/Phoenix",
    "Mountain Standard Time (Mexico)": "America/Mazatlan",
    "Mountain Standard Time": "America/Denver",
    "Yukon Standard Time": "America/Whitehorse",
    "Central America Standard Time": "America/Guatemala",
    "Central Standard Time": "America/Chicago",
    "Easter Island Standard Time": "Pacific/Easter",
    "Central Standard Time (Mexico)": "America/Mexico_City",
    "Canada Central Standard Time": "America/Regina",
    "SA Pacific Standard Time": "America/Bogota",
    "Eastern Standard Time (Mexico)": "America/Cancun",
    "Eastern Standard Time": "America/New_York",
    "Haiti Standard Time": "America/Port-au-Prince",
    "Cuba Standard Time": "America/Havana",
    "US Eastern Standard Time": "America/Indiana/Indianapolis",
    "Turks And Caicos Standard Time": "America/Grand_Turk",
    "Paraguay Standard Time": "America/Asuncion",
    "Atlantic Standard Time": "America/Halifax",
    "Venezuela Standard Time": "America/Caracas",
    "Central Brazilian Standard Time": "America/Cuiaba",
    "SA Western Standard Time": "America/La_Paz",
    "Pacific SA Standard Time": "America/Santiago",
    "Newfoundland Standard Time": "America/St_Johns",
    "Tocantins Standard Time": "America/Araguaina",
    "E. South America Standard Time": "America/Sao_Paulo",
    "SA Eastern Standard Time": "America/Cayenne",
    "Argentina Standard Time": "America/Argentina/Buenos_Aires",
    "Greenland Standard Time": "America/Nuuk",
    "Montevideo Standard Time": "America/Montevideo",
    "Magallanes Standard Time": "America/Punta_Arenas",
    "Saint Pierre Standard Time": "America/Miquelon",
    "Bahia Standard Time": "America/Bahia",
    "UTC-02": "Etc/GMT+2",
    "Azores Standard Time": "Atlantic/Azores",
    "Cape Verde Standard Time": "Atlantic/Cape_Verde",
    "UTC": "UTC",
    "Coordinated Universal Time": "UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "Sao Tome Standard Time": "Africa/Sao_Tome",
    "Morocco Standard Time": "Africa/Casablanca",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "W. Central Africa Standard Time": "Africa/Lagos",
    "Jordan Standard Time": "Asia/Amman",
    "GTB Standard Time": "Europe/Bucharest",
    "Middle East Standard Time": "Asia/Beirut",
    "Egypt Standard Time": "Africa/Cairo",
    "E. Europe Standard Time": "Europe/Chisinau",
    "Syria Standard Time": "Asia/Damascus",
    "West Bank Standard Time": "Asia/Hebron",
    "South Africa Standard Time": "Africa/Johannesburg",
    "FLE Standard Time": "Europe/Kyiv",
    "Israel Standard Time": "Asia/Jerusalem",
    "South Sudan Standard Time": "Africa/Juba",
    "Kaliningrad Standard Time": "Europe/Kaliningrad",
    "Sudan Standard Time": "Africa/Khartoum",
    "Libya Standard Time": "Africa/Tripoli",
    "Namibia Standard Time": "Africa/Windhoek",
    "Arabic Standard Time": "Asia/Baghdad",
    "Turkey Standard Time": "Europe/Istanbul",
    "Arab Standard Time": "Asia/Riyadh",
    "Belarus Standard Time": "Europe/Minsk",
    "Russian Standard Time": "Europe/Moscow",
    "E. Africa Standard Time": "Africa/Nairobi",
    "Volgograd Standard Time": "Europe/Volgograd",
    "Iran Standard Time": "Asia/Tehran",
    "Arabian Standard Time": "Asia/Dubai",
    "Astrakhan Standard Time": "Europe/Astrakhan",
    "Azerbaijan Standard Time": "Asia/Baku",
    "Russia Time Zone 3": "Europe/Samara",
    "Mauritius Standard Time": "Indian/Mauritius",
    "Saratov Standard Time": "Europe/Saratov",
    "Georgian Standard Time": "Asia/Tbilisi",
    "Caucasus Standard Time": "Asia/Yerevan",
    "Afghanistan Standard Time": "Asia/Kabul",
    "West Asia Standard Time": "Asia/Tashkent",
    "Ekaterinburg Standard Time": "Asia/Yekaterinburg",
    "Pakistan Standard Time": "Asia/Karachi",
    "Qyzylorda Standard Time": "Asia/Qyzylorda",
    "India Standard Time": "Asia/Kolkata",
    "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Kathmandu",
    "Central Asia Standard Time": "Asia/Almaty",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "Omsk Standard Time": "Asia/Omsk",
    "Myanmar Standard Time": "Asia/Yangon",
    "SE Asia Standard Time": "Asia/Bangkok",
    "Altai Standard Time": "Asia/Barnaul",
    "W. Mongolia Standard Time": "Asia/Hovd",
    "North Asia Standard Time": "Asia/Krasnoyarsk",
    "N. Central Asia Standard Time": "Asia/Novosibirsk",
    "Tomsk Standard Time": "Asia/Tomsk",
    "China Standard Time": "Asia/Shanghai",
    "North Asia East Standard Time": "Asia/Irkutsk",
    "Singapore Standard Time": "Asia/Singapore",
    "W. Australia Standard Time": "Australia/Perth",
    "Taipei Standard Time": "Asia/Taipei",
    "Ulaanbaatar Standard Time": "Asia/Ulaanbaatar",
    "Aus Central W. Standard Time": "Australia/Eucla",
    "Transbaikal Standard Time": "Asia/Chita",
    "Tokyo Standard Time": "Asia/Tokyo",
    "North Korea Standard Time": "Asia/Pyongyang",
    "Korea Standard Time": "Asia/Seoul",
    "Yakutsk Standard Time": "Asia/Yakutsk",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "AUS Central Standard Time": "Australia/Darwin",
    "E. Australia Standard Time": "Australia/Brisbane",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "West Pacific Standard Time": "Pacific/Port_Moresby",
    "Tasmania Standard Time": "Australia/Hobart",
    "Vladivostok Standard Time": "Asia/Vladivostok",
    "Lord Howe Standard Time": "Australia/Lord_Howe",
    "Bougainville Standard Time": "Pacific/Bougainville",
    "Russia Time Zone 10": "Asia/Srednekolymsk",
    "Magadan Standard Time": "Asia/Magadan",
    "Norfolk Standard Time": "Pacific/Norfolk",
    "Sakhalin Standard Time": "Asia/Sakhalin",
    "Central Pacific Standard Time": "Pacific/Guadalcanal",
    "Russia Time Zone 11": "Asia/Kamchatka",
    "New Zealand Standard Time": "Pacific/Auckland",
    "UTC+12": "Etc/GMT-12",
    "Fiji Standard Time": "Pacific/Fiji",
    "Chatham Islands Standard Time": "Pacific/Chatham",
    "UTC+13": "Etc/GMT-13",
    "Tonga Standard Time": "Pacific/Tongatapu",
    "Samoa Standard Time": "Pacific/Apia",
    "Line Islands Standard Time": "Pacific/Kiritimati",
    "Dublin, Edinburgh, Lisbon, London": "Europe/London",
    "Brussels, Copenhagen, Madrid, Paris": "Europe/Paris",
    "Amsterdam, Berlin, Bern, Rome, Stockholm, Vienna": "Europe/Berlin",
}

_WINDOWS_LOWER: dict[str, str] = {k.lower(): v for k, v in WINDOWS_TO_IANA.items()}
_PREFIX_RE = re.compile(r"^/[^/]+/[^/]+/")
_ETC_GMT_RE = re.compile(r"^Etc/GMT([+-])(\d{1,2})$", re.IGNORECASE)
_FIXED_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?([+-])(\d{2}):?(\d{2})$", re.IGNORECASE)


@dataclass(frozen=True)
class TransitionSpec:
    """Yearly nth-weekday DST transition rule (e.g. last Sunday of March at 01:00)."""

    month: int
    weekday: int  # 0=Mon .. 6=Sun
    nth: int  # >0 for 1st/2nd..., <0 for last (-1)
    hour: int
    minute: int = 0
    in_utc: bool = False  # True = EU rule (01:00 UTC); False = wall-clock standard/DST time


def _nth_weekday_date(year: int, month: int, weekday: int, nth: int) -> tuple[int, int, int]:
    _, days_in_month = calendar.monthrange(year, month)
    if nth > 0:
        first_wd = datetime(year, month, 1).weekday()
        day = 1 + ((weekday - first_wd) % 7) + (nth - 1) * 7
    else:
        last_wd = datetime(year, month, days_in_month).weekday()
        day = days_in_month - ((last_wd - weekday) % 7) + (nth + 1) * 7
    day = max(1, min(days_in_month, day))
    return year, month, day


class RuleTimeZone(tzinfo):
    """Stdlib-only DST-aware ``tzinfo`` used when ``zoneinfo`` lacks ``tzdata`` on Windows."""

    def __init__(
        self,
        key: str,
        std_offset: timedelta,
        dst_offset: timedelta | None = None,
        dst_start: TransitionSpec | None = None,
        dst_end: TransitionSpec | None = None,
        std_name: str = "STD",
        dst_name: str = "DST",
    ) -> None:
        self.key = key
        self._std = std_offset
        self._dst = dst_offset if dst_offset is not None else std_offset
        self._start = dst_start
        self._end = dst_end
        self._std_name = std_name
        self._dst_name = dst_name

    def __str__(self) -> str:
        return self.key

    def __repr__(self) -> str:
        return f"RuleTimeZone({self.key!r})"

    def _transition_utc(self, year: int, spec: TransitionSpec, pre_offset: timedelta) -> datetime:
        y, m, d = _nth_weekday_date(year, spec.month, spec.weekday, spec.nth)
        base = datetime(y, m, d, spec.hour, spec.minute, tzinfo=timezone.utc)
        return base if spec.in_utc else (base - pre_offset)

    def _is_dst_utc(self, utc_dt: datetime) -> bool:
        if self._start is None or self._end is None or self._dst == self._std:
            return False
        year = utc_dt.year
        start_utc = self._transition_utc(year, self._start, self._std)
        end_utc = self._transition_utc(year, self._end, self._dst)
        if start_utc < end_utc:
            # Northern hemisphere
            return start_utc <= utc_dt < end_utc
        # Southern hemisphere (DST wraps across Dec 31)
        return utc_dt >= start_utc or utc_dt < end_utc

    def _is_dst_local(self, dt: datetime) -> bool:
        if self._start is None or self._end is None or self._dst == self._std:
            return False
        # Convert wall time using std or dst offset respecting PEP 495 fold.
        naive = dt.replace(tzinfo=None)
        cand_std = (naive - self._std).replace(tzinfo=timezone.utc)
        cand_dst = (naive - self._dst).replace(tzinfo=timezone.utc)
        in_std = self._is_dst_utc(cand_std)
        in_dst = self._is_dst_utc(cand_dst)
        if in_std == in_dst:
            return in_dst
        # Ambiguous (fall-back) or gap (spring-forward)
        return False if dt.fold == 1 else True

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return self._std
        return self._dst if self._is_dst_local(dt) else self._std

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        return (self._dst - self._std) if self._is_dst_local(dt) else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        if dt is None:
            return self._std_name
        return self._dst_name if self._is_dst_local(dt) else self._std_name

    def fromutc(self, dt: datetime) -> datetime:
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        utc_dt = dt.replace(tzinfo=timezone.utc)
        is_dst = self._is_dst_utc(utc_dt)
        offset = self._dst if is_dst else self._std
        local = dt + offset
        # Set PEP 495 fold=1 during the repeated hour after fall-back.
        if not is_dst and self._dst > self._std:
            earlier_utc = utc_dt - (self._dst - self._std)
            if self._is_dst_utc(earlier_utc):
                local = local.replace(fold=1)
        return local


_EU_START = TransitionSpec(month=3, weekday=6, nth=-1, hour=1, in_utc=True)
_EU_END = TransitionSpec(month=10, weekday=6, nth=-1, hour=1, in_utc=True)
_US_START = TransitionSpec(month=3, weekday=6, nth=2, hour=2, in_utc=False)
_US_END = TransitionSpec(month=11, weekday=6, nth=1, hour=2, in_utc=False)
_AU_START = TransitionSpec(month=10, weekday=6, nth=1, hour=2, in_utc=False)
_AU_END = TransitionSpec(month=4, weekday=6, nth=1, hour=3, in_utc=False)
_NZ_START = TransitionSpec(month=9, weekday=6, nth=-1, hour=2, in_utc=False)
_NZ_END = TransitionSpec(month=4, weekday=6, nth=1, hour=3, in_utc=False)


def _h(hours: float) -> timedelta:
    return timedelta(minutes=int(round(hours * 60)))


# Fallback table used ONLY when zoneinfo.ZoneInfo cannot find tzdata (minimal Windows installs).
_FALLBACK_ZONES: dict[str, RuleTimeZone] = {
    "UTC": RuleTimeZone("UTC", _h(0), std_name="UTC"),
    "Europe/London": RuleTimeZone("Europe/London", _h(0), _h(1), _EU_START, _EU_END, "GMT", "BST"),
    "Europe/Dublin": RuleTimeZone("Europe/Dublin", _h(0), _h(1), _EU_START, _EU_END, "GMT", "IST"),
    "Europe/Lisbon": RuleTimeZone("Europe/Lisbon", _h(0), _h(1), _EU_START, _EU_END, "WET", "WEST"),
    "Europe/Paris": RuleTimeZone("Europe/Paris", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Berlin": RuleTimeZone("Europe/Berlin", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Brussels": RuleTimeZone("Europe/Brussels", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Amsterdam": RuleTimeZone("Europe/Amsterdam", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Madrid": RuleTimeZone("Europe/Madrid", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Rome": RuleTimeZone("Europe/Rome", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Zurich": RuleTimeZone("Europe/Zurich", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Vienna": RuleTimeZone("Europe/Vienna", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Stockholm": RuleTimeZone("Europe/Stockholm", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Warsaw": RuleTimeZone("Europe/Warsaw", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Budapest": RuleTimeZone("Europe/Budapest", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Prague": RuleTimeZone("Europe/Prague", _h(1), _h(2), _EU_START, _EU_END, "CET", "CEST"),
    "Europe/Athens": RuleTimeZone("Europe/Athens", _h(2), _h(3), _EU_START, _EU_END, "EET", "EEST"),
    "Europe/Bucharest": RuleTimeZone("Europe/Bucharest", _h(2), _h(3), _EU_START, _EU_END, "EET", "EEST"),
    "Europe/Helsinki": RuleTimeZone("Europe/Helsinki", _h(2), _h(3), _EU_START, _EU_END, "EET", "EEST"),
    "Europe/Kyiv": RuleTimeZone("Europe/Kyiv", _h(2), _h(3), _EU_START, _EU_END, "EET", "EEST"),
    "Europe/Istanbul": RuleTimeZone("Europe/Istanbul", _h(3), std_name="TRT"),
    "Europe/Moscow": RuleTimeZone("Europe/Moscow", _h(3), std_name="MSK"),
    "America/New_York": RuleTimeZone("America/New_York", _h(-5), _h(-4), _US_START, _US_END, "EST", "EDT"),
    "America/Toronto": RuleTimeZone("America/Toronto", _h(-5), _h(-4), _US_START, _US_END, "EST", "EDT"),
    "America/Chicago": RuleTimeZone("America/Chicago", _h(-6), _h(-5), _US_START, _US_END, "CST", "CDT"),
    "America/Denver": RuleTimeZone("America/Denver", _h(-7), _h(-6), _US_START, _US_END, "MST", "MDT"),
    "America/Phoenix": RuleTimeZone("America/Phoenix", _h(-7), std_name="MST"),
    "America/Los_Angeles": RuleTimeZone("America/Los_Angeles", _h(-8), _h(-7), _US_START, _US_END, "PST", "PDT"),
    "America/Vancouver": RuleTimeZone("America/Vancouver", _h(-8), _h(-7), _US_START, _US_END, "PST", "PDT"),
    "America/Anchorage": RuleTimeZone("America/Anchorage", _h(-9), _h(-8), _US_START, _US_END, "AKST", "AKDT"),
    "Pacific/Honolulu": RuleTimeZone("Pacific/Honolulu", _h(-10), std_name="HST"),
    "America/Halifax": RuleTimeZone("America/Halifax", _h(-4), _h(-3), _US_START, _US_END, "AST", "ADT"),
    "America/St_Johns": RuleTimeZone("America/St_Johns", _h(-3.5), _h(-2.5), _US_START, _US_END, "NST", "NDT"),
    "America/Sao_Paulo": RuleTimeZone("America/Sao_Paulo", _h(-3), std_name="BRT"),
    "America/Mexico_City": RuleTimeZone("America/Mexico_City", _h(-6), std_name="CST"),
    "America/Bogota": RuleTimeZone("America/Bogota", _h(-5), std_name="COT"),
    "America/Argentina/Buenos_Aires": RuleTimeZone("America/Argentina/Buenos_Aires", _h(-3), std_name="ART"),
    "Asia/Dubai": RuleTimeZone("Asia/Dubai", _h(4), std_name="GST"),
    "Asia/Riyadh": RuleTimeZone("Asia/Riyadh", _h(3), std_name="AST"),
    "Asia/Kolkata": RuleTimeZone("Asia/Kolkata", _h(5.5), std_name="IST"),
    "Asia/Bangkok": RuleTimeZone("Asia/Bangkok", _h(7), std_name="ICT"),
    "Asia/Singapore": RuleTimeZone("Asia/Singapore", _h(8), std_name="SGT"),
    "Asia/Shanghai": RuleTimeZone("Asia/Shanghai", _h(8), std_name="CST"),
    "Asia/Hong_Kong": RuleTimeZone("Asia/Hong_Kong", _h(8), std_name="HKT"),
    "Asia/Taipei": RuleTimeZone("Asia/Taipei", _h(8), std_name="CST"),
    "Asia/Tokyo": RuleTimeZone("Asia/Tokyo", _h(9), std_name="JST"),
    "Asia/Seoul": RuleTimeZone("Asia/Seoul", _h(9), std_name="KST"),
    "Australia/Perth": RuleTimeZone("Australia/Perth", _h(8), std_name="AWST"),
    "Australia/Brisbane": RuleTimeZone("Australia/Brisbane", _h(10), std_name="AEST"),
    "Australia/Sydney": RuleTimeZone("Australia/Sydney", _h(10), _h(11), _AU_START, _AU_END, "AEST", "AEDT"),
    "Australia/Melbourne": RuleTimeZone("Australia/Melbourne", _h(10), _h(11), _AU_START, _AU_END, "AEST", "AEDT"),
    "Australia/Adelaide": RuleTimeZone("Australia/Adelaide", _h(9.5), _h(10.5), _AU_START, _AU_END, "ACST", "ACDT"),
    "Pacific/Auckland": RuleTimeZone("Pacific/Auckland", _h(12), _h(13), _NZ_START, _NZ_END, "NZST", "NZDT"),
    "Africa/Johannesburg": RuleTimeZone("Africa/Johannesburg", _h(2), std_name="SAST"),
    "Africa/Lagos": RuleTimeZone("Africa/Lagos", _h(1), std_name="WAT"),
    "Africa/Cairo": RuleTimeZone("Africa/Cairo", _h(2), std_name="EET"),
    "Atlantic/Reykjavik": RuleTimeZone("Atlantic/Reykjavik", _h(0), std_name="GMT"),
}


def normalize_tzid(raw: str | None) -> str | None:
    """Resolve a Windows TZID, Mozilla-prefixed TZID, or IANA name to a canonical IANA key."""
    if not raw:
        return None
    cleaned = raw.strip().strip('"').strip()
    if not cleaned:
        return None
    if cleaned.upper() in {"Z", "UTC", "GMT", "ETC/UTC", "ETC/GMT"}:
        return "UTC"
    cleaned = _PREFIX_RE.sub("", cleaned)
    mapped = WINDOWS_TO_IANA.get(cleaned) or _WINDOWS_LOWER.get(cleaned.lower())
    return mapped or cleaned


def resolve_zone(
    name: str | None,
    *,
    fallback: str = "UTC",
    vtimezones: dict[str, tzinfo] | None = None,
) -> tzinfo:
    """Resolve an IANA or Windows timezone name to a ``tzinfo`` without requiring ``tzdata``."""
    raw = (name or "").strip().strip('"')
    if vtimezones and raw in vtimezones:
        return vtimezones[raw]
    target = normalize_tzid(raw) or normalize_tzid(fallback) or "UTC"
    if vtimezones and target in vtimezones:
        return vtimezones[target]
    if target == "UTC":
        return timezone.utc

    # 1) Prefer system / tzdata ZoneInfo when available (macOS, Linux, Windows+tzdata)
    try:
        return ZoneInfo(target)
    except ZoneInfoNotFoundError:
        pass

    # 2) Built-in stdlib DST rules fallback (for Windows without tzdata)
    if target in _FALLBACK_ZONES:
        return _FALLBACK_ZONES[target]

    # 3) Etc/GMT+N (note POSIX sign inversion: Etc/GMT+5 == UTC-5) or fixed +HH:MM
    m = _ETC_GMT_RE.match(target)
    if m:
        sign = -1 if m.group(1) == "+" else 1
        return RuleTimeZone(target, timedelta(hours=sign * int(m.group(2))), std_name=target)
    m2 = _FIXED_OFFSET_RE.match(target)
    if m2:
        sign = 1 if m2.group(1) == "+" else -1
        off = timedelta(hours=int(m2.group(2)), minutes=int(m2.group(3))) * sign
        return RuleTimeZone(target, off, std_name=target)

    raise ValueError(f"Unknown timezone: {name!r}")


def zone_label(tz: tzinfo) -> str:
    return getattr(tz, "key", None) or str(tz)


def ensure_aware(dt: datetime, default_tz: tzinfo) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=default_tz)
    return dt


def parse_iso_datetime(value: str, default_tz: tzinfo, *, end_of_day: bool = False) -> datetime:
    """Parse an ISO-8601 date (YYYY-MM-DD) or datetime into an aware datetime in *default_tz*."""
    s = value.strip()
    if not s:
        raise ValueError("Empty date/datetime string")
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        y, m, d = int(s[0:4]), int(s[5:7]), int(s[8:10])
        if end_of_day:
            return datetime(y, m, d, 23, 59, 59, tzinfo=default_tz)
        return datetime(y, m, d, 0, 0, 0, tzinfo=default_tz)
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    parsed = datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=default_tz)
    return parsed.astimezone(default_tz)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
