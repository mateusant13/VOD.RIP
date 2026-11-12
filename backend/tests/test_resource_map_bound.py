"""report.md PS04 (corrected): `resource_map` is bounded by GENERATION, not count.

`_resource_id` mints one entry per segment URL on every rewrite, and a count cap
(`RESOURCE_MAP_MAX_IDS = 512`, oldest-first LRU) traded a memory number for a
user-visible defect. `resource_map` is a FIELD of `PreviewSession`, so the map dies
with the session — it was never a process leak. And a finished (ENDLIST) VOD media
playlist is rewritten once: hls.js keeps those level details and a seek then asks
for that fragment DIRECTLY, without refetching the playlist, so an evicted id is a
404 in the middle of a legitimate seek.

The waste that IS real is the body a rewrite replaces: measured 2026-11-05 in this
tree, re-extracting the same 1 000-segment playlist three times (rotated signed
token) minted 1 000 -> 2 000 -> 3 000 ids for the same 1 000 segments. Ids are now
grouped per playlist url: rewriting a url installs its new body's ids and drops the
ids its previous body minted. Current bodies and the named markers are never
evicted. `RESOURCE_MAP_HARD_CEILING` is a tripwire far above the largest body this
app can serve, and only logs.

Run from the backend directory:
    py -3 -m pytest tests/test_resource_map_bound.py -q -p no:cacheprovider
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import types

import pytest

from services.preview import playlist as P
from services.preview import proxy
from services.preview.playlist import (
    RESOURCE_MAP_HARD_CEILING,
    _proxy_url,
    _rewrite_playlist,
)
from services.preview.session import PreviewSession, _manager, resolve_upstream

BASE_URL = "https://video-weaver.example/vod/1234/480p30/index-dvr.m3u8"
OTHER_URL = "https://video-weaver.example/vod/1234/720p60/index-dvr.m3u8"


def _playlist(count: int, token: str = "A") -> str:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:4",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for i in range(count):
        lines.append("#EXTINF:4.000,")
        lines.append(f"{i}.ts?t={token}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _session(session_id: str = "bound001") -> PreviewSession:
    return PreviewSession(
        session_id=session_id,
        vod_url="https://kick.com/somechannel?vod=1",
        master_url=BASE_URL,
        entry_url=BASE_URL,
        platform="Kick",
    )


def _rid(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def _segment_url(i: int, token: str = "A", *, path: str = "480p30") -> str:
    return f"https://video-weaver.example/vod/1234/{path}/{i}.ts?t={token}"


@contextlib.contextmanager
def _registered(session: PreviewSession):
    """Context manager: make the session resolvable through `resolve_upstream`."""
    with _manager._lock:
        _manager._sessions[session.session_id] = session
    try:
        yield session
    finally:
        with _manager._lock:
            _manager._sessions.pop(session.session_id, None)


def test_a_32k_segment_body_keeps_every_id_and_its_first_segment_resolves():
    """The point of the correction: a long VOD keeps ALL of its ids.

    RED under the count cap: `len(resource_map)` was 512 and the first segment of
    the body resolved to `ValueError: Unknown preview resource` — i.e. every seek
    before the last ~17 minutes of a 29 h VOD was a 404.
    """
    session = _session()
    assert RESOURCE_MAP_HARD_CEILING > 32_000, (
        "the tripwire must sit above the measured 32 000-segment DVR body"
    )

    _rewrite_playlist(_playlist(32_000), session, BASE_URL)

    assert len(session.resource_map) == 32_000, (
        f"resource_map holds {len(session.resource_map)} ids for a 32 000-segment "
        "body: a body is rewritten once and every one of its ids is a legal seek"
    )
    with _registered(session):
        assert resolve_upstream(session.session_id, _rid(_segment_url(0))) == (
            _segment_url(0)
        )
        assert resolve_upstream(session.session_id, _rid(_segment_url(31_999))) == (
            _segment_url(31_999)
        )


def test_a_rewrite_drops_exactly_the_previous_body_of_that_url():
    """Re-extracting a url supersedes ITS previous body and nothing else.

    RED under the count cap: the two bodies shared one FIFO budget, so rewriting
    the 480p body pushed the 720p body's ids out even though that body was never
    rewritten.
    """
    session = _session("bound002")
    _rewrite_playlist(_playlist(40, "A"), session, OTHER_URL)
    other_ids = {_rid(_segment_url(i, "A", path="720p60")) for i in range(40)}
    assert other_ids <= set(session.resource_map)

    _rewrite_playlist(_playlist(1_000, "A"), session, BASE_URL)
    assert len(session.resource_map) == 40 + 1_000
    first_body = {_rid(_segment_url(i, "A")) for i in range(1_000)}

    _rewrite_playlist(_playlist(1_000, "B"), session, BASE_URL)

    assert len(session.resource_map) == 40 + 1_000, (
        "one body per url: the superseded body is gone, the other url's is untouched"
    )
    assert not (first_body & set(session.resource_map)), (
        "ids minted by the previous body of the rewritten url must be dropped"
    )
    assert other_ids <= set(session.resource_map), (
        "another url's current body must never be disturbed"
    )
    for i in range(1_000):
        assert session.resource_map[_rid(_segment_url(i, "B"))] == _segment_url(i, "B")


def test_three_rotations_keep_one_body_per_rotation():
    """The measured waste: 1 000 -> 2 000 -> 3 000 ids for the same segments.

    RED under the count cap: the map held 512 ids pinned at the cap instead of one
    body's 1 000, so the third rotation's body was already partly unresolvable.
    """
    session = _session("bound003")
    for token in ("A", "B", "C"):
        _rewrite_playlist(_playlist(1_000, token), session, BASE_URL)
        assert len(session.resource_map) == 1_000, (
            f"after rotating to {token!r} the map holds "
            f"{len(session.resource_map)} ids for a 1 000-segment body"
        )
        live = {_rid(_segment_url(i, token)) for i in range(1_000)}
        assert set(session.resource_map) == live


def test_the_hard_ceiling_warns_and_names_the_playlist(caplog, monkeypatch):
    """The tripwire fires ONCE, names the url, and does not evict.

    Nothing at the ceiling is evictable: every remaining id belongs to a current
    body, and dropping one is the 404 the generation rule exists to prevent.
    """
    monkeypatch.setattr(P, "RESOURCE_MAP_HARD_CEILING", 10)
    session = _session("bound004")
    caplog.set_level(logging.WARNING, logger="services.preview.playlist")

    _rewrite_playlist(_playlist(40, "A"), session, BASE_URL)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, f"expected one tripwire warning, got {len(warnings)}"
    message = warnings[0].getMessage()
    assert BASE_URL in message, "the warning must name the playlist url it fired on"
    assert "40" in message and "10" in message, (
        "the warning must carry the map size and the ceiling, not just the fact"
    )
    assert len(session.resource_map) == 40, (
        "the tripwire must not truncate: current-body ids are never evicted"
    )

    # A live session refreshes every few seconds; the tripwire must not repeat.
    _rewrite_playlist(_playlist(40, "B"), session, BASE_URL)
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_a_superseded_id_fails_like_an_id_never_minted():
    """Dropping a body must not invent a third outcome for a dead id.

    A superseded id is absent, so `resolve_upstream` raises the same
    `ValueError("Unknown preview resource: ...")` the router turns into a 404.
    """
    session = _session("bound005")
    _rewrite_playlist(_playlist(20, "A"), session, BASE_URL)
    superseded = _rid(_segment_url(0, "A"))
    _rewrite_playlist(_playlist(20, "B"), session, BASE_URL)
    live = _rid(_segment_url(0, "B"))
    never_minted = "deadbeefdeadbeef"

    assert superseded not in session.resource_map
    assert live in session.resource_map

    with _registered(session):
        assert resolve_upstream(session.session_id, live) == _segment_url(0, "B")
        with pytest.raises(ValueError) as superseded_err:
            resolve_upstream(session.session_id, superseded)
        with pytest.raises(ValueError) as unknown_err:
            resolve_upstream(session.session_id, never_minted)

    assert str(superseded_err.value) == f"Unknown preview resource: {superseded}"
    assert str(superseded_err.value) == str(unknown_err.value).replace(
        never_minted, superseded
    ), "a superseded id must fail in the same shape as an id that never existed"


def test_the_synthetic_masters_variant_ids_are_never_dropped():
    """Variant ids are minted with `_proxy_url` and belong to no body.

    They are the URLs the player streams for the whole session, so no rewrite of
    any media playlist — and no tripwire — may take them away.
    """
    session = _session("bound006")
    variant = "https://googlevideo.example/videoplayback?itag=137&sig=A"
    audio = "https://googlevideo.example/videoplayback?itag=140&sig=A"
    session.variant_entries = [(1080, variant)]
    session.preview_audio_url = audio
    for url in (variant, audio):
        _proxy_url(session, url)

    _rewrite_playlist(_playlist(32_000), session, BASE_URL)
    _rewrite_playlist(_playlist(500, "Z"), session, BASE_URL)

    with _registered(session):
        for url in (variant, audio):
            assert session.resource_map[_rid(url)] == url
            assert resolve_upstream(session.session_id, _rid(url)) == url


def test_a_rewrite_that_dies_leaves_the_previous_body_intact(monkeypatch):
    """A body only lands when it is complete.

    The rewritten-size cap and a stalled upstream both raise mid-body; the player
    then keeps resolving the ids it already holds, and the dead attempt mints no
    id at all.
    """
    session = _session("bound007")
    _rewrite_playlist(_playlist(50, "A"), session, BASE_URL)
    previous = dict(session.resource_map)

    real_line = P._rewrite_playlist_line
    calls = {"n": 0}

    def _dies_half_way(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 20:
            raise RuntimeError("rewritten playlist exceeds the byte cap")
        return real_line(*args, **kwargs)

    monkeypatch.setattr(P, "_rewrite_playlist_line", _dies_half_way)
    with pytest.raises(RuntimeError):
        _rewrite_playlist(_playlist(50, "B"), session, BASE_URL)

    assert session.resource_map == previous, (
        "a rewrite that raised must not add or drop a single id"
    )


class _FakeUpstreamBody:
    """Just enough of an upstream response for the streaming rewrite."""

    status_code = 200

    def __init__(self, body: bytes) -> None:
        self._body = body

    def close(self) -> None:
        return None

    def iter_content(self, chunk_size: int = 64 * 1024):
        yield self._body


def test_the_player_facing_streaming_rewrite_installs_the_body():
    """`_fetch_and_rewrite_playlist_streaming` is what serves media playlists.

    It does not go through `_rewrite_playlist` (it rewrites line by line while the
    bytes arrive), so it has to install and supersede bodies itself. If only the
    buffered path did, production would keep every superseded body forever — the
    map would grow exactly as it did before this fix.
    """
    session = _session("bound008")
    for token in ("A", "B"):
        body = _playlist(1_000, token).encode("utf-8")
        deps = types.SimpleNamespace(
            open_upstream=lambda _session, _url, _body=body: _FakeUpstreamBody(_body)
        )

        data, status = proxy._fetch_and_rewrite_playlist_streaming(
            session, BASE_URL, deps=deps
        )

        assert status == 200 and data.lstrip().startswith(b"#EXTM3U")
        assert len(session.resource_map) == 1_000, (
            f"streamed body {token!r} left {len(session.resource_map)} ids"
        )
        assert set(session.resource_map) == {
            _rid(_segment_url(i, token)) for i in range(1_000)
        }
