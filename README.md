# hermes-ics-calendar

Zero-dependency, read-only ICS (RFC 5545) calendar agenda, conflict checking, and multi-calendar free-slot finder for [Hermes Agent](https://github.com/NousResearch/hermes-agent).

Works with any calendar that exports a private or public `.ics` / `webcal://` feed (Outlook, Apple iCloud, Google Calendar secret address, Fastmail, Proton, Nextcloud, university or sports schedules) as well as local `.ics` files. Runs on **pure Python standard library only** — zero external packages, zero compiled wheels, zero OAuth setup, portable across Windows, macOS, and Linux (tested on Windows 11 ARM64).

## Tools

- `ics_agenda`: List expanded events across all configured calendars for any date/time window.
- `ics_next_event`: Return the current in-progress or next upcoming event with minutes until start.
- `ics_free_slots`: Merge busy windows across multiple calendars and compute open slots respecting working hours, working days, meeting buffers, and daylight saving time.
- `ics_conflicts`: Check whether a proposed meeting window overlaps any busy event (with optional buffer).

## Why a dedicated plugin?

- **Zero external dependencies**: installs cleanly on Windows x64, Windows ARM64 (including Microsoft Store / MSIX builds without C++ Build Tools), macOS, Linux, and air-gapped containers.
- **Exchange / Outlook Windows TZIDs**: feeds emit names like `GMT Standard Time` or `W. Europe Standard Time`. This plugin maps CLDR Windows timezone identifiers to canonical IANA zones and includes a stdlib `VTIMEZONE` / DST fallback when `tzdata` is absent on Windows.
- **Recurrence edge cases**: expands `RRULE` (`DAILY`, `WEEKLY`, `MONTHLY` by monthday and ordinal `BYDAY`, `YEARLY`, `INTERVAL`, `COUNT`, `UNTIL`), honours `EXDATE` exclusions, `RDATE`, `RECURRENCE-ID` moved instances, `STATUS:CANCELLED`, and `TRANSP:TRANSPARENT` (free reminders/birthdays do not block availability).
- **Partial-result warnings**: if any configured feed errors or serves a stale cached copy, `ics_free_slots` and `ics_conflicts` return `partial: true` with an explicit warning and the failing feed alias (and `ics_agenda` / `ics_next_event` also flag `partial: true` with per-feed statuses) so an unreachable calendar is never mistaken for confirmed availability.

## Installation & Configuration

```bash
hermes plugins install ics-calendar
hermes plugins config ics-calendar
```

Or configure in Hermes Desktop under **Settings -> Plugins -> ics-calendar**.

### Setting `ICS_CALENDAR_FEEDS` (secret)

Private ICS URLs act like bearer tokens. They are declared as `type: secret` (`ICS_CALENDAR_FEEDS`), stored through Hermes's credential route (never in `config.yaml`), and read through `agent.secret_scope.get_secret`.

Format (one feed per line, semicolon-separated, or JSON object):

```text
work=https://outlook.office365.com/owa/calendar/.../calendar.ics
personal=https://calendar.google.com/calendar/ical/.../basic.ics
```

You can also add local `.ics` file paths under `local_files` in plugin settings (e.g. `family=/path/to/family.ics`).

### Privacy mode

Set `privacy_mode: true` in plugin settings to enforce free/busy-only event output across `ics_agenda`, `ics_next_event`, and `ics_conflicts` (`ics_free_slots` never returns event records). When enabled in plugin settings, tool calls cannot weaken or disable it (event records return only `feed`, `start`, `end`, `all_day`, `status`, and `busy`, never titles, locations, or descriptions). When `privacy_mode` is `false` in settings, individual tool calls can still pass `privacy_mode: true` to opt into privacy for that call. Note that privacy mode governs model output; local cache files under `plugin-data/ics-calendar/cache/` still store fetched feed bodies as disclosed below.

## Security & Disclosure

- **Read-only**: never writes, creates, modifies, or deletes calendar events.
- **Network calls**: performs HTTPS `GET` requests only to your configured feed URLs and their validated HTTPS redirect targets (`webcal://` is upgraded to `https://`; plain `http://`, embedded `user:pass@` credentials, `localhost`, loopback, link-local, and private RFC1918 IP addresses are blocked on both initial requests and every redirect hop, up to 5 hops, 12 s socket timeout, 10 MiB max body).
- **Local storage**: caches feed bodies and `ETag`/`Last-Modified` headers under Hermes's profile-scoped `plugin-data/ics-calendar/cache/`, keyed by SHA-256 hash so raw feed URLs are never written to filenames, metadata, logs, or tool outputs.
- **Secrets**: reads `ICS_CALENDAR_FEEDS` exclusively via `agent.secret_scope.get_secret` and scrubs error messages with `agent.redact.redact_sensitive_text(..., force=True)`.
- **No self-updater, no background daemon, no shell execution, no telemetry, no private Hermes core imports.**

## Development & Tests

```bash
python -m unittest discover -s tests -v
hermes plugins validate . --install-deps
```

## License

MIT
