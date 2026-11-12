"""A click joins a RUNNING preflight mux, never a merely queued one.

Measured 2026-11-09 on the owner's box: the 8th warm YouTube row opened at
4013 ms while Kick/Twitch rows (which never pay a window-HLS mux) opened at
371-1006 ms. `_PREFLIGHT_MUX_INFLIGHT` is registered at ENQUEUE time and the
preflight runs on GESTURE_WARM_EXECUTOR (2 workers shared with the resolve
wave), so a click could "join" a mux that had not started and wait the whole
queue plus the mux. `_PREFLIGHT_MUX_STARTED` is what tells the two apart; the
join now probes it for 150 ms and muxes on the interactive lane otherwise.

The assertion is TIME, because the defect is time: the stalled arm must return
in well under the 2.0 s join budget. The old code cannot pass this file.
"""
from __future__ import annotations

import threading
import time
import types

from services.preview import warm as warm_mod
from services.preview import _state


def _session(url: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        vod_url=url,
        prefer_height=360,
        window_hls_mux_start=0.0,
    )


def _clear(key: str) -> None:
    warm_mod._PREFLIGHT_MUX_INFLIGHT.pop(key, None)
    _state._PREFLIGHT_MUX_STARTED.pop(key, None)


def test_a_queued_preflight_is_not_joined():
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    key = "dQw4w9WgXcQ:360"
    _clear(key)
    # Registered but never picked up by a worker: exactly a queued preflight.
    warm_mod._PREFLIGHT_MUX_INFLIGHT[key] = threading.Event()
    started = time.monotonic()
    try:
        assert warm_mod._try_adopt_preflight_mux(_session(url)) is False
        # ...and the queued job is told to stand down, so the two muxes are one.
        assert key in _state._PREFLIGHT_MUX_ABANDONED, (
            "the click took the mux but left the queued preflight armed: two ffmpeg runs for one row"
        )
    finally:
        _clear(key)
        _state._PREFLIGHT_MUX_ABANDONED.discard(key)
    elapsed = time.monotonic() - started
    assert elapsed < 0.6, f"a queued preflight held the click {elapsed:.2f}s (join budget is 2.0s)"


def test_a_running_preflight_is_joined_and_returns_at_once():
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    key = "dQw4w9WgXcQ:360"
    _clear(key)
    done = threading.Event()
    done.set()  # the running preflight has already finished its mux
    warm_mod._PREFLIGHT_MUX_INFLIGHT[key] = done
    started_ev = threading.Event()
    started_ev.set()  # and it really was running
    _state._PREFLIGHT_MUX_STARTED[key] = started_ev
    began = time.monotonic()
    try:
        warm_mod._try_adopt_preflight_mux(_session(url))
    finally:
        _clear(key)
    assert time.monotonic() - began < 0.6
