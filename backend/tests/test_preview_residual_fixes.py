from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def test_m3u8_map_is_preserved_for_fmp4_segments():
    from services import ytdlp_hls

    class Response:
        # `body_text` (services/http_body.py) decodes `resp.content` as UTF-8 and
        # never reads `.text`; a fake that only sets `.text` decodes to "" and the
        # playlist parses as empty, so the test failed on "No HLS media playlist
        # found" instead of on its own assertions. Keep the body on `.content` -
        # that is the attribute the production seam consumes.
        content = "\n".join(
            [
                "#EXTM3U",
                '#EXT-X-MAP:URI="init.mp4"',
                "#EXTINF:4,",
                "chunk-0.m4s",
            ]
        ).encode("utf-8")

        def raise_for_status(self):
            return None

    # The seam is the module's pooled client, not `requests.get`: ytdlp_hls
    # fetches both the variant check and the media playlist through
    # `_SEGMENT_HTTP` (a module-level Session, src: ytdlp_hls.py:1882/1950).
    # Patching `requests.get` here intercepted nothing and the test reached the
    # real network, failing on DNS for cdn.example.test instead of on the
    # assertion it exists for.
    with patch.object(ytdlp_hls._SEGMENT_HTTP, "get", return_value=Response()):
        segments, info = ytdlp_hls._parse_m3u8(
            "https://cdn.example.test/path/media.m3u8", {}, 720
        )

    assert info["init_url"] == "https://cdn.example.test/path/init.mp4"
    assert segments == [
        {"duration": 4.0, "url": "https://cdn.example.test/path/chunk-0.m4s"}
    ]


def test_twitch_refresh_updates_urls_and_invalidates_rewrites():
    from services.preview import hls
    from services.preview.session import PreviewSession

    session = PreviewSession(
        session_id="a" * 16,
        vod_url="https://www.twitch.tv/videos/123",
        master_url="https://old.example/master.m3u8",
        entry_url="https://old.example/old.m3u8",
        platform="Twitch",
        allowed_hosts={"old.example"},
    )
    hls._playlist_cache(session)["stale"] = (b"old", 0.0)
    fresh = "https://new.example/720.m3u8"
    with patch(
        "services.twitch_gql_service.get_vod_playback_sync",
        return_value=(
            "https://new.example/master.m3u8",
            {"Authorization": "fresh"},
            [{"height": 720, "url": fresh}],
        ),
    ):
        assert hls._twitch_refresh_and_remap(
            session, "https://old.example/old.m3u8"
        ) == fresh

    assert session.master_url == "https://new.example/master.m3u8"
    assert session.entry_url == fresh
    assert session.http_headers == {"Authorization": "fresh"}
    assert session.allowed_hosts == {"new.example"}
    assert session.rewritten_playlists == {}


def test_preview_session_registry_restores_and_resolves(tmp_path, monkeypatch):
    from services.preview import session as preview_session

    monkeypatch.setattr(preview_session, "preview_root", lambda: Path(tmp_path))
    manager = preview_session.PreviewManager()
    restored_id = "b" * 16
    original = preview_session.PreviewSession(
        session_id=restored_id,
        vod_url="https://www.twitch.tv/videos/456",
        master_url="https://old.example/master.m3u8",
        entry_url="https://old.example/720.m3u8",
        platform="Twitch",
        cache_dir=Path(tmp_path) / restored_id,
        kind="hls",
        crop_start=3.0,
        crop_end=9.0,
        prefer_height=720,
    )
    with manager._lock:
        manager._sessions[restored_id] = original
    manager._persist_sessions()

    recovered = preview_session.PreviewManager()
    with patch.object(
        preview_session,
        "resolve_stream_info",
        return_value=(
            "https://new.example/master.m3u8",
            {"Referer": "https://twitch.tv/"},
            "Twitch",
            [{"height": 720, "url": "https://new.example/720.m3u8"}],
            "hls",
            None,
        ),
    ):
        session = recovered.get_session(restored_id)

    assert session is not None
    assert session.needs_recovery is False
    assert session.entry_url == "https://new.example/720.m3u8"
    assert session.crop_start == 3.0 and session.crop_end == 9.0


def test_the_playlist_cache_refuses_a_body_over_its_byte_budget():
    """A non-playlist body is REFUSED, not pinned for the session's life.

    `_MAX_PLAYLIST_CACHE_BYTES` (session.py) bounds the rewritten cache because
    an MP4 answered at a master URL used to be stored like any other body, and
    every distinct URL kept its bytes for the life of the session - an
    unbounded resident set per session, the shape of a multi-GB RSS. The
    refusal is the guard, so this arm freezes both halves: the verdict AND the
    cache a refusal leaves untouched, plus the one-byte-under case that proves
    the bound is a budget rather than a blanket refusal.
    """
    from services.preview import session as S

    s = SimpleNamespace(session_id="c" * 16, platform="Twitch")
    url = "https://edge/vod/mp4-answered-at-a-master-url.m3u8"
    ceiling = S._MAX_PLAYLIST_CACHE_BYTES
    oversized = b"#EXTM3U\n" + b"#" * ceiling

    assert S._cache_playlist(s, url, oversized, 1_000.0) is False
    assert url not in S._playlist_cache(s), "a refused body must not be pinned"

    # Exactly at the budget still stores; only OVER it is refused.
    fits = oversized[:ceiling]
    assert S._cache_playlist(s, url, fits, 1_000.0) is True
    assert S._playlist_cache(s)[url][0] == fits


def test_a_refreshed_youtube_session_aliases_every_id_the_player_already_holds():
    """A YouTube re-resolve must re-point the LEVEL ids, not just the entry.

    Measured 2026-11-26 on the live lane: media-playlist id `49d0e8bf911867b9`
    (a `manifest.googlevideo.com` index) answered 502 at 18:48:48, 18:49:16 and
    18:49:18 while a re-resolved id served the same playlist 622 B in 438 ms.
    `_remap_youtube_url_after_refresh` only answers when the failed URL is one
    of the NEW variant entries, and the streaming playlist path re-points
    nothing, so the id the player reloads by stayed pinned to a spent
    signature and every retry asked the same dead URL.

    The invariant this arm freezes: after a live YouTube re-resolve, the digest
    of EVERY old variant URL (and of the old entry) resolves to the fresh URL.
    """
    import hashlib

    from services.preview import session as S

    OLD_ENTRY = "https://manifest.googlevideo.com/api/manifest/hls_variant/old-entry"
    OLD_720 = "https://manifest.googlevideo.com/api/manifest/hls_playlist/old-720"
    OLD_480 = "https://manifest.googlevideo.com/api/manifest/hls_playlist/old-480"
    NEW_ENTRY = "https://manifest.googlevideo.com/api/manifest/hls_variant/new-entry"
    NEW_720 = "https://manifest.googlevideo.com/api/manifest/hls_playlist/new-720"
    NEW_480 = "https://manifest.googlevideo.com/api/manifest/hls_playlist/new-480"

    session = SimpleNamespace(
        session_id="a" * 16,
        platform="YouTube",
        kind="hls",
        is_live=True,
        dash_window_hls=False,
        entry_url=OLD_ENTRY,
        variant_entries=[(720, OLD_720), (480, OLD_480)],
        preview_audio_url="",
        resource_map={},
        vod_url="https://youtube.com/watch?v=x",
    )

    def _refresh(sess, prefer_height=720):
        sess.entry_url = NEW_ENTRY
        sess.variant_entries = [(720, NEW_720), (480, NEW_480)]

    with patch.object(S, "_refresh_youtube_preview_urls", _refresh):
        new_url = S._youtube_refresh_and_remap(session, OLD_720)

    rid = lambda u: hashlib.sha256(u.encode()).hexdigest()[:16]  # noqa: E731
    assert session.resource_map[rid(OLD_720)] == NEW_720
    assert session.resource_map[rid(OLD_480)] == NEW_480
    assert session.resource_map[rid(OLD_ENTRY)] == NEW_ENTRY
    # `_remap_youtube_url_after_refresh` answers for the failed rung by height.
    assert new_url == NEW_720


def test_the_playlist_cache_never_holds_text():
    """The cache is BYTES; a `str` seed answered the player a bare 502.

    Measured 2026-11-26 on the live lane: YouTube media-playlist id
    `3f54ccdd7de18599` answered 502 three times (19:15:49, 19:16:26, 19:16:29)
    while the same session's other level ids served 622 B in 422 ms. The cause
    was `session.py`'s live warm seeding `_cache_playlist(..., _rewrite_playlist(...))`
    — TEXT — and `_live_stale_rung` then calling `.decode()` on the cached value:
    `AttributeError: 'str' object has no attribute 'decode'`.

    Both halves are frozen here: the writer coerces, and a seeded `str` still
    reads back as bytes (the exact sequence that 502'd).
    """
    from services.preview import session as S

    s = SimpleNamespace(session_id="b" * 16, platform="Twitch")
    url = "https://edge/live/index.m3u8"
    body = "#EXTM3U\n#EXTINF:2,\nresource?id=aa\n"

    assert S._cache_playlist(s, url, body, 1_000.0) is True
    stored = S._playlist_cache(s)[url][0]
    assert isinstance(stored, bytes), "the cache must never hold text"
    assert stored == body.encode("utf-8")
    # The reader that crashed: a `.decode()` on the cached value must work.
    assert stored.decode("utf-8").startswith("#EXTM3U")
