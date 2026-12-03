"""Deterministic tests for the gallery stitch engine.

Network and ffmpeg are stubbed ONLY at the two boundary callables; the windows,
SQLite cache, chapter timeline, receipt and typed refusals are the real code.
No ``object.__new__``, no sleeps, no live media.
"""
from __future__ import annotations

import json
import os

for _var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_var, "2")

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from services import stitch  # noqa: E402


def _event(video_id: str, start: float, end: float, **extra) -> dict:
    ev = {
        "platform": "twitch",
        "video_id": video_id,
        "start_sec": start,
        "end_sec": end,
        "wall_ts": "2026-11-30T01:02:03Z",
        "source": "chat",
        "snippet": f"fato {video_id} {int(start)}",
        "score": 0.5,
    }
    ev.update(extra)
    return ev


def _media_resolver(calls: list):
    """Boundary stub: writes a deterministic stand-in for a trimmed VOD file."""

    def resolve(event: dict, window: dict, output_path: str, quality: str) -> str:
        calls.append({
            "video_id": event["video_id"],
            "start": window["start"],
            "end": window["end"],
            "quality": quality,
            "output_path": str(output_path),
        })
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stub-mp4")
        return str(path)

    return resolve


def _ffmpeg_runner(cmds: list):
    """Boundary stub: records the argv and creates the output ffmpeg promised."""

    def run(cmd: list) -> int:
        cmds.append([str(part) for part in cmd])
        out = Path(str(cmd[-1]))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"stub-encoded")
        return 0

    return run

def _run(events, root, *, resolver=None, runner=None, **kwargs):
    calls: list = []
    cmds: list = []
    use_real_resolver = kwargs.pop("_use_real_resolver", False)
    resolver_arg = (
        None if use_real_resolver
        else (resolver if resolver is not None else _media_resolver(calls))
    )
    payload = stitch.stitch_events(
        events,
        out_root=root,
        gallery_id=kwargs.pop("gallery_id", "g1"),
        resolver=resolver_arg,
        runner=runner if runner is not None else _ffmpeg_runner(cmds),
        ffmpeg_exe="ffmpeg",
        **kwargs,
    )
    return payload, calls, cmds


def test_segments_are_padded_clamped_merged_and_capped(tmp_path):
    events = [
        _event("111", 10, 40),
        _event("111", 35, 90, score=0.8),
        _event("uuid-222", 3610, 3700, platform="kick"),
    ]
    payload, calls, _ = _run(events, tmp_path / "gallery", pad=30.0)

    assert [(s["platform"], s["video_id"], s["start"], s["end"]) for s in payload["segments"]] == [
        ("twitch", "111", 0.0, 120.0),
        ("kick", "uuid-222", 3580.0, 3730.0),
    ]
    assert len(payload["segments"][0]["events"]) == 2
    assert [c["start"] for c in calls] == [0.0, 3580.0]

    with pytest.raises(stitch.StitchLimitExceeded) as refused:
        _run(
            [_event("a", 100, 200), _event("b", 1000, 1100)],
            tmp_path / "limits",
            max_segments=1,
        )
    assert refused.value.code == "limit_exceeded"


def test_requested_hour_titles_are_written_to_manifest(tmp_path, monkeypatch):
    from services import hour_titles

    def generate(chapters, *, extractive):
        assert extractive is True
        assert [chapter["hour"] for chapter in chapters] == [1]
        assert chapters[0]["events"][0]["video_id"] == "v1"
        return ["A faca reaparece"]

    monkeypatch.setattr(hour_titles, "generate_hour_titles", generate)
    payload, _, _ = _run([_event("v1", 100, 140)], tmp_path / "gallery", titles=True)
    saved = json.loads(Path(payload["chapters_path"]).read_text(encoding="utf-8"))
    assert saved["narrative"][0]["title"] == "A faca reaparece"
    assert saved["narrative"][0]["title_source"] == "lfm2.5"
    assert saved["chapters"][0]["title_source"] == "events-fallback"


def test_source_narrative_groups_vod_hours_and_maps_montage_time(tmp_path, monkeypatch):
    from services import hour_titles

    calls = []

    def generate(rows, *, extractive):
        assert extractive is True
        rows = list(rows)
        calls.append([row["events"][0]["video_id"] for row in rows])
        assert all("snippets" in row["events"][0] for row in rows)
        return [f"Título {row['hour']}" for row in rows]

    monkeypatch.setattr(hour_titles, "generate_hour_titles", generate)
    events = [
        _event("vod-a", 100, 120, snippets=["primeiro trecho"]),
        _event("vod-a", 3700, 3720, snippets=["segunda hora"]),
        # This VOD's source clock starts earlier, but the independent VOD
        # identity must not merge its hour with vod-a's hour zero.
        _event("vod-b", 10, 30, snippets=["outro VOD"]),
    ]
    payload, _, _ = _run(events, tmp_path / "gallery", pad=0, titles=True)

    narrative = payload["narrative"]
    assert [(item["platform"], item["video_id"], item["source_hour"]) for item in narrative] == [
        ("twitch", "vod-b", 0),
        ("twitch", "vod-a", 0),
        ("twitch", "vod-a", 1),
    ]
    assert [item["start_sec"] for item in narrative] == [0.0, 20.0, 40.0]
    assert [item["title_source"] for item in narrative] == ["lfm2.5"] * 3
    assert [item["events"][0]["snippets"] for item in narrative] == [
        ["outro VOD"], ["primeiro trecho"], ["segunda hora"],
    ]
    assert calls == [["vod-b"], ["vod-a", "vod-a"]]

    saved = json.loads(Path(payload["chapters_path"]).read_text(encoding="utf-8"))
    assert saved["narrative"] == narrative
    assert saved["chapters"] == payload["chapters"]


def test_legacy_stitch_has_empty_narrative(tmp_path):
    payload, _, _ = _run([_event("vod", 100, 120)], tmp_path / "gallery")
    saved = json.loads(Path(payload["chapters_path"]).read_text(encoding="utf-8"))
    assert payload["narrative"] == []
    assert saved["narrative"] == []


def test_source_narrative_lfm_limit_keeps_explicit_fallbacks(monkeypatch):
    from services import hour_titles

    monkeypatch.setattr(hour_titles, "generate_hour_titles", lambda rows, **_: ["LFM"] * len(rows))
    narrative = [
        {
            "platform": "twitch", "video_id": "vod", "source_hour": hour,
            "start_sec": float(hour), "title": "", "title_source": "events-fallback",
            "events": [_event("vod", hour * 3600 + 1, hour * 3600 + 2, snippet=f"evento {hour}")],
        }
        for hour in range(hour_titles.MAX_CHAPTERS + 1)
    ]
    stitch._title_source_narrative(narrative)

    assert len(narrative) == hour_titles.MAX_CHAPTERS + 1
    assert narrative[hour_titles.MAX_CHAPTERS - 1]["title_source"] == "lfm2.5"
    assert narrative[-1]["title"] == f"evento {hour_titles.MAX_CHAPTERS}"
    assert narrative[-1]["title_source"] == "events-fallback-limit"


def test_hour_chapters_thumbnails_and_stream_copy_are_real_output(tmp_path):
    root = tmp_path / "gallery"
    events = [_event("v1", 100, 3700), _event("v2", 5000, 5100, platform="youtube")]
    payload, _, cmds = _run(events, root)

    chapters = payload["chapters"]
    assert [(c["hour"], c["start_sec"], c["end_sec"]) for c in chapters] == [
        (1, 0.0, 3600.0),
        (2, 3600.0, payload["total_sec"]),
    ]
    assert [len(c["events"]) for c in chapters] == [1, 1]
    assert [c["thumbnail"] for c in chapters] == [
        "thumbs/g1_h1.jpg", "thumbs/g1_h2.jpg",
    ]
    for chapter in chapters:
        assert len(chapter["title"]) <= 90
        assert (root / "g1" / chapter["thumbnail"]).is_file()

    concat = [c for c in cmds if "-f" in c and "concat" in c]
    assert len(concat) == 1
    assert concat[0][-1] == str(root / "g1" / "video.mp4")
    assert "-c" in concat[0] and "copy" in concat[0]
    thumbs = [c for c in cmds if "-frames:v" in c]
    assert len(thumbs) == 2
    assert (root / "g1" / "video.mp4").is_file()

    saved = __import__("json").loads((root / "g1" / "chapters.json").read_text("utf8"))
    assert saved["chapters"] == chapters
    assert saved["codec_mode"] == "copy"


def test_missing_clip_hint_still_stitches_and_clip_hint_adds_weight(tmp_path):
    events = [
        _event("no-clip", 100, 200, score=0.9),
        _event("with-clip", 300, 400, score=0.1, clip={"id": "c1", "url": "https://x/clip"}),
    ]
    payload, calls, _ = _run(events, tmp_path / "gallery")
    assert len(calls) == 2
    assert (tmp_path / "gallery" / "g1" / "video.mp4").is_file()
    assert payload["chapters"][0]["title"].startswith("fato with-clip")


def test_no_media_refuses_typed_and_writes_no_video(tmp_path):
    root = tmp_path / "gallery"

    def no_media(event, window, output_path, quality):
        return None

    with pytest.raises(stitch.NoMediaError) as refused:
        stitch.stitch_events(
            [_event("gone", 10, 20)], out_root=root, gallery_id="g1",
            resolver=no_media, runner=_ffmpeg_runner([]), ffmpeg_exe="ffmpeg",
        )
    assert refused.value.code == "no_media"
    assert not (root / "g1" / "video.mp4").exists()

    with pytest.raises(stitch.NoMediaError):
        _run([], root)


def test_sqlite_cache_keyed_by_video_window_quality(tmp_path):
    root = tmp_path / "gallery"
    key = stitch.cache_key("v1", 100.0, 170.0, "720p")
    assert key == stitch.cache_key("v1", 100.0, 170.0, "720p")
    assert key != stitch.cache_key("v1", 100.0, 170.0, "360p")

    _, first_calls, _ = _run([_event("v1", 130, 140)], root, quality="720p", gallery_id="run")
    assert len(first_calls) == 1
    _, second_calls, _ = _run([_event("v1", 130, 140)], root, quality="720p", gallery_id="run")
    assert second_calls == []

    db = root / "stitch-cache.sqlite3"
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT key, path FROM stitch_cache").fetchall()
    assert rows and rows[0][0] == key
    assert Path(rows[0][1]).is_file()

    # A stale row (file gone) is a miss, not a silent broken video.
    Path(rows[0][1]).unlink()
    _, third_calls, _ = _run([_event("v1", 130, 140)], root, quality="720p", gallery_id="run")
    assert len(third_calls) == 1


def test_default_resolver_reuses_repo_download_entrypoint(tmp_path, monkeypatch):
    from services import ytdlp_download

    calls: list = []

    def fake_download(url, output_path, **kwargs):
        calls.append({"url": url, "output_path": output_path, **kwargs})
        Path(output_path).write_bytes(b"stub-mp4")
        return output_path

    monkeypatch.setattr(ytdlp_download, "download_video_sync", fake_download)
    _run(
        [_event("12345", 100, 200)],
        tmp_path / "gallery",
        resolver=None,
        runner=_ffmpeg_runner([]),
        _use_real_resolver=True,
    )
    assert calls
    assert calls[0]["url"] == "https://www.twitch.tv/videos/12345"
    assert calls[0]["crop_start"] == 70.0
    assert calls[0]["crop_end"] == 230.0
    assert calls[0]["quality"] == "720p"


def _probe_stub(monkeypatch, results):
    from services import ytdlp_ffmpeg

    seen: list = []
    sequence = iter(results)

    def probe(path, ffmpeg_exe=None):
        seen.append(str(path))
        return next(sequence)

    monkeypatch.setattr(ytdlp_ffmpeg, "probe_segment_codec", probe)
    return seen


def test_matching_codecs_remux_and_mismatch_reencodes_honestly(tmp_path, monkeypatch):
    events = [_event("v1", 100, 200), _event("v2", 300, 400)]
    good = {"video_codec": "h264", "audio_codec": "aac", "pix_fmt": "yuv420p"}
    hevc = {"video_codec": "hevc", "audio_codec": "aac", "pix_fmt": "yuv420p"}

    seen = _probe_stub(monkeypatch, [good, good])
    payload, _, cmds = _run(events, tmp_path / "match")
    concat = [c for c in cmds if "-f" in c and "concat" in c][0]
    assert "copy" in concat and "libx264" not in concat
    assert payload["codec_mode"] == "copy"
    assert payload["stats"]["codec_probe"] == "ok"
    assert len(seen) == 2

    _probe_stub(monkeypatch, [good, hevc])
    payload, _, cmds = _run(events, tmp_path / "mismatch", codec="libx264")
    concat = [c for c in cmds if "-f" in c and "concat" in c][0]
    assert "libx264" in concat and "copy" not in concat
    assert payload["codec_mode"] == "libx264"
    saved = __import__("json").loads((tmp_path / "mismatch" / "g1" / "chapters.json").read_text("utf8"))
    assert saved["stats"]["codec_probe"] == "mismatch"
