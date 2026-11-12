"""YouTube audio-only trim must not require muxed progressive video."""
from __future__ import annotations

from unittest.mock import patch


def test_resolve_youtube_audio_format_prefers_tagged():
    from services.ytdlp_hls import _resolve_youtube_audio_format

    info = {
        "_preview_audio_format": {"url": "https://x/tagged.m4a", "acodec": "mp4a", "vcodec": "none"},
        "formats": [
            {"url": "https://x/other.m4a", "protocol": "https", "acodec": "mp4a", "vcodec": "none", "abr": 999},
        ],
    }
    assert _resolve_youtube_audio_format(info)["url"] == "https://x/tagged.m4a"


def test_download_hls_clip_audio_only_dash_uses_audio_url():
    from services.ytdlp_hls import _download_hls_clip

    info = {
        "http_headers": {},
        "formats": [
            {
                "url": "https://x/video.mp4",
                "protocol": "https",
                "height": 720,
                "vcodec": "avc1",
                "acodec": "none",
            },
        ],
        "_preview_audio_format": {
            "url": "https://x/audio.m4a",
            "protocol": "https",
            "acodec": "mp4a",
            "vcodec": "none",
        },
    }
    with patch("services.ytdlp_hls.cached_extract_info", return_value=info), patch(
        "services.ytdlp_hls.youtube_preview_ytdl_opts",
        return_value={"cachedir": "/tmp", "_youtube_session": object()},
    ), patch(
        "services.ytdlp_hls._download_progressive_clip",
    ) as prog, patch("services.ytdlp_hls._find_media_format") as find_fmt:
        _download_hls_clip(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "/tmp/out.mp3",
            0.0,
            108.0,
            {"cachedir": "/tmp"},
            audio_only=True,
        )
        prog.assert_called_once()
        assert prog.call_args[0][0] == "https://x/audio.m4a"
        assert prog.call_args[1]["audio_only"] is True
        find_fmt.assert_not_called()


def test_audio_encode_args_follow_the_container():
    """The encoder must never ask ffmpeg to write mp3 into an m4a container.

    Measured 2026-11-10 (lane DM dm-58aef7039a2a94859395): 28 of 30 audio-only
    pulls died at 99 % because the default codec (libmp3lame) was paired with an
    `.m4a` output — ffmpeg exits EINVAL with "Could not find tag for codec mp3 in
    stream #0, codec not currently supported in container". An unnamed codec now
    follows the container, and the impossible pair fails loudly HERE instead of
    inside ffmpeg with a banner for an error message.
    """
    import pytest

    from services.ytdlp_hls import _audio_encode_args

    assert _audio_encode_args(None, "clip.m4a") == ["-vn", "-c:a", "copy"]
    assert _audio_encode_args(None, "clip.mp4") == ["-vn", "-c:a", "copy"]
    assert _audio_encode_args(None, "clip.mp3") == [
        "-vn", "-acodec", "libmp3lame", "-b:a", "192k",
    ]
    assert _audio_encode_args(None, "clip.flac") == ["-vn", "-c:a", "flac"]
    assert _audio_encode_args("copy", "clip.m4a") == ["-vn", "-c:a", "copy"]
    assert _audio_encode_args("flac", "clip.flac") == ["-vn", "-c:a", "flac"]
    assert _audio_encode_args("mp3", "clip.mp3") == [
        "-vn", "-acodec", "libmp3lame", "-b:a", "192k",
    ]
    with pytest.raises(ValueError) as exc:
        _audio_encode_args("mp3", "clip.m4a")
    assert "mp3" in str(exc.value) and ".m4a" in str(exc.value)


def test_keep_partial_output_keeps_real_bytes_only(tmp_path):
    """A failed finalise keeps its bytes; a tiny placeholder is still removed."""
    from services.download_cleanup import delete_partial_output, keep_partial_output

    out = tmp_path / "clip.m4a"
    part = tmp_path / "clip.part"
    part.write_bytes(b"x" * 4096)
    kept = keep_partial_output(str(out))
    assert kept == str(out) + ".partial"
    assert (tmp_path / "clip.m4a.partial").read_bytes() == b"x" * 4096
    assert not part.exists()

    small = tmp_path / "tiny.part"
    small.write_bytes(b"x")
    assert keep_partial_output(str(tmp_path / "tiny.m4a")) is None
    delete_partial_output(str(tmp_path / "tiny.m4a"), output_existed=False)
    assert not small.exists()


def test_keep_partial_output_never_takes_a_sibling_of_the_same_stem(tmp_path):
    """A failing `.m4a` must not rename the finished `.mp3` of the same VOD."""
    from services.download_cleanup import keep_partial_output

    (tmp_path / "same.mp3").write_bytes(b"x" * 8192)      # a finished sibling
    (tmp_path / "same.other.part").write_bytes(b"x" * 8192)  # another download
    (tmp_path / "same.m4a.part").write_bytes(b"x" * 4096)    # this output's own
    kept = keep_partial_output(str(tmp_path / "same.m4a"))
    assert kept == str(tmp_path / "same.m4a") + ".partial"
    assert (tmp_path / "same.mp3").exists()
    assert (tmp_path / "same.other.part").exists()
    assert (tmp_path / "same.m4a.partial").read_bytes() == b"x" * 4096


def test_audio_encode_args_closes_the_flac_and_copy_pairs():
    """Both impossible pairs are refused, not handed to ffmpeg."""
    import pytest

    from services.ytdlp_hls import _audio_encode_args

    assert _audio_encode_args(None, "clip.flac") == ["-vn", "-c:a", "flac"]
    assert _audio_encode_args("copy", "clip.m4a") == ["-vn", "-c:a", "copy"]
    with pytest.raises(ValueError):
        _audio_encode_args("copy", "clip.mp3")
    with pytest.raises(ValueError):
        _audio_encode_args("mp3", "clip.mp4")


def test_drop_kept_partials_removes_only_this_outputs_evidence(tmp_path):
    """A success clears the stale `.partial*` and nothing else.

    The kept file is the previous FAILURE's bytes; once the output is complete
    they are stale, and they must not be confused with a live sibling pull.
    """
    from services.download_cleanup import drop_kept_partials

    out = tmp_path / "vod.m4a"
    out.write_bytes(b"y" * 4096)
    kept = tmp_path / "vod.m4a.partial"
    kept.write_bytes(b"x" * 4096)
    (tmp_path / "vod.m4a.partial.mp4").write_bytes(b"x" * 4096)
    sibling = tmp_path / "vod.mp3"
    sibling.write_bytes(b"x" * 4096)

    drop_kept_partials(str(out))

    assert out.exists()
    assert sibling.exists()
    assert not kept.exists()
    assert not (tmp_path / "vod.m4a.partial.mp4").exists()
