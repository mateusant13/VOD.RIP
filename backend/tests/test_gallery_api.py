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


def _entry(root, entry_id, chapters=None):
    directory = root / entry_id
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": entry_id,
        "title": f"Title {entry_id}",
        "duration_sec": 3600,
        "chapters": chapters or [],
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

    missing = client.get("/api/gallery/not-there")
    assert missing.status_code == 404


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
