"""HLS mux waits must refuse on expiry instead of hanging on a wedged peer."""
from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time

import pytest

from services import hidden_spawn, ytdlp_hls


def test_segment_ready_never_signalled_yields_typed_refusal(monkeypatch, caplog):
    monkeypatch.setattr(ytdlp_hls, "HLS_SEGMENT_READY_CEILING_SEC", 0.2)
    event = threading.Event()  # real primitive, deliberately never set
    with caplog.at_level(logging.ERROR, logger=ytdlp_hls.logger.name):
        started = time.monotonic()
        with pytest.raises(ytdlp_hls.HlsMuxWaitRefused):
            ytdlp_hls._wait_segment_ready(event, 7)
        elapsed = time.monotonic() - started
    assert elapsed < 1.0, elapsed
    assert "wait_refused" in caplog.text and "hls-segment/7" in caplog.text, caplog.text
    assert "segment-worker" in caplog.text, caplog.text


def test_segment_ready_happy_path_still_returns(monkeypatch):
    monkeypatch.setattr(ytdlp_hls, "HLS_SEGMENT_READY_CEILING_SEC", 2.0)
    event = threading.Event()

    def worker() -> None:
        time.sleep(0.05)
        event.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    started = time.monotonic()
    ytdlp_hls._wait_segment_ready(event, 0)
    elapsed = time.monotonic() - started
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert elapsed < 1.0, elapsed


def _spawn_sleeper() -> subprocess.Popen:
    return hidden_spawn.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **hidden_spawn.no_window_kwargs(),
    )


def test_ffmpeg_never_exits_yields_typed_refusal_and_kills_child(monkeypatch, caplog):
    monkeypatch.setattr(ytdlp_hls, "HLS_MUX_PROC_CEILING_SEC", 0.2)
    proc = _spawn_sleeper()
    try:
        with caplog.at_level(logging.ERROR, logger=ytdlp_hls.logger.name):
            started = time.monotonic()
            with pytest.raises(ytdlp_hls.HlsMuxWaitRefused):
                ytdlp_hls._wait_mux_proc(proc)
            elapsed = time.monotonic() - started
        assert elapsed < 2.0, elapsed
        assert proc.poll() is not None, "the wedged child was not killed"
        assert "wait_refused" in caplog.text and "hls-mux-proc" in caplog.text, caplog.text
        assert "ffmpeg/" in caplog.text, caplog.text
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_ffmpeg_happy_path_still_returns_exit_code(monkeypatch):
    monkeypatch.setattr(ytdlp_hls, "HLS_MUX_PROC_CEILING_SEC", 5.0)
    proc = hidden_spawn.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **hidden_spawn.no_window_kwargs(),
    )
    try:
        assert ytdlp_hls._wait_mux_proc(proc) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
