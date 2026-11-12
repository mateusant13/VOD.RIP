"""Force-stopping a download must not spend its catch window when there is
nothing left to catch — and must still re-kill a child while one could respawn.

Measured 2026-11-05 before the fix: every cancel took the full 2.5 s deadline
(2.58 s worst, 10/10 iterations) even when the worker had already unwound, so
the Cancel button and every queue removal paid 2.5 s of pure delay. The window
exists for ONE reason — yt-dlp spawns ffmpeg per phase, so a child can appear
while the worker is still unwinding — and both arms below pin that reason: it
closes early only when the worker owns nothing AND no child is registered.
"""
from __future__ import annotations

import time

import pytest

from download_test_utils import install_daemon_pool, purge_download_manager
from services.download_manager import DownloadManager


@pytest.fixture(autouse=True)
def _bounded_teardown(monkeypatch):
    install_daemon_pool(monkeypatch)
    created: list = []
    original_init = DownloadManager.__init__

    def _track_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(DownloadManager, "__init__", _track_init)
    yield
    for mgr in created:
        purge_download_manager(mgr)


def test_force_stop_returns_at_once_when_nothing_is_alive():
    mgr = DownloadManager(max_workers=1)
    t0 = time.monotonic()
    mgr._force_stop_download("dl_nothing_registered")
    spent = time.monotonic() - t0
    assert spent < 1.0, f"force-stop spent {spent:.2f}s with nothing alive (window is 2.5 s)"


def test_force_stop_keeps_killing_while_a_child_is_registered(monkeypatch):
    """A registered child is the exact reason the window exists: no early exit."""
    mgr = DownloadManager(max_workers=1)
    kills: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        "services.download_manager.kill_download_ffmpeg_pids",
        lambda did, remove=False: kills.append((did, remove)),
    )
    monkeypatch.setattr(
        "services.download_manager.download_ffmpeg_pid_count", lambda did: 1
    )
    t0 = time.monotonic()
    mgr._force_stop_download("dl_child_alive")
    spent = time.monotonic() - t0
    sweeps = [k for k in kills if not k[1]]
    assert spent >= 2.4, f"window closed after {spent:.2f}s with a live child registered"
    assert len(sweeps) >= 15, f"only {len(sweeps)} kill sweeps in the window"
    assert any(k[1] for k in kills), "the final registry purge never ran"


def test_force_stop_keeps_the_window_while_the_worker_still_owns_the_id(monkeypatch):
    """Status is still running and the ownership token is present: no early exit."""
    mgr = DownloadManager(max_workers=1)
    monkeypatch.setattr(mgr, "_has_active_runtime", lambda did: True)
    monkeypatch.setattr(
        "services.download_manager.download_ffmpeg_pid_count", lambda did: 0
    )
    monkeypatch.setattr(
        "services.download_manager.kill_download_ffmpeg_pids", lambda did, remove=False: None
    )
    t0 = time.monotonic()
    mgr._force_stop_download("dl_worker_alive")
    assert time.monotonic() - t0 >= 2.4
