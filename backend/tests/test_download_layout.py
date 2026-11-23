from pathlib import Path

from utils import classify_download_kind, download_kind_dir, downloads_root


class _Opts:
    def __init__(self, folder='D:/Videos', layout='typed'):
        self.download_folder = folder
        self.download_layout = layout


def test_flat_layout_stays_in_the_single_app_root():
    p = download_kind_dir(_Opts(layout='flat'), 'vods')
    assert p == Path('D:/Videos') / 'vodrip-downloads'


def test_all_clip_kinds_share_one_folder():
    # Owner 2026-11-23: cuts, clips and Twitch clips are one subfolder.
    expected = Path('D:/Videos') / 'vodrip-downloads' / 'Clips'
    for kind in ('cuts', 'clips', 'twitch_clips'):
        assert download_kind_dir(_Opts(layout='typed'), kind) == expected


def test_resolving_a_fresh_folder_creates_nothing(tmp_path):
    opts = _Opts(folder=str(tmp_path))
    root = downloads_root(opts)
    # The harness pre-creates VOD.RIP in tmp_path; only NEW folders fail this.
    before = set(tmp_path.iterdir())
    for layout in ('typed', 'flat'):
        opts.download_layout = layout
        for kind in ('vods', 'cuts', 'clips', 'twitch_clips', 'live', 'audio', 'chat'):
            download_kind_dir(opts, kind)
    assert not root.exists()
    assert set(tmp_path.iterdir()) == before


def test_classify_twitch_clip_url():
    assert classify_download_kind(
        'https://clips.twitch.tv/PrettyClip', 'clip', None, None, 30,
    ) == 'twitch_clips'


def test_classify_trim_as_cut():
    assert classify_download_kind(
        'https://www.twitch.tv/videos/1', 'video', 10, 40, 3600,
    ) == 'cuts'


def test_classify_full_vod():
    assert classify_download_kind(
        'https://www.twitch.tv/videos/1', 'video', 0, 3600, 3600,
    ) == 'vods'


def test_audio_codec_selects_the_extension_and_refuses_unknown():
    """audio_only used to be a single hardcoded mp3 192k re-encode.

    A source-separation corpus cannot undo that second generation, so the
    request gained `audio_codec`: "copy" is an AAC stream copy into .m4a (no
    re-encode at all), "flac" is lossless, "mp3" keeps the historical default.
    Measured on a real 6 s Twitch crop (2542915422): copy wrote AAC 128 kbps,
    i.e. the source bitrate untouched; flac wrote FLAC; mp3 wrote 192 kbps.
    """
    from models.schemas import DownloadRequest
    from services.audio_format import audio_postprocessor

    assert DownloadRequest(url="u").audio_codec is None
    assert DownloadRequest(url="u", audio_codec=" COPY ").audio_codec == "copy"
    try:
        DownloadRequest(url="u", audio_only=True, audio_codec="ogg")
    except Exception:
        pass
    else:  # pragma: no cover - a silent fallback would hand back a lossy file
        raise AssertionError("an unknown audio_codec must be refused, not downgraded")

    # The stream-copy branch is the whole point: m4a + AAC source == `-c:a copy`
    # inside yt-dlp's FFmpegExtractAudioPP, so no second generation happens.
    assert audio_postprocessor("copy")["preferredcodec"] == "m4a"
    assert audio_postprocessor("flac")["preferredcodec"] == "flac"
    # Owner request 2026-11-11: the default is `copy` (zero generations), NOT a
    # 192k mp3 re-encode. An omitted codec must resolve to the source itself.
    assert audio_postprocessor(None)["preferredcodec"] == "m4a"
    assert audio_postprocessor(None).get("preferredquality") is None

    # The catalog is enumerable and marks exactly one default.
    from services.audio_format import (
        AUDIO_CODEC_EXT,
        DEFAULT_AUDIO_CODEC,
        audio_formats_catalog,
        audio_output_ext,
        resolve_audio_codec,
    )

    catalog = audio_formats_catalog()
    assert [row["id"] for row in catalog] == [
        "copy", "aac", "opus", "mp3", "flac",
    ]
    assert [row["id"] for row in catalog if row["default"]] == [DEFAULT_AUDIO_CODEC] == ["copy"]
    for row in catalog:
        assert row["ffmpeg"].startswith("-vn ")
        assert AUDIO_CODEC_EXT[row["id"]] == row["container"]

    # Every option's ffmpeg shape (the yt-dlp postprocessor spelling that
    # produces it), pinned so a future edit cannot silently re-encode into the
    # lossless slot or drop the bitrate the catalog advertises.
    assert audio_postprocessor("aac") == {
        "key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "256",
    }
    assert audio_postprocessor("opus") == {
        "key": "FFmpegExtractAudio", "preferredcodec": "opus", "preferredquality": "160",
    }
    assert audio_postprocessor("mp3") == {
        "key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0",
    }

    # Container per codec, and the default for an audio-only download that
    # omits the field (the UI sends only `audio_only: true`).
    assert audio_output_ext(True, None) == "m4a"
    assert audio_output_ext(True, "opus") == "opus"
    assert audio_output_ext(True, "flac") == "flac"
    assert audio_output_ext(False, "copy") == "mp4"
    assert resolve_audio_codec("OPUS") == "opus"
    assert resolve_audio_codec("") == "copy"

    # ONE ffmpeg table: every path that extracts audio reads it. Pinned because
    # a second hand-written table in ytdlp_hls drifted and wrote libmp3lame into
    # a .opus container (EINVAL -22, measured 2026-11-11).
    from services.audio_format import audio_ffmpeg_args

    assert audio_ffmpeg_args("copy", "x.m4a") == ["-vn", "-c:a", "copy"]
    assert audio_ffmpeg_args("opus", "x.opus") == ["-vn", "-c:a", "libopus", "-b:a", "160k"]
    assert audio_ffmpeg_args("aac", "x.m4a") == ["-vn", "-c:a", "aac", "-b:a", "256k"]
    assert audio_ffmpeg_args("mp3", "x.mp3") == ["-vn", "-c:a", "libmp3lame", "-q:a", "0"]
    # an omitted codec follows the OUTPUT CONTAINER (the m4a passthrough case)
    assert audio_ffmpeg_args(None, "x.m4a") == ["-vn", "-c:a", "copy"]
    assert audio_ffmpeg_args(None, "x.opus") == ["-vn", "-c:a", "libopus", "-b:a", "160k"]
    assert audio_ffmpeg_args(None, "x.mp3") == ["-vn", "-c:a", "libmp3lame", "-q:a", "0"]

    from services.ytdlp_hls import _audio_encode_args

    assert _audio_encode_args("copy", "x.m4a") == ["-vn", "-c:a", "copy"]
    assert _audio_encode_args("opus", "x.opus") == ["-vn", "-c:a", "libopus", "-b:a", "160k"]
    try:
        _audio_encode_args("mp3", "x.m4a")
    except ValueError:
        pass
    else:  # pragma: no cover - mp3 cannot live in an MP4-family container
        raise AssertionError("mp3 into .m4a must be refused before ffmpeg runs")

    # The wire: the catalog route answers the same list, default included.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.downloads import router as downloads_router

    app = FastAPI()
    app.include_router(downloads_router)
    body = TestClient(app).get("/api/audio_formats").json()
    assert body["default"] == "copy"
    assert [row["id"] for row in body["formats"]] == [row["id"] for row in catalog]
    assert all("tradeoff" in row and row["tradeoff"] for row in body["formats"])
