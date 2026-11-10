"""The Twitch VOD playback resolve is cached, and the 403 recovery bypasses it.

Measured 2026-10-27 (runs/TC-20261027-preview-3s.md): the vod arm's click spent
1166 ms in create + 838 ms in the resolve poll before the player even asked for a
playlist — two serial upstream round trips (GQL PlaybackAccessToken, then Usher)
for work that is identical per video id. The rest of the chain (master 133 ms,
430 KB media playlist 220 ms, first fragment 242 ms) was already fine.

The cache is only safe because `_twitch_refresh_and_remap` can ask for a FRESH
URL: with a stale-but-cached value a 403 recovery would receive the URL it
already knows is dead and give up.
"""

from __future__ import annotations

import json
import time

import pytest

from services import twitch_gql_service as T


class _FakeResp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def counted(monkeypatch):
    """Count GQL + Usher round trips, and clear the module cache between tests."""
    state = {"gql": 0, "usher": 0}
    master_text = "\n".join(
        [
            "#EXTM3U",
            '#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720',
            "https://cdn.example/720/index-dvr.m3u8",
            "",
        ]
    )

    def fake_gql(op, hash_, variables, source="auto", **_kw):
        state["gql"] += 1
        return {"videoPlaybackAccessToken": {"signature": "sig", "value": "tok"}}

    class FakeOpener:
        def open(self, req, timeout=15):
            state["usher"] += 1
            return _FakeResp(master_text.encode())

    monkeypatch.setattr(T, "_gql_persisted", fake_gql)
    monkeypatch.setattr(T, "_GQL_OPENER", FakeOpener())
    with T._VOD_PLAYBACK_CACHE_LOCK:
        T._VOD_PLAYBACK_CACHE.clear()
    yield state
    with T._VOD_PLAYBACK_CACHE_LOCK:
        T._VOD_PLAYBACK_CACHE.clear()


def test_the_same_vod_resolves_through_upstream_once(counted):
    first = T.get_vod_playback_sync("https://www.twitch.tv/videos/1234567")
    second = T.get_vod_playback_sync("1234567")

    assert first[0] == second[0]
    assert first[2] == second[2]
    assert counted == {"gql": 1, "usher": 1}, counted


def test_force_refresh_really_goes_upstream(counted):
    """What `_twitch_refresh_and_remap` needs after a CDN 403."""
    T.get_vod_playback_sync("1234567")
    T.get_vod_playback_sync("1234567", force_refresh=True)

    assert counted == {"gql": 2, "usher": 2}, counted


def test_the_entry_expires(counted, monkeypatch):
    T.get_vod_playback_sync("1234567")
    with T._VOD_PLAYBACK_CACHE_LOCK:
        stamp, value = T._VOD_PLAYBACK_CACHE["1234567"]
        T._VOD_PLAYBACK_CACHE["1234567"] = (
            stamp - T._VOD_PLAYBACK_CACHE_TTL_SEC - 1.0,
            value,
        )
    T.get_vod_playback_sync("1234567")

    assert counted["gql"] == 2, counted


def test_callers_cannot_mutate_the_cached_entry(counted):
    master, headers, variants = T.get_vod_playback_sync("1234567")
    headers["X-Test"] = "mutated"
    variants.clear()
    master2, headers2, variants2 = T.get_vod_playback_sync("1234567")

    assert headers2 == {} or "X-Test" not in headers2
    assert variants2, "the cached variant list was emptied by a caller"
    assert master2 == master


def test_the_cache_is_bounded(counted, monkeypatch):
    monkeypatch.setattr(T, "_VOD_PLAYBACK_CACHE_MAX", 3)
    for vid in ("1", "2", "3", "4", "5"):
        T.get_vod_playback_sync(vid)
    assert len(T._VOD_PLAYBACK_CACHE) == 3, list(T._VOD_PLAYBACK_CACHE)


def test_the_403_recovery_asks_for_a_fresh_url(monkeypatch):
    """The one caller that must NOT be served a URL it already found dead."""
    from services.preview import hls as H

    seen: list[dict] = []

    def fake(vod_url, **kw):
        seen.append(kw)
        return (
            "https://master.example/live.m3u8",
            {"Referer": "https://www.twitch.tv/"},
            [{"height": 720, "url": "https://cdn.example/720/index-dvr.m3u8"}],
        )

    monkeypatch.setattr(T, "get_vod_playback_sync", fake, raising=True)
    session = type("S", (), {})()
    session.vod_url = "https://www.twitch.tv/videos/1234567"
    session.prefer_height = 720
    session.http_headers = {}
    session.allowed_hosts = set()
    session.variant_entries = []
    session.custom_master = ""

    H._twitch_refresh_and_remap(session, "https://cdn.example/720/expired.m3u8")

    assert seen and seen[0].get("force_refresh") is True, seen


# --- sub-only VODs: the token is the verdict (measured 2026-11-10) -----------
#
# MEASURED on `cellbit` 2882165083: the playback token's
# `chansub.restricted_bitrates` was ["160p30","360p30","480p30","720p60",
# "audio_only","chunked"], Usher answered HTTP 403 with that token echoed back,
# and the cloudfront bypass returned an 87 KB playlist whose first segment
# answered `<Code>AccessDenied</Code>` (111 B). Both fallbacks were burned to
# discover what the token already said, and the warm pass recorded the row as the
# generic `head_failed` - which is why five cellbit rows read cold with no
# nameable cause. These two arms are behavioural, not textual: the first proves
# the USHER CALL IS NEVER MADE, the second proves a free VOD is not swept up.
_SUB_ONLY_TOKEN = json.dumps(
    {"authorization": {"forbidden": False}, "chansub": {"restricted_bitrates": [
        "160p30", "360p30", "480p30", "720p60", "audio_only", "chunked",
    ]}}
)


def _token_fixture(monkeypatch, counted, token_value: str):
    def fake_gql(op, hash_, variables, source="auto", **_kw):
        counted["gql"] += 1
        return {"videoPlaybackAccessToken": {"signature": "sig", "value": token_value}}

    monkeypatch.setattr(T, "_gql_persisted", fake_gql)
    with T._VOD_PLAYBACK_CACHE_LOCK:
        T._VOD_PLAYBACK_CACHE.clear()


def test_a_sub_only_vod_raises_before_the_usher_call(counted, monkeypatch):
    _token_fixture(monkeypatch, counted, _SUB_ONLY_TOKEN)

    with pytest.raises(T.TwitchVodUnavailable):
        T.get_vod_playback_sync("https://www.twitch.tv/videos/2882165083")

    assert counted["gql"] == 1, counted
    assert counted["usher"] == 0, counted


def test_a_free_vod_is_not_mistaken_for_sub_only(counted, monkeypatch):
    _token_fixture(monkeypatch, counted, json.dumps({"chansub": {"restricted_bitrates": []}}))

    master, _headers, variants = T.get_vod_playback_sync("https://www.twitch.tv/videos/2924308181")

    assert "usher.ttvnw.net/vod/v2/2924308181.m3u8" in master
    assert len(variants) == 1
    assert counted["usher"] == 1, counted


def test_a_partially_restricted_vod_still_resolves(counted, monkeypatch):
    """The predicate's narrowness, pinned: a hidden TOP tier is not a sub-only VOD."""
    _token_fixture(
        monkeypatch, counted, json.dumps({"chansub": {"restricted_bitrates": ["1080p60"]}})
    )

    master, _headers, _variants = T.get_vod_playback_sync(
        "https://www.twitch.tv/videos/2924308181"
    )

    assert "usher.ttvnw.net" in master
    assert counted["usher"] == 1, counted
