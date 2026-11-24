"""Short-lived in-memory cache for channel list API responses."""

from __future__ import annotations

import time
from threading import Lock
from typing import Any, Optional


class ChannelCache:
    """Thread-safe, bounded TTL cache for channel API responses.

    Maintains a single in-memory dict keyed by channel identifiers,
    auto-expiring entries after *ttl* seconds and capping total
    entries at_max_entries.
    """

    def __init__(self, default_ttl_sec: float = 300.0, max_entries: int = 200) -> None:
        # entry = (stored_at, data, ttl_override) — the override lets a caller
        # keep a low-confidence answer (an empty channel list) for seconds
        # while a verified one lives the full default TTL.
        self._cache: dict[str, tuple[float, Any, Optional[float]]] = {}
        self._lock = Lock()
        self._default_ttl_sec = default_ttl_sec
        self._max_entries = max_entries

    # bounded cache — prevents unbounded growth under abuse
    # self._max_entries caps the cache at construction time

    def _purge_expired(self, now: float) -> None:
        for key, (ts, _data, entry_ttl) in list(self._cache.items()):
            limit = entry_ttl if entry_ttl is not None else self._default_ttl_sec
            if now - ts > limit:
                self._cache.pop(key, None)

    def get_cached(self, key: str, *, ttl: Optional[float] = None) -> Optional[Any]:
        """The cached value, or None.

        `ttl` bounds entries stored WITHOUT an override; an entry that was
        set with its own ttl keeps it (one caller's short-lived answer must
        not be extended by another caller's longer window)."""
        now = time.monotonic()
        with self._lock:
            self._purge_expired(now)
            entry = self._cache.get(key)
            if not entry:
                return None
            ts, data, entry_ttl = entry
            limit = entry_ttl if entry_ttl is not None else (
                ttl if ttl is not None else self._default_ttl_sec
            )
            if now - ts > limit:
                self._cache.pop(key, None)
                return None
            return data

    def get_recent(self, key: str, max_age_sec: float) -> Optional[Any]:
        """A payload stored within *max_age_sec*, regardless of its own TTL.

        Stale-while-revalidate for forced channel reads: an already painted
        list must never wait for a slow platform crawl. The age bound stops a
        long-gone channel's payload from being served forever.
        """
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            ts, data, _entry_ttl = entry
            if now - ts > max_age_sec:
                self._cache.pop(key, None)
                return None
            return data

    def set_cached(self, key: str, data: Any, *, ttl: Optional[float] = None) -> None:
        with self._lock:
            self._cache[key] = (time.monotonic(), data, ttl)
            if len(self._cache) > self._max_entries:
                self._purge_expired(time.monotonic())
            if len(self._cache) > self._max_entries:
                oldest = min(self._cache.items(), key=lambda item: item[1][0])
                self._cache.pop(oldest[0], None)

    def invalidate(self, key: str) -> None:
        """Drop one entry so the next read re-fetches it."""
        with self._lock:
            self._cache.pop(key, None)

    def clear(self) -> None:
        """Drop every entry. The public way to reset the cache (tests used to
        reach into `_cache._cache` and take the private lock to do it)."""
        with self._lock:
            self._cache.clear()


# Module-level singleton so existing importers keep working.
# module-level singleton — one cache per process; safe because the app runs a single backend server.
_cache = ChannelCache()
get_cached = _cache.get_cached
set_cached = _cache.set_cached
clear = _cache.clear
get_recent = _cache.get_recent
invalidate = _cache.invalidate


def make_channel_cache_key(*parts: object) -> str:
    """Build a deterministic cache key from ordered parts."""
    return "|".join(str(p) for p in parts)


_selfcheck = ChannelCache()
_selfcheck.set_cached("k", [1], ttl=0.01)
assert _selfcheck.get_cached("k") == [1]
assert _selfcheck.get_recent("k", 1.0) == [1]
_selfcheck.invalidate("k")
assert _selfcheck.get_recent("k", 1.0) is None
