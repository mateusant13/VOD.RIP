"""Context-join plan + concat — the raw cut built from a search's moments.

Run from the backend directory:
    python -m pytest tests/test_context_join.py -q

Covers:
- Window merging/capping and the playable-URL gate (pure, no DB).
- The real ffmpeg concat path in `join_download_sync`, with only the network
  download leaf replaced (a real code path, not a stub of the subject).
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from services.hidden_spawn import no_window_kwargs
import pytest


from routers import archive
from services import ytdlp_download
from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe


def _hit(video_id: str, offset: float, text: str) -> dict:
    return {
        "kind": "message",
        "platform": "twitch",
        "video_id": video_id,
        "offset_sec": offset,
        "text": text,
        "channel": "cellbit",
        "title": "a live",
        "date": "2026-11-23T22:31:48+00:00",
        "score": 1.5,
    }


def test_plan_merges_windows_and_caps_total():
    hits = [
        _hit("2938789341", 100.0, "navio fantasma"),
        _hit("2938789341", 120.0, "navio fantasma"),  # duplicate text, same window
        _hit("2938789341", 500.0, "outro fantasma"),
    ]
    plan = archive.build_context_join_segments(
        hits, window_sec=100, max_sec=200, max_segments=10
    )
    segs = plan["segments"]
    assert len(segs) == 2, segs
    assert segs[0]["start_sec"] == 50.0 and segs[0]["end_sec"] == 170.0
    assert segs[0]["hits"] == 2
    assert segs[0]["texts"] == ["navio fantasma"]  # deduped
    # 120 s window + 80 s of the second window fits the 200 s budget.
    assert plan["total_sec"] == 200.0
    assert segs[1]["end_sec"] == 530.0
    assert plan["truncated"] is True
    assert all(s["url"].startswith("https://www.twitch.tv/videos/") for s in segs)


def test_plan_drops_unplayable_synthetic_capture():
    plan = archive.build_context_join_segments(
        [_hit("twitch-live-cellbit-1795473108000", 100.0, "ghost")],
        window_sec=60,
        max_sec=600,
        max_segments=10,
    )
    assert plan["segments"] == []
    assert plan["skipped_unplayable"] == 1


def test_plan_does_not_turn_title_match_offset_zero_into_a_clip():
    plan = archive.build_context_join_segments(
        [{**_hit("title-only", 0.0, "stream title"), "kind": "title"}],
        window_sec=60, max_sec=600, max_segments=10,
    )
    assert plan["segments"] == []
    assert plan["skipped_no_moment"] == 1
    assert plan["chronology"] == "unknown"


def test_plan_sorts_vods_by_event_time_not_vod_start(monkeypatch):
    monkeypatch.setattr(archive, "_retarget_resolved_to_mirrors", lambda _rows: [])
    hits = [
        {**_hit("z-later-event", 8000.0, "late"), "date": "2026-11-23T20:00:00+00:00"},
        {**_hit("a-earlier-event", 1200.0, "early"), "date": "2026-11-23T21:00:00+00:00"},
    ]
    plan = archive.build_context_join_segments(
        hits, window_sec=20, max_sec=600, max_segments=10,
    )

    assert plan["chronology"] == "chronological"
    assert [s["video_id"] for s in plan["segments"]] == [
        "a-earlier-event", "z-later-event",
    ]
    assert [s["event_at"] for s in plan["segments"]] == [
        "2026-11-23T21:20:00.000Z", "2026-11-23T22:13:20.000Z",
    ]


def test_plan_marks_missing_start_as_unknown_and_keeps_source_order(monkeypatch):
    monkeypatch.setattr(archive, "_retarget_resolved_to_mirrors", lambda _rows: [])
    hits = [
        {**_hit("z-first", 100.0, "first"), "date": None},
        {**_hit("a-second", 200.0, "second"), "date": "2026-11-23T21:00:00"},
    ]
    plan = archive.build_context_join_segments(
        hits, window_sec=20, max_sec=600, max_segments=10,
    )

    assert plan["chronology"] == "unknown"
    assert [s["video_id"] for s in plan["segments"]] == ["z-first", "a-second"]
    assert [s["event_at"] for s in plan["segments"]] == [None, None]


def test_plan_does_not_treat_youtube_release_time_as_broadcast_start(monkeypatch):
    monkeypatch.setattr(archive, "_retarget_resolved_to_mirrors", lambda _rows: [])
    hit = {**_hit("youtube-vod", 100.0, "moment"), "platform": "youtube"}
    plan = archive.build_context_join_segments(
        [hit], window_sec=20, max_sec=600, max_segments=10,
    )

    assert plan["chronology"] == "unknown"
    assert plan["segments"][0]["event_at"] is None


def test_context_join_search_receives_the_same_filters(monkeypatch):
    captured = {}

    def fake_search(query, **kwargs):
        captured.update(query=query, **kwargs)
        return []

    monkeypatch.setattr(archive.archive_db, "search", fake_search)
    request = archive.ContextJoinRequest(
        query="zebra", platform="twitch,youtube", channel="alice,bob",
        kind="vod,clip", source="transcript,chat", date_from="2026-11-01",
        date_to="2026-11-30", lang="pt-BR", username="@alice,bob",
        hint=False, semantic=False, mode="exact", limit=29,
        remote_hit_count=3,
    )
    result = asyncio.run(archive.archive_context_join(request))

    assert captured == {
        "query": "zebra", "platform": "twitch,youtube", "channel": "alice,bob",
        "date_from": "2026-11-01", "date_to": "2026-11-30", "kind": "vod,clip",
        "source": "transcript,chat", "video_id": None, "lang": "pt",
        "username": "@alice,bob", "limit": 29, "semantic": False, "mode": "exact",
        "_channel_hint_out": None, "_semantic_out": {},
    }
    assert result["remote_hits_excluded"] == 3


def test_context_join_refuses_semantic_degradation(monkeypatch):
    def fake_search(_query, **kwargs):
        kwargs["_semantic_out"].update(served=False, reason="empty_index")
        return []

    monkeypatch.setattr(archive.archive_db, "search", fake_search)
    request = archive.ContextJoinRequest(
        query="zebra", source="transcript", semantic=True, mode="semantic", limit=30,
    )
    with pytest.raises(archive.HTTPException) as error:
        asyncio.run(archive.archive_context_join(request))
    assert error.value.status_code == 503
    assert "empty_index" in error.value.detail


def test_context_join_refuses_semantic_search_without_a_verdict(monkeypatch):
    monkeypatch.setattr(
        archive.archive_db, "search",
        lambda _query, **_kwargs: [_hit("v1", 100, "author")],
    )
    request = archive.ContextJoinRequest(
        query="", username="alice", source="transcript,chat",
        semantic=True, mode="semantic", limit=30,
    )
    with pytest.raises(archive.HTTPException) as error:
        asyncio.run(archive.archive_context_join(request))
    assert error.value.status_code == 503


def _seed_siblings(key: str, capture: str, names: tuple[str, str]) -> None:
    from services import archive_db

    archive_db.upsert_video({
        "platform": "twitch", "video_id": capture, "channel": "vjtest",
        "title": "t", "kind": "live",
        "started_at": "2026-11-23T22:31:48+00:00", "canonical_key": key,
    })
    archive_db.upsert_video({
        "platform": "twitch", "video_id": names[0], "channel": "vjtest",
        "title": "t", "kind": "vod",
        "started_at": "2026-11-23T20:36:10+00:00", "canonical_key": key,
    })
    archive_db.upsert_video({
        "platform": "twitch", "video_id": names[1], "channel": "vjtest",
        "title": "t", "kind": "vod",
        "started_at": "2026-11-23T22:31:54+00:00", "canonical_key": key,
    })


def _moment(capture: str) -> dict:
    return {
        "video_id": capture, "platform": "twitch", "start_sec": 1000.0,
        "end_sec": 1180.0,
        "hit": {"video_id": capture, "platform": "twitch", "offset_sec": 1000.0},
    }


def test_resolve_moment_targets_picks_the_same_broadcast():
    """Two VODs share one canonical_key (the same channel went live twice on
    the same day). The capture's sibling is the one whose start is closest,
    not whichever row SQLite reads first (measured on Cellbit 2026-11-24:
    `fantasma` windows landed on the earlier 20:36 VOD, offsets off by ~7 000 s).
    """
    from services import archive_db

    key = "ctx-join-sibling-a"
    capture = "twitch-live-vjtesta-1700000000000"
    _seed_siblings(key, capture, ("9100000001", "9100000002"))
    out = archive_db.resolve_moment_targets([_moment(capture)])[0]
    assert out["video_id"] == "9100000002"
    assert out["playable"] is True
    assert out["hit"]["video_id"] == "9100000002"
    # capture started 6 s BEFORE the sibling VOD → the seek lands 6 s earlier.
    assert abs(out["hit"]["offset_sec"] - 994.0) < 1.0
    assert abs(out["start_sec"] - 994.0) < 1.0


def test_resolve_skips_a_vod_marked_unavailable():
    """The closest sibling can be the one the resolver already refused
    (subscriber-only). A fresh verdict must push the join to the next sibling;
    the 24 h TTL is what keeps a recovered VOD eligible again."""
    from services import archive_db

    key = "ctx-join-sibling-b"
    capture = "twitch-live-vjtestb-1700000000000"
    _seed_siblings(key, capture, ("9200000001", "9200000002"))
    archive_db.mark_vod_unavailable("twitch", "9200000002", "subscriber-only Twitch VOD")
    out = archive_db.resolve_moment_targets([_moment(capture)])[0]
    assert out["video_id"] == "9200000001", out
    # 22:31:48 capture vs 20:36:10 sibling → shift +6 938 s.
    assert abs(out["hit"]["offset_sec"] - 7938.0) < 1.0


def _make_clip(path, seconds: int) -> None:
    ffmpeg = _resolve_ffmpeg_exe()
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=25:duration={seconds}",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
            "-b:v", "1M", "-c:a", "aac", "-b:a", "128k", str(path),
        ],
        check=True,
        timeout=120,
     **no_window_kwargs(),)


def test_join_download_concatenates_parts(tmp_path, monkeypatch):
    part = tmp_path / "part.mp4"
    _make_clip(part, 2)

    def fake_download(*, url, output_path, **_kwargs):
        shutil.copyfile(part, output_path)
        return output_path

    monkeypatch.setattr(ytdlp_download, "download_video_sync", fake_download)
    plan = tmp_path / "plan.segments.json"
    plan.write_text(json.dumps({
        "segments": [
            {"url": "https://www.twitch.tv/videos/1", "start_sec": 10, "end_sec": 12},
            {"url": "https://www.twitch.tv/videos/1", "start_sec": 20, "end_sec": 23},
        ]
    }), encoding="utf-8")
    out = tmp_path / "joined.mp4"
    result = ytdlp_download.join_download_sync(
        url=str(plan), output_path=str(out)
    )
    assert result == str(out)
    assert out.is_file() and out.stat().st_size > 50_000
    # Two 2 s parts -> one ~4 s file (concat demuxer, stream copy).
    ffmpeg = _resolve_ffmpeg_exe()
    probe = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(out)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120,
     **no_window_kwargs(),)
    assert "Duration: 00:00:0" in probe.stderr
    assert "00:00:04." in probe.stderr or "00:00:03." in probe.stderr
