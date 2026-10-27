"""Name who held the yt-dlp gate, because the two answers need opposite fixes.

Measured 2026-10-27 (runs/TC-20261027-preview-3s.md §45): a Twitch VOD preview
answered its POST in 328-625 ms but reported `session_ready open_ms=6170..8070`.
Two very different worlds produce that number — the mux waited for the
process-wide yt-dlp gate behind a background clip download (a queueing defect
with a fix), or it worked for 7 s (a different problem entirely). The gate was
silent, so the log could not tell them apart.

These tests pin the line, not the timing: an interactive wait of 250 ms or more
logs the wait, the kind of holder that caused it, and how long that holder held.
"""

from __future__ import annotations

import logging
import pathlib
import sys
import threading
import time

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.ytdlp_guard import _PriorityGate  # noqa: E402


def _hold_in_background(gate, release: threading.Event) -> threading.Thread:
    def run():
        with gate.acquire(kind="background"):
            release.wait(5)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    time.sleep(0.15)  # let it take the gate
    return t


def test_a_contended_interactive_wait_names_the_holder(caplog):
    gate = _PriorityGate()
    release = threading.Event()
    _hold_in_background(gate, release)
    try:
        with caplog.at_level(logging.INFO, logger="services.ytdlp_guard"):
            with gate.acquire(kind="interactive"):
                pass
    finally:
        release.set()
    lines = [r.getMessage() for r in caplog.records if "ytdlp gate:" in r.getMessage()]
    assert lines, "a 250ms+ interactive wait logged nothing"
    line = lines[-1]
    assert "interactive waited" in line
    assert "held=background" in line, line
    assert "held_ms=0" not in line, line


def test_an_uncontended_grab_says_nothing(caplog):
    gate = _PriorityGate()
    with caplog.at_level(logging.INFO, logger="services.ytdlp_guard"):
        with gate.acquire(kind="interactive"):
            pass
    assert not [r for r in caplog.records if "ytdlp gate:" in r.getMessage()]


def test_the_gate_still_grants_interactive_before_a_queued_background():
    # The priority rule must survive the instrumentation: a queued background
    # caller waits while an interactive one that arrives LATER still goes first.
    gate = _PriorityGate()
    order: list[str] = []
    release = threading.Event()

    def hold():
        with gate.acquire(kind="background"):
            release.wait(5)

    def bg():
        with gate.acquire(kind="background"):
            order.append("queued-bg")

    def high():
        with gate.acquire(kind="interactive"):
            order.append("interactive")

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    time.sleep(0.2)
    threading.Thread(target=bg, daemon=True).start()
    time.sleep(0.1)
    hw = threading.Thread(target=high, daemon=True)
    hw.start()
    time.sleep(0.15)
    release.set()
    holder.join(3)
    hw.join(3)
    assert order and order[0] == "interactive", order
