"""Feed loading and ETag / If-Modified-Since caching with fail-closed status."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .security import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_FEED_BYTES,
    FeedSpec,
    UnsafeFeedURLError,
    fetch_https_feed,
    redact_error_text,
)

FetcherFn = Callable[..., tuple[int, bytes | None, dict[str, str]]]


@dataclass(frozen=True)
class LoadedFeed:
    """Result of loading one calendar source; never contains raw secret URLs."""

    alias: str
    status: str  # "ok" | "cached" | "stale" | "error"
    data: bytes | None = None
    error: str | None = None
    fetched_at: float | None = None


class FeedStore:
    """Loads remote HTTPS and local .ics feeds with ETag caching under ``cache_dir``.

    Cache files are keyed strictly by SHA-256 hash so private feed URLs are
    never written to filenames, metadata JSON, or error strings.
    """

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        ttl_seconds: int = 300,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        fetcher: FetcherFn = fetch_https_feed,
    ) -> None:
        self.cache_dir = cache_dir
        self.ttl_seconds = max(0, int(ttl_seconds))
        self.timeout_seconds = float(timeout_seconds)
        self._fetcher = fetcher
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_paths(self, spec: FeedSpec) -> tuple[Path, Path] | None:
        if self.cache_dir is None:
            return None
        key = spec.cache_key
        return self.cache_dir / f"{key}.meta.json", self.cache_dir / f"{key}.ics"

    def _read_cache(self, spec: FeedSpec) -> tuple[dict, bytes] | None:
        paths = self._cache_paths(spec)
        if paths is None:
            return None
        meta_path, body_path = paths
        if not meta_path.is_file() or not body_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            body = body_path.read_bytes()
            if not isinstance(meta, dict):
                return None
            return meta, body
        except OSError:
            return None
        except json.JSONDecodeError:
            return None

    def _write_cache(self, spec: FeedSpec, meta: dict, body: bytes) -> None:
        paths = self._cache_paths(spec)
        if paths is None:
            return
        meta_path, body_path = paths
        try:
            tmp_body = body_path.with_suffix(".ics.tmp")
            tmp_meta = meta_path.with_suffix(".meta.tmp")
            tmp_body.write_bytes(body)
            tmp_meta.write_text(json.dumps(meta), encoding="utf-8")
            os.replace(tmp_body, body_path)
            os.replace(tmp_meta, meta_path)
        except OSError:
            pass

    def load_one(self, spec: FeedSpec, *, now: float | None = None) -> LoadedFeed:
        ts = time.time() if now is None else now
        if spec.kind == "file":
            return self._load_local_file(spec, ts)
        return self._load_https(spec, ts)

    def _load_local_file(self, spec: FeedSpec, now: float) -> LoadedFeed:
        try:
            path = Path(spec.target).expanduser().resolve()
            if not path.is_file():
                return LoadedFeed(alias=spec.alias, status="error", error="Local ICS file not found")
            size = path.stat().st_size
            if size > MAX_FEED_BYTES:
                return LoadedFeed(
                    alias=spec.alias,
                    status="error",
                    error=f"Local ICS file exceeds {MAX_FEED_BYTES // (1024 * 1024)} MiB limit",
                )
            return LoadedFeed(alias=spec.alias, status="ok", data=path.read_bytes(), fetched_at=now)
        except OSError as exc:
            return LoadedFeed(
                alias=spec.alias,
                status="error",
                error=redact_error_text(f"Could not read local ICS file: {exc}", [spec.target]),
            )

    def _load_https(self, spec: FeedSpec, now: float) -> LoadedFeed:
        cached = self._read_cache(spec)
        if cached is not None:
            meta, body = cached
            fetched_at = float(meta.get("fetched_at") or 0.0)
            if self.ttl_seconds > 0 and (now - fetched_at) < self.ttl_seconds:
                return LoadedFeed(alias=spec.alias, status="cached", data=body, fetched_at=fetched_at)
            etag = meta.get("etag")
            last_modified = meta.get("last_modified")
        else:
            etag = None
            last_modified = None

        try:
            status_code, body, headers = self._fetcher(
                spec.target,
                etag=etag,
                last_modified=last_modified,
                timeout=self.timeout_seconds,
                max_bytes=MAX_FEED_BYTES,
            )
        except UnsafeFeedURLError as exc:
            return LoadedFeed(
                alias=spec.alias,
                status="error",
                error=redact_error_text(str(exc), [spec.target]),
            )
        except Exception as exc:
            err_msg = redact_error_text(str(exc), [spec.target])
            if cached is not None:
                meta, old_body = cached
                return LoadedFeed(
                    alias=spec.alias,
                    status="stale",
                    data=old_body,
                    error=f"Refresh failed, using cached copy ({err_msg})",
                    fetched_at=float(meta.get("fetched_at") or 0.0),
                )
            return LoadedFeed(alias=spec.alias, status="error", error=err_msg)

        if status_code == 304 and cached is not None:
            old_meta, old_body = cached
            new_meta = {
                "alias": spec.alias,
                "etag": headers.get("etag") or old_meta.get("etag"),
                "last_modified": headers.get("last-modified") or old_meta.get("last_modified"),
                "fetched_at": now,
            }
            self._write_cache(spec, new_meta, old_body)
            return LoadedFeed(alias=spec.alias, status="cached", data=old_body, fetched_at=now)

        if not body:
            return LoadedFeed(alias=spec.alias, status="error", error="Empty response from ICS feed")

        new_meta = {
            "alias": spec.alias,
            "etag": headers.get("etag"),
            "last_modified": headers.get("last-modified"),
            "fetched_at": now,
        }
        self._write_cache(spec, new_meta, body)
        return LoadedFeed(alias=spec.alias, status="ok", data=body, fetched_at=now)

    def load_all(self, specs: list[FeedSpec], *, selected_aliases: list[str] | None = None) -> list[LoadedFeed]:
        if selected_aliases:
            wanted = {a.strip().lower() for a in selected_aliases if a and a.strip()}
            filtered = [s for s in specs if s.alias.lower() in wanted]
            found = {s.alias.lower() for s in filtered}
            results = [self.load_one(s) for s in filtered]
            for missing in sorted(wanted - found):
                results.append(LoadedFeed(alias=missing, status="error", error="Unknown feed alias"))
            return results
        return [self.load_one(s) for s in specs]
