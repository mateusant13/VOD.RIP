"""A stable-key dedupe HIT must adopt the fresh URL.

WHY THIS TEST EXISTS (review 2026-10-30)

`create_live_session` folds two URLs that differ only in volatile query material
onto one session — that is the whole point of `_live_dedupe_key`, measured on a
click that created the same stream twice. But the branch returned the existing
session WITHOUT taking the new URL, so the session kept the OLD signed master.
Live masters carry short-lived signatures, so the next `proxy_master` on a cache
miss (and, after §79, the keeper) would re-fetch a URL that may already be
expired — the exact failure the dedupe exists to prevent.

Probed by the reviewer: two Kick URLs differing only in `token=OLD/NEW` hash to the
same key and the returned session still ended in `oken=OLD`.
"""

from __future__ import annotations

import shutil

import services.preview.session as session_mod
from services.preview.session import _manager


def _stub_network(monkeypatch) -> None:
    """No upstream: the dedupe decision is the subject, not the fetch."""
    monkeypatch.setattr(
        session_mod, "_prewarm_live_edge", lambda *a, **k: None
    )
    monkeypatch.setattr(
        session_mod, "_resolve_preview_entry", lambda *a, **k: None
    )
    monkeypatch.setattr(session_mod, "_hosts_for_url", lambda url: set())


def _create(url: str, platform: str = "kick"):
    return session_mod._manager.create_live_session(
        url, {"User-Agent": "probe"}, platform
    )


def test_a_stable_key_hit_takes_the_newly_signed_url(monkeypatch):
    _stub_network(monkeypatch)
    old = "https://usher.example/kick/hls/x.m3u8?token=OLD&p=111"
    new = "https://usher.example/kick/hls/x.m3u8?token=NEW&p=222"

    first = _create(old)
    try:
        second = _create(new)
        try:
            assert second.session_id == first.session_id, "the dedupe must reuse the session"
            assert second.master_url == new, (
                "a dedupe hit kept the OLD signed master: "
                f"{second.master_url!r} (the click would re-fetch an expired signature)"
            )
            assert second.entry_url == new
        finally:
            if second is not first:
                second.closed = True
    finally:
        with _manager._lock:
            _manager._sessions.pop(first.session_id, None)
        first.closed = True
        shutil.rmtree(first.cache_dir, ignore_errors=True)


def test_two_different_streams_are_not_folded(monkeypatch):
    """The fail-closed direction: a different PATH is a different session."""
    _stub_network(monkeypatch)
    a = _create("https://usher.example/kick/hls/xqc.m3u8?token=OLD")
    b = _create("https://usher.example/kick/hls/gaules.m3u8?token=NEW")
    try:
        assert a.session_id != b.session_id
    finally:
        for s in (a, b):
            with _manager._lock:
                _manager._sessions.pop(s.session_id, None)
            s.closed = True
            shutil.rmtree(s.cache_dir, ignore_errors=True)
