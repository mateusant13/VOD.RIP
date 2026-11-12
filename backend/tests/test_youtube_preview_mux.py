"""YouTube preview muxed-stream policy — no network."""
from services.preview_service import _deduped_progressive_variants, _is_muxed_format
from services.youtube_innertube import _formats_from_adaptive, _streaming_url_formats


def test_adaptive_video_only_has_no_audio_codec():
    streaming = {
        "adaptiveFormats": [{
            "url": "https://cdn.example/v.mp4",
            "mimeType": "video/mp4; codecs=\"avc1.4D401E\"",
            "height": 720,
            "itag": 136,
        }],
    }
    fmt = _formats_from_adaptive(streaming)[0]
    assert fmt["acodec"] == "none"
    assert not _is_muxed_format(fmt)


def test_abr_streaming_url_not_exposed():
    """serverAbrStreamingUrl is SABR — must not be offered as a stream format."""
    from services.youtube_innertube import _is_sabr_stream_url, _streaming_url_formats

    streaming = {
        "serverAbrStreamingUrl": "https://rr1---sn.example.googlevideo.com/videoplayback?itag=18&sabr=1",
        "hlsManifestUrl": "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/master.m3u8",
    }
    assert _is_sabr_stream_url(streaming["serverAbrStreamingUrl"]) is True
    out = _streaming_url_formats(streaming)
    assert len(out) == 1
    assert out[0]["format_id"] == "hls-master"
    assert not _is_muxed_format({"format_id": "abr-muxed", "url": streaming["serverAbrStreamingUrl"], "acodec": "mp4a"})


def test_progressive_variants_skip_video_only():
    info = {
        "formats": [
            {"url": "https://x/v-only.mp4", "protocol": "https", "height": 1080, "vcodec": "avc1", "acodec": "none"},
            {"url": "https://x/mux.mp4", "protocol": "https", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "format_id": "progressive-18"},
        ],
    }
    prog = _deduped_progressive_variants(info)
    assert len(prog) == 1
    assert prog[0]["format_id"] == "progressive-18"


def test_progressive_variants_skip_a_playlist_with_no_protocol():
    """The auth extract's HLS formats carry NO `protocol` and no useful `ext`.

    Measured 2026-10-31 on the owner's instance: one of them entered the
    progressive pool, the session reported kind=progressive, and its
    playback_url served `application/vnd.apple.mpegurl` (2 896 bytes) into a
    <video> - 1 KB twice, then no frame ever (card arm 10 988 ms / NO MEDIA).
    The body, not the label, is what the player receives.
    """
    info = {
        "formats": [
            {
                "url": "https://manifest.googlevideo.com/api/manifest/hls_playlist/expire/1/a/playlist/index.m3u8",
                "height": 720,
                "vcodec": "avc1",
                "acodec": "mp4a",
            },
            {"url": "https://x/mux.mp4", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "format_id": "18"},
        ],
    }
    prog = _deduped_progressive_variants(info)
    assert [f.get("format_id") for f in prog] == ["18"]


def test_innertube_info_keeps_video_only_for_multi_height_preview():
    from services.youtube_innertube import _info_from_player_data

    adaptive = [{
        "url": "https://cdn.example/v-only.mp4",
        "format_id": "137",
        "protocol": "https",
        "height": 1080,
        "vcodec": "avc1",
        "acodec": "none",
    }]
    info = _info_from_player_data({}, "abc", None, None, adaptive_formats=adaptive)
    assert info is not None
    assert info["formats"][0]["height"] == 1080


def test_find_progressive_skips_video_only():
    from services.ytdlp_hls import _find_progressive_format

    info = {
        "formats": [
            {"url": "https://x/v.mp4", "protocol": "https", "height": 1080, "vcodec": "avc1", "acodec": "none"},
            {"url": "https://x/mux.mp4", "protocol": "https", "height": 720, "vcodec": "avc1", "acodec": "mp4a"},
        ],
    }
    fmt = _find_progressive_format(info)
    assert fmt["height"] == 720


def test_progressive_session_never_needs_a_mux():
    """A progressive session must never answer 503 PreviewMuxPending.

    Measured 2026-10-31 on the owner's instance: the ladder's synthesised
    format carries no `acodec`, so `variant_muxed` read {360: False} for a
    tier that IS a single muxed MP4. `_youtube_entry_needs_mux` consulted the
    map, said "needs mux", and every /stream.mp4 answered 503 — twice, 0.5 s
    each, with no mux scheduled that could ever clear the status.
    """
    from services.preview import session as S

    sess = S.PreviewSession(
        session_id="prog0001",
        vod_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        master_url="/api/preview/hls/prog0001/master.m3u8",
        entry_url="https://rr1---sn.example.googlevideo.com/videoplayback?itag=18",
        platform="YouTube",
        kind="progressive",
        variant_entries=[(360, "https://rr1---sn.example.googlevideo.com/videoplayback?itag=18")],
        variant_muxed={360: False},
        preview_audio_url="https://rr1---sn.example.googlevideo.com/videoplayback?itag=140",
    )
    assert S._youtube_entry_needs_mux(sess) is False
    # control: the same map on a DASH session DOES need a mux — the fix must
    # not have disabled the real case.
    sess.kind = "dash"
    assert S._youtube_entry_needs_mux(sess) is True


def test_clip_mux_and_full_mux_never_share_a_cache_key(tmp_path, monkeypatch):
    """A crop-window mux must never be adopted as the whole-VOD media.

    Measured 2026-11-01 (review P2): both wrote `{vid}_{h}_full.mp4`, so a 60 s
    clip previewed at 3600 s and a later whole-VOD preview at the same height
    found each other — the session adopted the clip, advertised the VOD's real
    duration and served 60 s of media starting an hour in.
    """
    from services.preview import session as S

    monkeypatch.setattr(S, "preview_root", lambda: tmp_path, raising=True)
    whole = S._full_mux_cache_path("dQw4w9WgXcQ", 360, 0.0, 0.0)
    clip = S._full_mux_cache_path("dQw4w9WgXcQ", 360, 3600.0, 3660.0)
    assert whole != clip
    assert whole.name == "dQw4w9WgXcQ_360_full.mp4"
    assert clip.name == "dQw4w9WgXcQ_360_c3600000-3660000.mp4"

    # A clip file on disk is invisible to the full-mux reader.
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"\x00" * (S.MIN_VALID_OUTPUT_BYTES + 1))
    sess = S.PreviewSession(
        session_id="trim0001",
        vod_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        master_url="/api/preview/hls/trim0001/master.m3u8",
        entry_url="https://rr1---sn.example.googlevideo.com/videoplayback?itag=18",
        platform="YouTube",
        kind="hls",
        variant_entries=[(360, "https://rr1---sn.example.googlevideo.com/videoplayback?itag=18")],
        variant_muxed={360: True},
        crop_start=3600.0,
        crop_end=3660.0,
    )
    assert S._try_use_full_mux_cache(sess) is None
