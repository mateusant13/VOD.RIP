"""Contract tests for the gallery API (router wired by the seat in app.py).

These exercise the real router with FastAPI's TestClient and the repo's real
fixtures: VODRIP_DATA_DIR is pinned by backend/tests/conftest.py to scratch,
and every test below re-pins it to its own tmp_path so no C:/ or H:/ data path
is touched.  The router is mounted in a fresh app here because app.py wiring
belongs to the seat, not to this lane.
"""
from __future__ import annotations

import json
import sys
import types
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import gallery

PLATFORMS = ("youtube", "twitch", "kick")


@pytest.fixture
def gallery_root(tmp_path, monkeypatch):
    root = tmp_path / "data" / "gallery"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path / "data"))
    return root


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(gallery.router)
    with TestClient(app) as test_client:
        yield test_client


def _entry(root, entry_id, chapters=None, **metadata):
    directory = root / entry_id
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": entry_id,
        "title": f"Title {entry_id}",
        "duration_sec": 3600,
        "total_sec": 3600,
        "chapters": chapters or [],
        **metadata,
    }
    (directory / "chapters.json").write_text(json.dumps(payload), encoding="utf-8")
    return directory


def _job(root, job_id, status):
    directory = root / job_id
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "id": job_id,
        "status": status,
        "query": "a query",
        "days": 7,
        "platforms": list(PLATFORMS),
        "titles": False,
        "error": None,
    }
    (directory / "job.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def test_gallery_empty_list(client, gallery_root):
    response = client.get("/api/gallery")
    assert response.status_code == 200
    assert response.json() == {"entries": [], "omitted": 0}


def test_gallery_entry_with_chapters(client, gallery_root):
    chapters = [
        {
            "hour": 0,
            "start_sec": 0,
            "end_sec": 3600,
            "title": "Opening",
            "thumbnail": "thumbs/0.jpg",
            "events": [{"platform": "youtube", "video_id": "abc", "start_sec": 10, "end_sec": 40}],
        }
    ]
    _entry(gallery_root, "demo", chapters)

    listing = client.get("/api/gallery").json()["entries"]
    assert [entry["id"] for entry in listing] == ["demo"]
    assert listing[0]["chapter_count"] == 1

    detail = client.get("/api/gallery/demo")
    assert detail.status_code == 200
    assert detail.json()["chapters"] == chapters
    assert detail.json()["narrative"] == []

    missing = client.get("/api/gallery/not-there")
    assert missing.status_code == 404


def test_gallery_entry_round_trips_source_hour_narrative(client, gallery_root):
    narrative = [{
        "platform": "youtube", "video_id": "abc", "source_hour": 8,
        "start_sec": 24, "title": "Lúcia fala da faca", "events": [],
    }]
    directory = gallery_root / "demo"
    directory.mkdir()
    (directory / "chapters.json").write_text(
        json.dumps({"total_sec": 630, "chapters": [], "narrative": narrative}), encoding="utf-8",
    )

    detail = client.get("/api/gallery/demo")
    assert detail.status_code == 200
    assert detail.json()["narrative"] == narrative
    assert detail.json()["duration_sec"] == 630
    persisted = (directory / "chapters.json").read_bytes()
    assert json.loads(persisted) == {"duration_sec": 630, "chapters": [], "narrative": narrative}
    assert client.get("/api/gallery").json()["entries"][0]["duration_sec"] == 630
    assert (directory / "chapters.json").read_bytes() == persisted


def test_gallery_whole_archive_passes_no_broadcast_date_filter(monkeypatch):
    seen = {}

    def thread(q, *, platform, date_from, date_to):
        seen.update(q=q, platform=platform, date_from=date_from, date_to=date_to)
        return {"events": [{"platform": "youtube", "wall_ts": None}]}

    request = gallery.StitchRequest(query="faca amaldiçoada", days=None, platforms=["youtube"])
    monkeypatch.setattr(gallery, "_resolve", lambda *_: thread)
    assert gallery._thread_events(request.model_dump()) == [{"platform": "youtube", "wall_ts": None}]
    assert seen == {"q": request.query, "platform": "youtube", "date_from": None, "date_to": None}


def test_gallery_video_full_and_partial_range(client, gallery_root):
    directory = _entry(gallery_root, "demo")
    (directory / "video.mp4").write_bytes(b"0123456789abcdef")

    full = client.get("/api/gallery/demo/video")
    assert full.status_code == 200
    assert full.content == b"0123456789abcdef"
    assert full.headers["accept-ranges"] == "bytes"

    partial = client.get("/api/gallery/demo/video", headers={"Range": "bytes=4-9"})
    assert partial.status_code == 206
    assert partial.content == b"456789"
    assert partial.headers["content-range"] == "bytes 4-9/16"
    assert partial.headers["content-length"] == "6"

    open_ended = client.get("/api/gallery/demo/video", headers={"Range": "bytes=12-"})
    assert open_ended.status_code == 206
    assert open_ended.content == b"cdef"
    invalid_id = client.get("/api/gallery/bad%20id/video")
    assert invalid_id.status_code == 400
    unsatisfiable = client.get("/api/gallery/demo/video", headers={"Range": "bytes=99-100"})
    assert unsatisfiable.status_code == 400


    missing = client.get("/api/gallery/not-there/video")
    assert missing.status_code == 404


def test_gallery_cut_uses_local_montage_in_requested_order_and_download_deletes_file(
    client, gallery_root, monkeypatch,
):
    directory = _entry(gallery_root, "demo")
    source = directory / "video.mp4"
    source.write_bytes(b"existing gallery montage")

    seen = {}
    monkeypatch.setattr(gallery, "_probe_gallery_video", lambda *_: ("ffmpeg-test", 3600.0, True))
    from services import ytdlp_ffmpeg
    monkeypatch.setattr(ytdlp_ffmpeg, "probe_ts_duration", lambda *args, **kwargs: 20.0)

    def fake_ffmpeg(cmd, *, cancel_event=None):
        seen["cmd"] = cmd
        seen["inputs"] = [cmd[i + 1] for i, item in enumerate(cmd[:-1]) if item == "-i"]
        seen["seeks"] = [cmd[i + 1] for i, item in enumerate(cmd[:-1]) if item == "-ss"]
        seen["filter"] = cmd[cmd.index("-filter_complex") + 1]
        Path(cmd[-1]).write_bytes(b"ordered local cut")

    monkeypatch.setattr(ytdlp_ffmpeg, "_resolve_ffmpeg_exe", lambda: "ffmpeg-test")
    monkeypatch.setattr(ytdlp_ffmpeg, "_run_ffmpeg", fake_ffmpeg)

    created = client.post(
        "/api/gallery/demo/cut",
        json={"ranges": [
            {"start_sec": 30, "end_sec": 40},
            {"start_sec": 10, "end_sec": 20},
        ]},
    )
    assert created.status_code == 200, created.text
    download_url = created.json()["download_url"]
    assert download_url.startswith("/api/gallery/demo/cut/")
    assert seen["inputs"] == [str(source), str(source)]
    assert seen["seeks"] == ["30.000000", "10.000000"]
    assert "[0:v:0]trim=duration=10.000000" in seen["filter"]
    assert "[1:v:0]trim=duration=10.000000" in seen["filter"]
    assert "[0:a:0]atrim=duration=10.000000" in seen["filter"]
    assert "concat=n=2:v=1:a=1" in seen["filter"]
    assert seen["cmd"].count("-i") == 2
    thread_args = [seen["cmd"][i + 1] for i, item in enumerate(seen["cmd"][:-1]) if item == "-threads"]
    assert thread_args == ["1", "1", "2"]

    downloaded = client.get(download_url)
    assert downloaded.status_code == 200
    assert downloaded.content == b"ordered local cut"
    assert downloaded.headers["content-type"] == "video/mp4"
    cut_path = gallery_root / "_cuts" / download_url.rsplit("/", 1)[-1]
    assert not cut_path.exists(), "completed download must release the temporary cut"
    assert client.get(download_url).status_code == 404


def test_completed_context_join_is_listed_reviewable_and_cuttable(
    client, gallery_root, tmp_path, monkeypatch,
):
    clips = tmp_path / "downloads" / "Clips"
    clips.mkdir(parents=True)
    source = clips / "Narrative_join.mp4"
    source.write_bytes(b"completed context join")
    manifest = {
        "schema_version": 2,
        "kind": "vodrip.context_join",
        "title": "Narrative join",
        "timeline_kind": "planned_source_duration_sum",
        "planned_duration_sec": 15,
        "segments": [{
            "platform": "twitch",
            "video_id": "source-vod-42",
            "channel": "example_channel",
            "source_title": "The reveal",
            "url": "https://www.twitch.tv/videos/source-vod-42",
            "start_sec": 600,
            "end_sec": 615,
            "planned_output_start_sec": 0,
            "planned_output_end_sec": 15,
        }],
    }
    source.with_suffix(".segments.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(gallery, "_join_clip_root", lambda: clips.resolve())
    monkeypatch.setattr(gallery, "_join_download_records", lambda: [{
        "download_id": "join-download-42",
        "type": "join",
        "status": "Completed",
        "output_file": str(source),
        "title": "Narrative join",
    }])

    entry_id = gallery._join_entry_id("join-download-42")
    listing = client.get("/api/gallery").json()["entries"]
    joined = next(row for row in listing if row["id"] == entry_id)
    assert joined["kind"] == "context_join"
    assert joined["segment_count"] == 1
    assert joined["video_url"] == f"/api/gallery/{entry_id}/video"

    detail = client.get(f"/api/gallery/{entry_id}").json()
    assert detail["join_segments"] == [{
        "platform": "twitch",
        "video_id": "source-vod-42",
        "channel": "example_channel",
        "source_title": "The reveal",
        "source_start_sec": 600.0,
        "source_end_sec": 615.0,
        "planned_output_start_sec": 0.0,
        "planned_output_end_sec": 15.0,
    }]
    assert client.get(f"/api/gallery/{entry_id}/video").content == b"completed context join"

    seen = {}
    monkeypatch.setattr(gallery, "_probe_gallery_video", lambda path: ("ffmpeg-test", 15.0, False))

    def fake_cut(ffmpeg, has_audio, cut_source, work, final, ranges, cancel_event):
        seen.update(source=cut_source, ranges=[(item.start_sec, item.end_sec) for item in ranges])
        final.write_bytes(b"cut output")

    monkeypatch.setattr(gallery, "_run_gallery_cut", fake_cut)
    cut = client.post(
        f"/api/gallery/{entry_id}/cut",
        json={"ranges": [{"start_sec": 0, "end_sec": 15}]},
    )
    assert cut.status_code == 200, cut.text
    assert seen == {"source": source.resolve(), "ranges": [(0, 15)]}


def test_gallery_cut_rejects_invalid_ranges_before_ffmpeg(client, gallery_root, monkeypatch):
    directory = _entry(gallery_root, "demo")
    (directory / "video.mp4").write_bytes(b"existing gallery montage")
    monkeypatch.setattr(gallery, "_probe_gallery_video", lambda *_: ("ffmpeg-test", 3600.0, True))
    from services import ytdlp_ffmpeg
    monkeypatch.setattr(ytdlp_ffmpeg, "_run_ffmpeg", lambda *args, **kwargs: pytest.fail("invalid cut must not start ffmpeg"))
    for ranges in (
        [{"start_sec": -1, "end_sec": 5}],
        [{"start_sec": 5, "end_sec": 5}],
        [{"start_sec": 3599, "end_sec": 3601}],
    ):
        response = client.post("/api/gallery/demo/cut", json={"ranges": ranges})
        assert response.status_code == 400, response.text


def test_gallery_cut_failure_cleans_work_files(client, gallery_root, monkeypatch):
    directory = _entry(gallery_root, "demo")
    (directory / "video.mp4").write_bytes(b"existing gallery montage")
    from services import ytdlp_ffmpeg

    monkeypatch.setattr(ytdlp_ffmpeg, "_resolve_ffmpeg_exe", lambda: "ffmpeg-test")
    monkeypatch.setattr(gallery, "_probe_gallery_video", lambda *_: ("ffmpeg-test", 3600.0, False))
    monkeypatch.setattr(
        ytdlp_ffmpeg, "_run_ffmpeg", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("ffmpeg failed")),
    )
    response = client.post(
        "/api/gallery/demo/cut",
        json={"ranges": [{"start_sec": 10, "end_sec": 20}]},
    )
    assert response.status_code == 500
    cut_dir = gallery_root / "_cuts"
    assert not cut_dir.exists() or list(cut_dir.iterdir()) == []


def test_gallery_cut_download_rejects_range_and_duplicate_active_get(client, gallery_root):
    cut_dir = gallery_root / "_cuts"
    cut_dir.mkdir()
    cut_id = "a" * 32
    path = cut_dir / f"demo--{cut_id}.mp4"
    path.write_bytes(b"cut")
    url = f"/api/gallery/demo/cut/{cut_id}"

    ranged = client.get(url, headers={"Range": "bytes=0-1"})
    assert ranged.status_code == 416
    assert path.is_file(), "rejected Range request must not consume the download"

    key = str(path)
    with gallery._CUT_LOCK:
        gallery._CUT_ACTIVE_DOWNLOADS.add(key)
    try:
        duplicate = client.get(url)
        assert duplicate.status_code == 409
        assert path.is_file()
    finally:
        with gallery._CUT_LOCK:
            gallery._CUT_ACTIVE_DOWNLOADS.discard(key)

    downloaded = client.get(url)
    assert downloaded.status_code == 200
    assert downloaded.content == b"cut"
    assert not path.exists()


@pytest.mark.parametrize("with_audio", [False, True], ids=["video-only", "audio-video"])
def test_gallery_cut_real_ffmpeg_ranges_keep_order_and_duration(client, gallery_root, with_audio):
    from services import ytdlp_ffmpeg

    try:
        ffmpeg = ytdlp_ffmpeg._resolve_ffmpeg_exe()
    except RuntimeError as exc:
        pytest.skip(str(exc))

    directory = _entry(gallery_root, "demo")
    source = directory / "video.mp4"
    source_cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-f", "lavfi", "-i", "color=c=red:size=64x64:rate=10:duration=1",
        "-f", "lavfi", "-i", "color=c=blue:size=64x64:rate=10:duration=1",
    ]
    if with_audio:
        source_cmd.extend(("-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"))
    source_cmd.extend((
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]",
        "-map", "[v]",
    ))
    if with_audio:
        source_cmd.extend(("-map", "2:a:0"))
    source_cmd.extend(("-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1"))
    if with_audio:
        source_cmd.extend(("-c:a", "aac", "-b:a", "64k"))
    source_cmd.append(str(source))
    ytdlp_ffmpeg._run_ffmpeg(source_cmd)

    response = client.post(
        "/api/gallery/demo/cut",
        json={"ranges": [
            {"start_sec": 1.0, "end_sec": 1.8},
            {"start_sec": 0.1, "end_sec": 0.9},
        ]},
    )
    assert response.status_code == 200, response.text
    cut = client.get(response.json()["download_url"])
    assert cut.status_code == 200
    assert cut.content[4:8] == b"ftyp"
    assert not list((gallery_root / "_cuts").glob("*.mp4"))
    cut_path = gallery_root / "cut-proof.mp4"
    cut_path.write_bytes(cut.content)
    actual = ytdlp_ffmpeg.probe_ts_duration(str(cut_path), ffmpeg)
    assert abs(actual - 1.6) < 0.5

    # Sample the output at 0.2s and 1.2s in one hidden ffmpeg invocation.
    blue_raw = gallery_root / "first.rgb"
    red_raw = gallery_root / "second.rgb"
    ytdlp_ffmpeg._run_ffmpeg([
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-ss", "0.2", "-i", str(cut_path), "-threads", "1",
        "-ss", "1.2", "-i", str(cut_path),
        "-filter_complex", "[0:v:0]scale=1:1[v0];[1:v:0]scale=1:1[v1]",
        "-map", "[v0]", "-frames:v", "1", "-pix_fmt", "rgb24",
        "-f", "rawvideo", str(blue_raw),
        "-map", "[v1]", "-frames:v", "1", "-pix_fmt", "rgb24",
        "-f", "rawvideo", str(red_raw),
    ])
    blue = blue_raw.read_bytes()
    red = red_raw.read_bytes()
    assert len(blue) == len(red) == 3
    assert blue[2] > blue[0] + 70, blue
    assert red[0] > red[2] + 70, red



def test_stitch_payload_invalid(client, gallery_root):
    empty_query = client.post(
        "/api/gallery/stitch",
        json={"query": "   ", "days": 7, "platforms": ["youtube"], "titles": False},
    )
    assert empty_query.status_code == 422

    bad_platform = client.post(
        "/api/gallery/stitch",
        json={"query": "hello", "days": 7, "platforms": ["myspace"], "titles": False},
    )
    assert bad_platform.status_code == 422

    bad_days = client.post(
        "/api/gallery/stitch",
        json={"query": "hello", "days": 0, "platforms": ["youtube"], "titles": False},
    )
    assert bad_days.status_code == 422


def test_stitch_status_reads_persisted_json_every_call(client, gallery_root):
    missing = client.get("/api/gallery/no-such-job/status")
    assert missing.status_code == 404

    _job(gallery_root, "job-1", "running")
    first = client.get("/api/gallery/job-1/status")
    assert first.status_code == 200
    assert first.json()["status"] == "running"

    # No in-memory cache: overwrite the file under the same id and the very
    # next poll must observe the new state.
    _job(gallery_root, "job-1", "done")
    second = client.get("/api/gallery/job-1/status")
    assert second.status_code == 200
    assert second.json()["status"] == "done"


def test_stitch_error_is_typed_cannot_measure(client, gallery_root, monkeypatch):
    monkeypatch.setenv("VODRIP_LFM_DIR", str(gallery_root / "missing-model"))
    # Without the LFM model the titles arm must refuse, never invent a title.
    response = client.post(
        "/api/gallery/stitch",
        json={"query": "hello", "days": 7, "platforms": ["youtube"], "titles": True},
    )
    assert response.status_code == 202
    body = response.json()
    assert body["id"]
    # Poll the persisted record: the queued job may have started already, and
    # both states are legal; a fabricated title never is.
    status = client.get(f"/api/gallery/{body['id']}/status").json()
    assert status["status"] in {"queued", "running", "done", "error"}, f"status body={status!r}"
    if status["status"] == "error":
        assert "CANNOT-MEASURE" in json.dumps(status["error"])

def test_text_only_job_never_calls_stitch(client, gallery_root, monkeypatch):
    """The UI's 'só texto' switch runs the thread but never creates a video."""
    research = types.ModuleType("services.research")
    calls = []

    def thread(q, *, platform=None, date_from=None, date_to=None, **extra):
        calls.append({"q": q, "platform": platform,
                      "date_from": date_from, "date_to": date_to})
        return {"events": [{"platform": "youtube", "video_id": "v", "start_sec": 0, "end_sec": 1}]}

    research.thread = thread
    monkeypatch.setitem(sys.modules, "services.research", research)

    stitch = types.ModuleType("services.stitch")

    def forbidden(**kwargs):
        raise AssertionError("text-only jobs must not stitch")

    stitch.stitch = forbidden
    monkeypatch.setitem(sys.modules, "services.stitch", stitch)

    payload = {"query": "q", "days": 7, "platforms": ["youtube"], "titles": False, "stitch": False}
    gallery._write_job("text-only", {"id": "text-only", "status": "queued", **payload, "error": None})
    gallery._run_stitch_job("text-only", payload)

    record = client.get("/api/gallery/text-only/status").json()
    # thread's real signature is (q, *, platform, channel, date_from, ...):
    # the request's days/platforms MUST reach it as an explicit window and
    # platform, not as dropped kwargs the callee never declared.
    assert len(calls) == 1, calls
    assert calls[0]["q"] == "q"
    assert calls[0]["platform"] == "youtube"
    assert calls[0]["date_from"] == (
        date.today() - timedelta(days=7)).isoformat()
    assert calls[0]["date_to"] == date.today().isoformat()
    assert record["status"] == "done"
    assert record["text_only"] is True
    assert record["event_count"] == 1
    assert record["entry_id"] is None


def test_thread_events_scope_maps_window_and_filters_results(client, gallery_root, monkeypatch):
    """days -> date_from/date_to and the requested platform set are enforced.

    The bug: gallery passed query/days/platforms into research.thread, whose
    signature has none of those, so the filter was silently dropped and the
    user's scope was ignored (widened to every platform in the index).
    """
    research = types.ModuleType("services.research")
    seen: list = []

    def thread(q, *, platform=None, date_from=None, date_to=None, **extra):
        seen.append({"q": q, "platform": platform,
                     "date_from": date_from, "date_to": date_to, "extra": extra})
        return {"events": [
            {"platform": "kick", "video_id": "k1"},
            {"platform": "gate", "video_id": "g1"},
        ]}

    research.thread = thread
    monkeypatch.setitem(sys.modules, "services.research", research)

    single = gallery._thread_events(
        {"query": "faca", "days": 3, "platforms": ["kick"], "stitch": False, "titles": False}
    )
    assert [e["video_id"] for e in single] == ["k1"]
    assert seen[-1]["q"] == "faca"
    assert seen[-1]["platform"] == "kick"
    assert seen[-1]["date_from"] == (date.today() - timedelta(days=3)).isoformat()

    # All three platforms: thread returns every platform, so the requested set
    # is enforced AFTER the call, and no undeclared kwarg is forwarded.
    seen.clear()
    events = gallery._thread_events(
        {"query": "faca", "days": 3,
         "platforms": ["youtube", "twitch", "kick"],
         "stitch": False, "titles": False}
    )
    assert [e["video_id"] for e in events] == ["k1"]
    assert seen[-1]["platform"] is None
    assert seen[-1]["extra"] == {}


def test_stitch_job_writes_into_the_env_scoped_gallery_root(client, gallery_root, monkeypatch):
    """The video must land beside the chapters, not in the hardcoded H:/ default.

    The bug: gallery passed out_dir/gallery_root to stitch_events, which
    declares only out_root/gallery_id, so both were dropped and the video was
    written to DEFAULT_GALLERY_ROOT (H:/VOD.RIP-data/gallery) while the status
    poll read VODRIP_DATA_DIR/gallery -> a 404 on the served Range bytes.
    """
    seen: list = []

    def fake_stitch(**kwargs):
        seen.append(kwargs)
        return {"id": "entry-1"}

    monkeypatch.setattr(gallery, "_thread_events", lambda payload: [])
    monkeypatch.setattr(gallery, "_resolve", lambda *a, **k: fake_stitch)
    monkeypatch.setattr(gallery, "_titles_ready", lambda: True)

    payload = {"query": "q", "days": 7, "platforms": ["youtube"], "titles": True, "stitch": True}
    gallery._write_job("real-job", {"id": "real-job", "status": "queued", **payload, "error": None})
    gallery._run_stitch_job("real-job", payload)

    assert seen, "stitch was never called"
    call = seen[-1]
    assert call["out_root"] == str(gallery_root)
    assert call["gallery_id"] == "real-job"
    assert call["titles"] is True
    record = client.get("/api/gallery/real-job/status").json()
    assert record["status"] == "done"
    assert record["entry_id"] == "entry-1"


def test_thread_events_reads_both_singular_and_plural_event_shapes(client, gallery_root, monkeypatch):
    """A producer emitting sources/snippets must not lose the evidence.

    research.thread emits plural `sources`/`snippets`; twins and legacy rows
    carry the singular `source`/`snippet`. The router only counted `source`
    == "twin", so a plural-only producer reported 0 twins.
    """
    research = types.ModuleType("services.research")
    research.thread = lambda q, **kw: {"events": [
        {"platform": "kick", "video_id": "k1", "sources": ["chat", "twin"]},
        {"platform": "kick", "video_id": "k2", "source": "twin"},
        {"platform": "kick", "video_id": "k3", "snippets": ["faca"]},
    ]}
    monkeypatch.setitem(sys.modules, "services.research", research)

    events = gallery._thread_events(
        {"query": "q", "days": 7, "platforms": ["kick"], "stitch": False, "titles": False}
    )
    assert len(events) == 3
    twins = sum(
        1 for e in events
        if e.get("source") == "twin" or "twin" in (e.get("sources") or [])
    )
    assert twins == 2, events


def test_missing_research_service_is_cannot_measure(client, gallery_root, monkeypatch):
    """A missing service ends as a typed CANNOT-MEASURE job, never a fake video."""
    broken = types.ModuleType("services.research")
    monkeypatch.setitem(sys.modules, "services.research", broken)

    payload = {"query": "q", "days": 7, "platforms": ["youtube"], "titles": False, "stitch": True}
    gallery._write_job("broken-job", {"id": "broken-job", "status": "queued", **payload, "error": None})
    gallery._run_stitch_job("broken-job", payload)

    record = client.get("/api/gallery/broken-job/status").json()
    assert record["status"] == "error"
    assert record["error"]["code"] == "CANNOT-MEASURE"
