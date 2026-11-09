from pathlib import Path

from utils import classify_download_kind, download_kind_dir


class _Opts:
    def __init__(self, folder='D:/Videos', layout='typed'):
        self.download_folder = folder
        self.download_layout = layout


def test_flat_layout_stays_in_root():
    p = download_kind_dir(_Opts(layout='flat'), 'vods')
    assert p == Path('D:/Videos')


def test_typed_layout_uses_subfolder():
    p = download_kind_dir(_Opts(layout='typed'), 'twitch_clips')
    assert p == Path('D:/Videos') / 'Twitch clips'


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
    assert audio_postprocessor(None)["preferredcodec"] == "mp3"
