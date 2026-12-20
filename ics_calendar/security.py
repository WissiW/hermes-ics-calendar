"""Security, secret-scope access, SSRF protection, and output hygiene."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

MAX_FEED_BYTES = 10 * 1024 * 1024  # 10 MiB hard cap per ICS feed
DEFAULT_TIMEOUT_SECONDS = 12.0
MAX_REDIRECTS = 5
MAX_TITLE_CHARS = 240
MAX_LOCATION_CHARS = 240
MAX_DESCRIPTION_CHARS = 400

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ALIAS_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_URL_SCRUB_RE = re.compile(r"(https?|webcals?)://[^\s\"'<>]+", re.IGNORECASE)


class UnsafeFeedURLError(ValueError):
    """Raised when a remote ICS feed URL violates HTTPS or SSRF policy."""


@dataclass(frozen=True)
class FeedSpec:
    """One configured calendar source (either remote HTTPS or local .ics file)."""

    alias: str
    kind: str  # "https" | "file"
    target: str  # secret URL or local file path (never logged or returned)

    @property
    def cache_key(self) -> str:
        """Stable opaque cache filename derived from a SHA-256 digest (never the raw URL)."""
        return hashlib.sha256(f"{self.kind}:{self.target}".encode("utf-8")).hexdigest()[:32]


def read_hermes_secret(name: str) -> str | None:
    """Read a secret through Hermes's profile-scoped ``agent.secret_scope.get_secret``.

    Never reads ``.env`` files directly or falls back to raw ``os.environ`` when
    Hermes's secret scope is installed.
    """
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return None
    return get_secret(name)


def redact_error_text(text: str, secret_values: list[str] | tuple[str, ...] = ()) -> str:
    """Remove raw URLs, query tokens, and known secret strings before returning or logging."""
    cleaned = str(text or "")
    for secret in secret_values:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[redacted-feed-url]")
    cleaned = _URL_SCRUB_RE.sub("[redacted-url]", cleaned)
    try:
        from agent.redact import redact_sensitive_text
        cleaned = redact_sensitive_text(cleaned, force=True)
    except Exception:
        pass
    return _CONTROL_CHAR_RE.sub("", cleaned).strip()


def sanitize_event_text(value: Any, *, max_chars: int = MAX_TITLE_CHARS) -> str:
    """Clean untrusted calendar text (titles, locations, descriptions) for safe tool output."""
    if value is None:
        return ""
    s = str(value)
    s = _CONTROL_CHAR_RE.sub("", s)
    s = re.sub(r"\r\n|\r", "\n", s).strip()
    if len(s) > max_chars:
        return s[: max_chars - 1].rstrip() + "…"
    return s


def _sanitize_alias(raw: str, fallback: str) -> str:
    cleaned = _ALIAS_SAFE_RE.sub("-", raw.strip()).strip("-")
    return cleaned[:48] if cleaned else fallback


def normalize_feed_url(raw_url: str) -> str:
    """Normalize ``webcal://`` to ``https://`` and validate scheme, host, and userinfo."""
    s = raw_url.strip()
    if not s:
        raise UnsafeFeedURLError("Feed URL is empty")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise UnsafeFeedURLError("Feed URL must not contain whitespace or control characters")
    lower = s.lower()
    if lower.startswith("webcals://"):
        s = "https://" + s[10:]
    elif lower.startswith("webcal://"):
        s = "https://" + s[9:]

    parsed = urllib.parse.urlsplit(s)
    if parsed.scheme.lower() != "https":
        raise UnsafeFeedURLError("Only https:// (or webcal:// upgraded to https://) feed URLs are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeFeedURLError("Feed URLs with embedded credentials (user:pass@host) are not allowed")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise UnsafeFeedURLError("Feed URL is missing a hostname")
    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith((".local", ".internal", ".localhost")):
        raise UnsafeFeedURLError("Local and internal hostnames are blocked")
    _assert_public_ip_literal(hostname)
    return s


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return ip_obj.is_global and not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _assert_public_ip_literal(hostname: str) -> None:
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if not _is_public_ip(ip_obj):
        raise UnsafeFeedURLError("Private, loopback, or link-local IP addresses are blocked")


def validate_feed_url_dns(url: str) -> str:
    """Validate URL syntax AND verify every DNS-resolved IP address is publicly routable."""
    normalized = normalize_feed_url(url)
    parsed = urllib.parse.urlsplit(normalized)
    hostname = (parsed.hostname or "").strip()
    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeFeedURLError(f"Could not resolve feed host: {exc}") from exc
    if not infos:
        raise UnsafeFeedURLError("Feed host resolved to no addresses")
    for info in infos:
        addr_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError as exc:
            raise UnsafeFeedURLError("Feed host returned an invalid IP address") from exc
        if not _is_public_ip(ip_obj):
            raise UnsafeFeedURLError("Feed host resolved to a private, loopback, or link-local IP")
    return normalized


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that re-validates HTTPS and SSRF rules on every hop."""

    def __init__(self, max_redirects: int = MAX_REDIRECTS) -> None:
        super().__init__()
        self._max_redirects = max_redirects
        self._count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self._count += 1
        if self._count > self._max_redirects:
            raise UnsafeFeedURLError(f"Too many redirects (>{self._max_redirects})")
        resolved_next = urllib.parse.urljoin(req.full_url, newurl)
        validated = validate_feed_url_dns(resolved_next)
        return super().redirect_request(req, fp, code, msg, headers, validated)


def fetch_https_feed(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_FEED_BYTES,
) -> tuple[int, bytes | None, dict[str, str]]:
    """Fetch an ICS feed safely with SSRF checks, redirect validation, and size cap.

    Returns ``(status_code, body_bytes_or_None_on_304, response_headers)``.
    """
    validated_url = validate_feed_url_dns(url)
    headers = {
        "User-Agent": "hermes-ics-calendar/0.1.0",
        "Accept": "text/calendar, text/plain;q=0.5, */*;q=0.1",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    req = urllib.request.Request(validated_url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"ICS feed exceeded {max_bytes // (1024 * 1024)} MiB size limit")
                chunks.append(chunk)
            return status, b"".join(chunks), resp_headers
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
            return 304, None, resp_headers
        raise RuntimeError(f"HTTP {exc.code} while fetching feed") from None
    except UnsafeFeedURLError:
        raise
    except urllib.error.URLError as exc:
        reason = redact_error_text(str(exc.reason), [url])
        raise RuntimeError(f"Network error while fetching feed: {reason}") from None


def parse_secret_feeds(raw_secret: str | None) -> list[FeedSpec]:
    """Parse ``ICS_CALENDAR_FEEDS`` secret string into ``FeedSpec`` entries.

    Supported formats:
    - JSON object: ``{"work": "https://...", "personal": "https://..."}``
    - JSON list of strings: ``["work=https://...", "https://..."]``
    - Newline or semicolon separated lines: ``alias=https://...`` or bare ``https://...``
    """
    if not raw_secret or not raw_secret.strip():
        return []
    text = raw_secret.strip()
    entries: list[tuple[str, str]] = []

    if text.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(v, str) and v.strip():
                        entries.append((str(k), v.strip()))
            elif isinstance(parsed, list):
                for idx, item in enumerate(parsed, 1):
                    if isinstance(item, str) and item.strip():
                        entries.append(_split_alias_line(item.strip(), f"feed-{idx}"))
                    elif isinstance(item, dict) and isinstance(item.get("url"), str):
                        entries.append((str(item.get("alias") or f"feed-{idx}"), item["url"].strip()))
        except json.JSONDecodeError:
            entries = []

    if not entries:
        lines = [line.strip() for line in re.split(r"[\r\n;]+", text) if line.strip() and not line.strip().startswith("#")]
        for idx, line in enumerate(lines, 1):
            entries.append(_split_alias_line(line, f"feed-{idx}"))

    seen: set[str] = set()
    specs: list[FeedSpec] = []
    for idx, (raw_alias, raw_url) in enumerate(entries, 1):
        alias = _sanitize_alias(raw_alias, f"feed-{idx}")
        base = alias
        n = 2
        while alias in seen:
            alias = f"{base}-{n}"
            n += 1
        seen.add(alias)
        specs.append(FeedSpec(alias=alias, kind="https", target=raw_url))
    return specs


def _split_alias_line(line: str, fallback_alias: str) -> tuple[str, str]:
    lower = line.lower()
    if lower.startswith(("https://", "http://", "webcal://", "webcals://")):
        return fallback_alias, line
    if "=" in line:
        alias, url = line.split("=", 1)
        return alias.strip() or fallback_alias, url.strip()
    return fallback_alias, line


def parse_local_file_specs(raw_files: Any, *, existing_aliases: set[str] | None = None) -> list[FeedSpec]:
    """Parse ``local_files`` config entries (path or ``alias=/path/to/cal.ics``)."""
    if not raw_files:
        return []
    if isinstance(raw_files, str):
        items = [raw_files]
    elif isinstance(raw_files, (list, tuple)):
        items = list(raw_files)
    else:
        return []

    seen = set(existing_aliases or ())
    specs: list[FeedSpec] = []
    for idx, item in enumerate(items, 1):
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            raw_alias = str(item.get("alias") or f"local-{idx}")
            path_str = item["path"].strip()
        elif isinstance(item, str) and item.strip():
            s = item.strip()
            # Avoid splitting Windows drive letters like C:\foo.ics on '=' (not ':')
            if "=" in s and not s.startswith(("/", "\\")):
                left, right = s.split("=", 1)
                if left and "/" not in left and "\\" not in left and ":" not in left:
                    raw_alias, path_str = left.strip(), right.strip()
                else:
                    raw_alias, path_str = f"local-{idx}", s
            else:
                raw_alias, path_str = f"local-{idx}", s
        else:
            continue
        if not path_str:
            continue
        alias = _sanitize_alias(raw_alias, f"local-{idx}")
        base = alias
        n = 2
        while alias in seen:
            alias = f"{base}-{n}"
            n += 1
        seen.add(alias)
        specs.append(FeedSpec(alias=alias, kind="file", target=path_str))
    return specs
