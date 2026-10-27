"""In-process liveness of the asyncio event loop.

WHY THIS EXISTS (measured 2026-10-27, owner-visible)

`run.py`'s listener watchdog probes `127.0.0.1:7897` with an HTTP/1.0 request. On
this box a *loaded* loop and a *dead* loop look identical from a socket: both
accept the connection (the kernel completes the handshake from the listen
backlog) and both can stay silent past the probe budget.

That ambiguity killed a live server at 19:18:18 the same day:

    22:18:14.740  live_keepwarm ... (the keeper thread was working, on the dot)
    22:18:18.375  ERROR listener watchdog: nothing is listening ... after 3 checks - exiting
    22:18:18.611  API crashed (code 1) — restarting in 3s

The server had answered a playlist in 453 ms twenty-three seconds earlier. It
was starved (GIL/CPU contention: 29 python children, yt-dlp clip waves, a disk
measured at 274 ms sustained latency), not gone. Killing it tore down every open
preview session, and the browser's players — still polling the old session ids —
answered 404 `Unknown preview resource` forever. The owner saw "every YouTube,
Twitch and Kick video loads infinitely".

So the loop publishes a beat from inside itself. A watchdog that sees the beat
ADVANCE between two silent probes knows the loop is alive and merely late, which
is the exact case it must not kill; a frozen beat plus a refused connection is
the zombie it was written to catch.
"""

from __future__ import annotations

import threading
import time

# Module-level on purpose: the watchdog thread and the event loop are in the
# same process, and this must be readable without awaiting anything (a loop that
# cannot answer a probe cannot answer an await either).
_LOCK = threading.Lock()
_BEAT_AT = 0.0
_BEAT_COUNT = 0


def beat() -> None:
    """Stamp one loop tick. Called from an asyncio task on the app's own loop."""
    global _BEAT_AT, _BEAT_COUNT
    with _LOCK:
        _BEAT_AT = time.monotonic()
        _BEAT_COUNT += 1


def snapshot() -> tuple[float, int]:
    """(monotonic seconds of the last beat, ticks so far). (0.0, 0) before boot."""
    with _LOCK:
        return _BEAT_AT, _BEAT_COUNT


def age() -> float | None:
    """Seconds since the last beat, or None when the loop never beat at all."""
    at, _ = snapshot()
    return None if at <= 0.0 else time.monotonic() - at
