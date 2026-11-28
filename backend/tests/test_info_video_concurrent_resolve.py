"""/api/info/video resolve scheduling.

The paste path answers from InnerTube, and pays yt-dlp only when InnerTube
cannot answer at all.

Why this and not the older "extract first, then enrich" overlap (measured
2026-10-30, `url:card` arm of scripts/verify-live-preview-3s.mjs): pasting
`watch?v=aqz-KE-bpKQ` and pressing Enter answered in 12409 ms, of which
11208 ms was the yt-dlp player extract, while the merged InnerTube resolve
answered the same video in 2471-3293 ms carrying every field VideoInfo has.
So the contract asserted here is: a successful paste runs EXACTLY ONE resolve,
and it is the fast one.
"""

from __future__ import annotations

import asyncio

import pytest

from services import ytdlp_download as yd
from services import ytdlp_guard
from services import youtube_innertube as it


WATCH = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _formats(prefix: str, heights: list[int]) -> list[dict]:
    return [
        {
            "format_id": f"{prefix}{h}",
            "url": f"https://example.invalid/{prefix}{h}.mp4",
            "protocol": "https",
            "height": h,
            "ext": "mp4",
            "vcodec": "avc1.4d401f",
            "acodec": "mp4a.40.2",
            "tbr": 1000 + h,
        }
        for h in heights
    ]


@pytest.fixture
def _scratch(monkeypatch, tmp_path):
    monkeypatch.setattr(yd, "_get_cache_dir", lambda: tmp_path)
    # WS-4's original-title preference would otherwise hit the network.
    monkeypatch.setattr("services.youtube_innertube.innertube_original_meta", lambda *a, **k: None)
    return tmp_path


def _recording(monkeypatch, *, inner: dict | None, extract: dict | None = None):
    """Wire both resolves to record their calls; return the call log."""
    calls: list[str] = []

    def _enrich(*_a, **k):
        # the paste path asks as a USER (the rate governor must not queue it)
        assert k.get("source") == "user", k.get("source")
        calls.append("innertube")
        return dict(inner) if inner is not None else None

    def _extract(*_a, **_k):
        calls.append("ytdlp")
        if extract is None:
            raise AssertionError("yt-dlp must not run when InnerTube answered")
        return dict(extract)

    monkeypatch.setattr("services.youtube_innertube.innertube_extract_info", _enrich)
    monkeypatch.setattr("services.ytdlp_hls.cached_extract_info", _extract)
    return calls


def test_a_usable_innertube_row_never_pays_the_ytdlp_extract(_scratch, monkeypatch):
    """The whole point: one resolve, and it is the 2.5 s one, not the 11 s one."""
    calls = _recording(
        monkeypatch,
        inner={
            "id": "dQw4w9WgXcQ",
            "title": "InnerTube answered",
            "duration": 212,
            "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/sddefault.jpg",
            "uploader": "u",
            "formats": _formats("r", [2160, 1440, 1080, 720, 480, 360]),
        },
    )

    info = asyncio.run(yd.get_video_info(WATCH))

    assert calls == ["innertube"]
    assert info.title == "InnerTube answered"
    assert info.thumbnail.endswith("sddefault.jpg")
    # the full ladder survives, so the size estimate has every tier to price
    assert info.qualities == ["2160p", "1440p", "1080p", "720p", "480p", "360p"]


@pytest.mark.parametrize(
    "inner",
    [
        None,  # every client failed
        {"id": "dQw4w9WgXcQ", "title": "no formats", "duration": 212, "formats": []},
        {"id": "dQw4w9WgXcQ", "duration": 212, "formats": _formats("r", [360])},
    ],
    ids=["none", "no-formats", "no-title"],
)
def test_an_unusable_innertube_row_falls_back_to_ytdlp(_scratch, monkeypatch, inner):
    calls = _recording(
        monkeypatch,
        inner=inner,
        extract={
            "id": "dQw4w9WgXcQ",
            "title": "yt-dlp answered",
            "duration": 212,
            "upload_date": "20091025",
            "formats": _formats("e", [360]),
        },
    )

    info = asyncio.run(yd.get_video_info(WATCH))

    assert calls == ["innertube", "ytdlp"]
    assert info.title == "yt-dlp answered"
    assert info.qualities == ["360p"]


def test_innertube_failure_does_not_lose_the_request(_scratch, monkeypatch):
    """_enrich swallows its own exceptions; the paste still answers."""
    calls = _recording(
        monkeypatch,
        inner=None,
        extract={
            "id": "dQw4w9WgXcQ",
            "title": "First",
            "duration": 212,
            "formats": _formats("e", [360]),
        },
    )

    info = asyncio.run(yd.get_video_info(WATCH))

    assert calls == ["innertube", "ytdlp"]
    assert info.id == "dQw4w9WgXcQ"


def test_both_resolves_failing_still_raises(_scratch, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("Sign in to confirm you're not a bot")

    monkeypatch.setattr("services.youtube_innertube.innertube_extract_info", lambda *_a, **_k: None)
    monkeypatch.setattr("services.ytdlp_hls.cached_extract_info", boom)
    with pytest.raises(RuntimeError, match="not a bot"):
        asyncio.run(yd.get_video_info(WATCH))


def _short_video_case(monkeypatch, *, row: dict):
    """Run get_video_info with a fixed row-probe spy; return (info, probe_calls)."""
    calls: list[float] = []
    monkeypatch.setattr(
        "services.youtube_innertube.innertube_extract_info", lambda *_a, **_k: dict(row)
    )

    def probe(*_a, **_k):
        calls.append(1)
        return {"duration": 44}

    monkeypatch.setattr("services.youtube_innertube.innertube_video_row_metadata", probe)
    result = asyncio.run(yd.get_video_info(WATCH))
    return result, calls


def test_a_row_carrying_its_own_date_skips_the_row_reprobe(_scratch, monkeypatch):
    """<90s used to cost a second InnerTube round trip. A row that already
    carries microformat dates makes the probe pure waste."""
    _, calls = _short_video_case(
        monkeypatch,
        row={
            "id": "dQw4w9WgXcQ",
            "title": "Short",
            "duration": 42,
            "upload_date": "20260708",
            "formats": _formats("r", [360]),
        },
    )
    assert calls == [], "row metadata re-probe must not run when a date is known"


def test_row_reprobe_still_runs_when_nothing_knows_the_date(_scratch, monkeypatch):
    result, calls = _short_video_case(
        monkeypatch,
        row={
            "id": "dQw4w9WgXcQ",
            "title": "Short",
            "duration": 42,
            "formats": _formats("r", [360]),
        },
    )
    assert len(calls) == 1
    assert result.duration == 44


def test_long_videos_never_reprobe_the_row(_scratch, monkeypatch):
    _, calls = _short_video_case(
        monkeypatch,
        row={
            "id": "dQw4w9WgXcQ",
            "title": "Long",
            "duration": 3600,
            "formats": _formats("r", [360]),
        },
    )
    assert calls == []


def test_non_youtube_submits_exactly_one_executor_job(monkeypatch, tmp_path):
    """The InnerTube path is YouTube-only — a Twitch click must not pay an
    extra (useless) executor submit."""
    from deps import INFO_EXECUTOR

    class Recorder:
        def __init__(self, inner):
            self.inner = inner
            self.calls = []

        def submit(self, fn, *a, **k):
            self.calls.append(getattr(fn, "__name__", repr(fn)))
            return self.inner.submit(fn, *a, **k)

    rec = Recorder(INFO_EXECUTOR)
    monkeypatch.setattr("deps.INFO_EXECUTOR", rec)
    monkeypatch.setattr(yd, "_get_cache_dir", lambda: tmp_path)

    class FakeYdl:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            return {
                "id": "2833943352",
                "title": "T",
                "duration": 100,
                "platform": "twitch",
                "formats": _formats("t", [720]),
            }

    # the guard MODULE is the one process-wide seam; the consumer attribute is
    # not (see backend/tests/test_guard_binding_seam.py)
    monkeypatch.setattr(ytdlp_guard, "guarded_youtube_dl", lambda opts, **_control: FakeYdl())
    monkeypatch.setattr("services.ytdlp_ffmpeg._ytdlp_engine_opts", lambda: {})

    info = asyncio.run(yd.get_video_info("https://www.twitch.tv/videos/2833943352"))
    # NAME the two submits instead of counting them: the cache prelude (a real
    # filesystem walk, moved off the loop on 2026-11-28) belongs here, and a
    # third submit — the useless InnerTube resolve this arm exists to refuse —
    # still fails the sequence.
    assert rec.calls == ["_cache_prelude", "_extract"], rec.calls
    assert info.platform == "Twitch"
