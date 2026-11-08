"""A channel OPEN's Kick rows must run before the background sweep's.

Measured 2026-11-08 on `ch_mst3y6nj` (jb_sniper): 8 Kick URLs admitted in two
4-URL batches (`{"kick": 4, "skipped": []}` twice), and 0 new heads in 480 s
while the same channel's Twitch half finished in seconds. The lane was a plain
`threading.Lock`: every admitted row spawned a thread that raced for it, so the
channel the person had just opened queued behind whatever the sweep had already
admitted. The lane is one ordered deque drained by one worker now, and a wave
(`wave=True`) is inserted at its front and evicts the rows furthest from
running when the lane is full.

This pins the ORDER, not the timing: the first capture is held open while the
opened channel's block is admitted, so the sequence after it is decided by the
lane and nothing else.
"""

from __future__ import annotations

import pathlib
import sys
import threading
import time

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _fresh_module():
    import importlib

    sys.modules.pop("routers.preview", None)
    return importlib.import_module("routers.preview")


def test_the_opened_channels_kick_rows_are_captured_before_the_queued_sweep(monkeypatch):
    P = _fresh_module()
    order: list[str] = []
    in_flight = threading.Event()
    release = threading.Event()

    def fake_capture(url: str, height: int) -> None:
        order.append(url)
        if len(order) == 1:
            in_flight.set()
            release.wait(5.0)

    monkeypatch.setattr(P, "_kick_capture", fake_capture)

    sweep = [f"https://kick.com/sweep/videos/s{i}" for i in range(6)]
    opened = [f"https://kick.com/opened/videos/o{i}" for i in range(4)]

    assert P._kick_wave_admit(sweep, 720, wave=False) == [], "six rows fit the lane"
    assert in_flight.wait(5.0), "the sweep's first row is mid-capture"
    assert P._kick_wave_pending <= P._KICK_WAVE_MAX_PENDING

    # The sweep is mid-flight and its queue is 5 rows deep; 6 admitted + 4
    # wanted does not fit the bound, so the two rows furthest from running give
    # up their place — and they come back NAMED, never silently dropped.
    refused = P._kick_wave_admit(opened, 720, wave=True)
    assert sorted(refused) == sorted(sweep[4:]), refused
    assert P._kick_wave_pending <= P._KICK_WAVE_MAX_PENDING, P._kick_wave_pending

    release.set()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and (P._kick_wave_pending or len(order) < 8):
        time.sleep(0.02)

    assert order[0] == sweep[0], order
    # Everything the opened channel asked for ran before every queued sweep row.
    assert order[1:] == opened + sweep[1:4], order
    assert P._kick_wave_pending == 0, P._kick_wave_pending
