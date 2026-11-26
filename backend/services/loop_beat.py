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
_STALL_DUMP_STARTED = False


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


# ---------------------------------------------------------------------------
# THE FORE-AFTER-EVENT OF 2026-11-19 08:12:09Z: `listener watchdog: strike 3/3
# verdict=silent loop_beat=307->307` and then `nothing is listening on
# 127.0.0.1:7897 after 3 checks - exiting`. The loop made no progress for 34 s
# while worker threads kept logging, and NOTHING recorded what held it: the
# watchdog's verdict was the only trace, and an exit code does not name a call.
#
# So this observer lives on a THREAD, reads the beat the loop publishes, and
# when the beat goes stale it dumps every thread's Python stack to a file of its
# own. Not to stderr on purpose: the log sink is one of the suspects, so a dump
# into that pipe could be stuck behind the very write being asked about.
#
# What the dump can distinguish:
#   * the SAME loop-thread stack across 4 s re-dumps -> one call is blocking
#     (a lock wait, a synchronous socket/disk read, a `time.sleep`);
#   * a CHANGING loop-thread stack, always near `_run_once` -> the loop is
#     running but starving: callback volume, GIL contention, a slow executor.
# Absence of ANY dump while `/api/health` reports a climbing `loop_beat_age_s`
# is a third answer: this thread never got scheduled, so the whole interpreter
# is inside one GIL-holding C call.
# ---------------------------------------------------------------------------
_STALL_DUMP_S = 2.0
_STALL_REDUMP_S = 4.0


def install_stall_dump(path: str = "tmp/loop-stall.log", threshold_s: float = _STALL_DUMP_S) -> None:
    """Start the stall observer (idempotent). It only writes while stalled."""
    global _STALL_DUMP_STARTED
    with _LOCK:
        if _STALL_DUMP_STARTED:
            return
        _STALL_DUMP_STARTED = True
    import faulthandler
    import os
    import threading as _threading

    # A STORE DECLARES A CAP. MEASURED 2026-11-26: one stalled process wrote
    # 42 397 246 B here (830 episodes, each dump ~50 KB) with no bound, on the
    # same volume the stalled work was waiting on - the diagnostic made the
    # stall it was recording worse. Rotate at 16 MB, keep ONE generation, and
    # stop dumping after MAX_DUMPS_PER_EPISODE so a long stall costs a fixed
    # amount instead of growing until recovery.
    _MAX_BYTES = 16 * 1024 * 1024
    try:
        if os.path.getsize(path) > _MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        sink = open(path, "a", buffering=1, encoding="utf-8")
    except Exception:  # noqa: BLE001 - a diagnostic must never fail the boot
        return

    def _rotate_if_big() -> None:
        try:
            if sink.tell() > _MAX_BYTES:
                sink.close()
                os.replace(path, path + ".1")
                return open(path, "a", buffering=1, encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return sink

    _MAX_DUMPS_PER_EPISODE = 5

    def _watch() -> None:
        nonlocal sink
        peak = 0.0
        last_dump = 0.0
        dumps_this_episode = 0
        while True:
            stalled = age()
            if stalled is None:
                time.sleep(0.2)
                continue
            if stalled <= threshold_s:
                dumps_this_episode = 0
                if peak > threshold_s:
                    try:
                        sink.write(
                            f"--- recovered after peak {peak:.2f}s "
                            f"(beats={snapshot()[1]}) ---\n"
                        )
                        sink.flush()
                    except Exception:  # noqa: BLE001
                        pass
                peak = 0.0
                last_dump = 0.0
                time.sleep(0.2)
                continue
            peak = max(peak, stalled)
            now = time.monotonic()
            if last_dump and (now - last_dump) < _STALL_REDUMP_S:
                time.sleep(0.2)
                continue
            last_dump = now
            if dumps_this_episode >= _MAX_DUMPS_PER_EPISODE:
                # One stall is one diagnosis: the first dumps already name the
                # blocking call, so the remaining minutes cost nothing.
                peak = max(peak, stalled)
                time.sleep(1.0)
                continue
            dumps_this_episode += 1
            try:
                names = {t.ident: t.name for t in _threading.enumerate()}
                sink.write(
                    f"\n=== LOOP STALL pid={os.getpid()} age={stalled:.2f}s "
                    f"beats={snapshot()[1]} threads={len(names)} "
                    f"at {time.strftime('%Y-%m-%dT%H:%M:%S')} ===\n"
                    "thread ids below map to: "
                    + ", ".join(f"0x{ident:08x}={name}" for ident, name in names.items())
                    + "\n"
                )
                faulthandler.dump_traceback(file=sink, all_threads=True)
                sink.flush()
                sink = _rotate_if_big()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.2)

    _threading.Thread(target=_watch, name="loop-stall-dump", daemon=True).start()
