"""Integration tests for API endpoints using FastAPI TestClient.

Tests real HTTP requests against the running app (no mocks).
"""
import json
import os
import tempfile
import threading
import time
from pathlib import Path

import pytest
from httpx import AsyncClient, ASGITransport

from app import app
from deps import settings_mgr, download_mgr
from models.schemas import AppSettings
from services.download_manager import DownloadManager


@pytest.fixture(autouse=True)
def _reset_settings():
    """Reset settings to a clean temp state before each test."""
    # Create temp file in same directory as target to avoid cross-drive issues
    original_file = settings_mgr._settings_file
    original_dir = original_file.parent
    original_dir.mkdir(parents=True, exist_ok=True)
    temp_file = original_dir / f"settings_test_{os.getpid()}.json"
    settings_mgr._settings_file = temp_file
    settings_mgr._settings = AppSettings()
    yield
    settings_mgr._settings_file = original_file
    if temp_file.exists():
        temp_file.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _clean_download_manager():
    """Clean download manager before and after each test to avoid polluting UI."""
    # Clean before
    download_mgr.cancel_all()
    state = _settled_download_state()
    for d in state["queue"]:
        download_mgr.discard_from_queue(d.download_id)
    for d in state["history"]:
        download_mgr.remove_history(d.download_id)
    for d in state["recent"]:
        download_mgr.remove_history(d.download_id)
    yield
    # Clean after
    download_mgr.cancel_all()
    state = _settled_download_state()
    for d in state["queue"]:
        download_mgr.discard_from_queue(d.download_id)
    for d in state["history"]:
        download_mgr.remove_history(d.download_id)
    for d in state["recent"]:
        download_mgr.remove_history(d.download_id)


def _settled_download_state(timeout_s=2.0):
    """Wait on the manager's own state after cancel_all(), with a loud deadline.

    A fixed sleep is both a race and a hidden 0.1 s tax on every test here.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        state = download_mgr.get_active_and_history()
        if not state["queue"]:
            return state
        if time.monotonic() >= deadline:
            ids = [d.download_id for d in state["queue"]]
            raise AssertionError(
                f"cancel_all() left active downloads after {timeout_s}s: {ids}"
            )
        time.sleep(0.01)


def _wait_cancel_event(event: threading.Event, timeout_s: float = 5.0) -> None:
    """Block a fake worker on the REAL cancel signal, with a loud deadline."""
    if not event.wait(timeout=timeout_s):
        raise AssertionError(
            f"cancel event was never set within {timeout_s}s "
            "(the fake worker cannot retire)")


@pytest.fixture
async def client():
    """Create an AsyncClient for testing the API."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


class TestSettingsAPI:
    """Tests for /api/settings endpoints."""

    @pytest.mark.asyncio
    async def test_get_settings(self, client):
        resp = await client.get("/api/settings", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert "download_threads" in data
        assert "download_folder" in data
        assert "quality" in data

    @pytest.mark.asyncio
    async def test_update_settings(self, client):
        resp = await client.post("/api/settings", json={"quality": "720p"}, timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert data["quality"] == "720p"

    @pytest.mark.asyncio
    async def test_update_settings_download_threads(self, client):
        resp = await client.post("/api/settings", json={"download_threads": 8}, timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert data["download_threads"] == 8

    @pytest.mark.asyncio
    async def test_update_settings_invalid_threads(self, client):
        resp = await client.post("/api/settings", json={"download_threads": 100}, timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert data["download_threads"] == 16  # clamped to max


class TestInfoAPI:
    """Tests for /api/info/video and /api/info/clip endpoints."""

    @pytest.mark.asyncio
    async def test_info_video_invalid_url(self, client):
        resp = await client.get("/api/info/video?id=not-a-url", timeout=10.0)
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_info_clip_invalid_url(self, client):
        resp = await client.get("/api/info/clip?id=not-a-url", timeout=10.0)
        assert resp.status_code == 404


class TestChannelsAPI:
    """Tests for /api/channel/videos and /api/channel/clips endpoints."""

    @pytest.mark.asyncio
    async def test_channel_videos_missing_params(self, client):
        resp = await client.get("/api/channel/videos", timeout=10.0)
        assert resp.status_code == 422  # FastAPI validation error

    @pytest.mark.asyncio
    async def test_channel_clips_missing_params(self, client):
        resp = await client.get("/api/channel/clips", timeout=10.0)
        assert resp.status_code == 400


class TestPreviewAPI:
    """Tests for /api/preview/* endpoints."""

    @pytest.mark.asyncio
    async def test_preview_session_invalid_range(self, client):
        resp = await client.post(
            "/api/preview/session",
            json={"url": "https://kick.com/test/clip/abc", "crop_start": 10, "crop_end": 5},
         timeout=10.0)
        assert resp.status_code == 400
        assert "End must be after start" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_preview_session_missing_url(self, client):
        resp = await client.post(
            "/api/preview/session",
            json={"crop_start": 0, "crop_end": 10},
         timeout=10.0)
        assert resp.status_code == 422  # FastAPI validation error


class TestSystemAPI:
    """Tests for /api/system/* endpoints."""

    @pytest.mark.asyncio
    async def test_server_info(self, client):
        resp = await client.get("/api/info", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert "version" in data
        assert "name" in data

    @pytest.mark.asyncio
    async def test_app_version(self, client):
        resp = await client.get("/api/app/version", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert "version" in data

    @pytest.mark.asyncio
    async def test_info_marks_a_dead_feature_registry(self, client, monkeypatch):
        """`features: {}` is also what "no plugin enabled" looks like, so a fault
        must say so — the same *_error convention the ASR/loop counters use."""
        ok = await client.get("/api/info", timeout=10.0)
        assert ok.status_code == 200
        assert "features_error" not in ok.json()

        from services import feature_registry
        monkeypatch.setattr(
            feature_registry, "get_enabled_map",
            lambda: (_ for _ in ()).throw(RuntimeError("registry down")),
        )
        dead = await client.get("/api/info", timeout=10.0)
        assert dead.status_code == 200
        body = dead.json()
        assert body["features"] == {}
        assert "registry down" in body["features_error"]

    @pytest.mark.asyncio
    async def test_health_endpoint(self, client):
        """Aggregate liveness consumed by dev-all / launcher watchdog."""
        resp = await client.get("/api/health", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["name"] == "VOD.RIP"
        # Every field must be present and typed; the exact values depend on
        # live worker state (tests run without a worker), so assert shape.
        assert isinstance(data["queue_pending"], bool) or data["queue_pending"] is None
        assert isinstance(data["worker_alive"], bool)
        assert isinstance(data["background_alive"], bool)
        assert data["app_activity_age_s"] is None or isinstance(
            data["app_activity_age_s"], (int, float)
        )
        # SUBS_PO_TOKEN_POLICY monitor: dict with the status shape (or None
        # when the monitor itself degraded — health never raises for it).
        subs_pot = data["subs_pot_policy"]
        assert subs_pot is None or set(subs_pot) == {
            "last", "count_in_window", "window_sec", "total_events"
        }

    @pytest.mark.asyncio
    async def test_ytdlp_status(self, client):
        resp = await client.get("/api/ytdlp/status", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert "available" in data
        assert data["available"] is True


class TestDownloadAPI:
    """Tests for /api/download/* endpoints."""

    @pytest.mark.asyncio
    async def test_list_downloads_empty(self, client):
        resp = await client.get("/api/downloads", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert "queue" in data
        assert "history" in data
        assert "recent" in data

    @pytest.mark.asyncio
    async def test_download_video_invalid_url(self, client):
        # Invalid URL is rejected upfront with 400
        resp = await client.post(
            "/api/download/video",
            json={"url": "not-a-url", "quality": "source"},
         timeout=10.0)
        assert resp.status_code == 400
        assert "http" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_download_clip_invalid_url(self, client):
        # Invalid URL is rejected upfront with 400
        resp = await client.post(
            "/api/download/clip",
            json={"url": "not-a-url", "quality": "source"},
         timeout=10.0)
        assert resp.status_code == 400
        assert "http" in resp.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_download_video_missing_url(self, client):
        resp = await client.post("/api/download/video", json={}, timeout=10.0)
        assert resp.status_code == 422  # FastAPI validation error

    @pytest.mark.asyncio
    async def test_cancel_nonexistent(self, client):
        resp = await client.post("/api/download/dl_nonexistent/cancel", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert data["cancelled"] is False

    @pytest.mark.asyncio
    async def test_cancel_live_download_via_endpoint(self, client, monkeypatch):
        """POST /api/download/{id}/cancel returns 200 and cancels a live worker.

        The endpoint force-stops the worker via ``asyncio.to_thread`` so the
        ~2.5s _force_stop_download spin no longer blocks the event loop. This
        pins the behaviour (200 + cancelled:True + row gone), not the offload
        mechanism — the request still takes ~2.5s because the thread is awaited,
        but that is the whole point: it is off the loop, not faster.
        """
        from services import ytdlp_service

        in_worker = threading.Event()

        def _blocking_dl(url, output_path, cancel_event=None, **kwargs):
            in_worker.set()
            assert cancel_event.wait(20), "cancel never signalled the worker"
            raise ytdlp_service.CancelledError("cancelled via endpoint")

        # Bind the router's module-global download_mgr to the deps singleton the
        # rest of this test talks to, so the endpoint acts on our downloads.
        import routers.downloads as downloads_router
        monkeypatch.setattr(downloads_router, "download_mgr", download_mgr)

        dl_id = download_mgr.start_download(
            url="https://twitch.tv/videos/2000001",
            output_file=r"C:\tmp\cancel_endpoint.mp4",
            download_id="dl_cancel_endpoint",
            download_func=_blocking_dl,
        )
        assert in_worker.wait(10), "worker never reached the download func"

        resp = await client.post(f"/api/download/{dl_id}/cancel", timeout=10.0)
        assert resp.status_code == 200
        data = resp.json()
        assert data["cancelled"] is True

        # Row must actually be gone (not just reported cancelled).
        assert download_mgr.get(dl_id) is None
        assert dl_id not in {
            e.get("download_id") for e in download_mgr._db.queue
        }

    @pytest.mark.asyncio
    async def test_get_nonexistent(self, client):
        resp = await client.get("/api/download/dl_nonexistent", timeout=10.0)
        assert resp.status_code == 404


class TestDownloadManagerRaceConditions:
    """Test potential race conditions in download manager."""

    def test_start_multiple_downloads_rapidly(self):
        """Test that starting multiple downloads rapidly doesn't mix up URLs."""
        mgr = DownloadManager(max_workers=2)
        ids = []
        for i in range(5):
            dl_id = mgr.start_download(
                url=f"https://twitch.tv/videos/{1_000_000 + i}",
                output_file=rf"C:\tmp\{i}.mp4",
            )
            ids.append(dl_id)

        state = mgr.get_active_and_history()
        queue = state["queue"]
        # Verify each download has the correct URL
        for dl_id, expected_url in zip(
            ids,
            [f"https://twitch.tv/videos/{1_000_000 + i}" for i in range(5)],
        ):
            found = [d for d in queue if d.download_id == dl_id]
            assert len(found) == 1
            assert found[0].url == expected_url

    def test_cancel_specific_download(self):
        """Test that cancelling one download doesn't affect others."""
        from services.ytdlp_service import CancelledError

        # the fake twitch URLs fail on the real network (~8s), racing
        # the cancel — both workers would be gone by the time we assert. Block
        # until the cancel event so the test is deterministic and offline.
        def _blocking_dl(url, output_path, cancel_event=None, **kwargs):
            if cancel_event is not None:
                _wait_cancel_event(cancel_event)
            raise CancelledError("test cancelled")

        mgr = DownloadManager(max_workers=2)
        try:
            # Numeric IDs: the queue filter is_sensible_vod_url requires
            # twitch /videos/<id> with id >= 1_000_000 — the old literal
            # "1_000_001" strings matched only "1" and were dropped from
            # the queue, so id2 could never be found.
            id1 = mgr.start_download(
                url="https://twitch.tv/videos/1000001",
                output_file=r"C:\tmp\1.mp4",
                download_func=_blocking_dl,
            )
            id2 = mgr.start_download(
                url="https://twitch.tv/videos/1000002",
                output_file=r"C:\tmp\2.mp4",
                download_func=_blocking_dl,
            )

            # Cancel only the first
            result = mgr.cancel(id1)
            assert result is True

            state = mgr.get_active_and_history()
            queue = state["queue"]
            # id1 should be gone, id2 should remain
            assert not any(d.download_id == id1 for d in queue)
            assert any(d.download_id == id2 for d in queue)
        finally:
            # Stop the still-blocking id2 worker so the executor threads exit.
            mgr.cancel(id2)
            mgr._executor.shutdown(wait=True)

    def test_download_state_isolation(self):
        """Test that each download's state is isolated."""
        mgr = DownloadManager(max_workers=2)
        id1 = mgr.start_download(
            url="https://twitch.tv/videos/1_000_001",
            output_file=r"C:\tmp\1.mp4",
            title="Video 1",
            channel="Channel 1",
        )
        id2 = mgr.start_download(
            url="https://twitch.tv/videos/1_000_002",
            output_file=r"C:\tmp\2.mp4",
            title="Video 2",
            channel="Channel 2",
        )

        s1 = mgr.get(id1)
        s2 = mgr.get(id2)

        assert s1.title == "Video 1"
        assert s1.channel == "Channel 1"
        assert s2.title == "Video 2"
        assert s2.channel == "Channel 2"
        assert s1.url != s2.url


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
