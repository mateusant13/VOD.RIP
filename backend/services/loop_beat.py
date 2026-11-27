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

import asyncio
import logging
import sys
import threading
import os
import time
import traceback
from typing import Optional

# A continuous stall past this ceiling is unrecoverable: a synchronous call on
# the loop cannot be interrupted by another callback, and the supervisor's
# health probe tolerates 300 s of silence ("slow but serving"). 120 s is 2.7x
# the longest legitimate blocked sweep measured on this box (45 s, 2026-11-27),
# so a real sweep recovers long before the exit fires.
_STALL_EXIT_DEFAULT_S = 120.0


def _stall_ceiling_s() -> float:
    """Env override for the terminal ceiling; <=0 disables the exit."""
    raw = os.environ.get("VODRIP_LOOP_STALL_EXIT_S")
    if raw is None:
        return _STALL_EXIT_DEFAULT_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _STALL_EXIT_DEFAULT_S

# Module-level on purpose: the watchdog thread and the event loop are in the
# same process, and this must be readable without awaiting anything (a loop that
# cannot answer a probe cannot answer an await either).
_LOCK = threading.Lock()
_BEAT_AT = 0.0
_BEAT_COUNT = 0
_STALL_DUMP_STARTED = False
# `beat()` runs on the loop thread; recording its ident there lets a plain
# thread resolve THAT frame with sys._current_frames().  faulthandler's
# all_threads dump is capped at 100 threads and walks newest-first, so in a
# process with >=100 threads the loop (created first) is silently dropped —
# measured 2026-11-26 on the 152.08 s stall: 204 threads, 100 blocks, no
# MainThread.  sys._current_frames() has no such cap.
_LOOP_THREAD_IDENT: Optional[int] = None
_LAG_WATCHDOG_STARTED = False
# The running loop, captured on the loop thread by `beat()`: a watchdog THREAD cannot
# obtain it, and `responsive()` needs to hand it a callback.
_LOOP = None
_LAG_STOP: Optional[threading.Event] = None


def loop_thread_stack() -> str:
    """The loop thread's Python stack, or a reason it was not observable."""
    ident = _LOOP_THREAD_IDENT
    if ident is None:
        return "  <loop thread has not beaten yet; no ident recorded>"
    frame = sys._current_frames().get(ident)
    if frame is None:
        return f"  <loop thread 0x{ident:08x} not in sys._current_frames()>"
    return "".join(traceback.format_stack(frame))


def install_lag_watchdog(
    *, threshold_ms: float = 1000.0, log: Optional[logging.Logger] = None
) -> None:
    """Log a WARNING naming what holds the loop when a beat is >threshold late.

    Permanent diagnostic, installed beside `install_stall_dump()` at boot.
    Sampling is 250 ms; the beat itself is 1 Hz, so a lag over 1 s is visible
    on the first sample after it happens.  The record goes to the LOGGER (not
    only to a file) with the lag in milliseconds and the *loop thread's*
    frame stack, so the line that froze the server is greppable in the same
    log as the request that timed out.

    Dedup: one WARNING per episode, then at most one every 5 s, capped at 5
    per episode (the same cap as the file dump).  A long stall must not turn
    into thousands of lines on a volume the stalled work is waiting behind.
    """
    global _LAG_WATCHDOG_STARTED, _LAG_STOP
    with _LOCK:
        if _LAG_WATCHDOG_STARTED:
            return
        _LAG_WATCHDOG_STARTED = True
        _LAG_STOP = threading.Event()
    stop = _LAG_STOP
    logger = log or logging.getLogger("VOD.RIP")
    limit_s = threshold_ms / 1000.0
    exit_s = _stall_ceiling_s()
    redump_s = 5.0
    max_per_episode = 5

    def _watch() -> None:
        peak = 0.0
        last_warn = 0.0
        warns = 0
        while not stop.is_set():
            stalled = age()
            if stalled is None or stalled <= limit_s:
                if peak > limit_s:
                    logger.warning(
                        "event loop recovered after %.0f ms stall (beats=%d)",
                        peak * 1000.0, snapshot()[1],
                    )
                peak = 0.0
                last_warn = 0.0
                warns = 0
                stop.wait(0.25)
                continue
            peak = max(peak, stalled)
            # `stalled` is the CONTINUOUS age of the last beat: any beat sets
            # _BEAT_AT and this arm resets. A warning nobody reads cannot
            # resurrect a loop stuck in a synchronous call, so end this
            # live-but-dead accept path and let the supervisor respawn us.
            if exit_s > 0 and stalled >= exit_s:
                try:
                    logger.critical(
                        "EVENT LOOP STALL EXIT: loop silent for %.1fs (> %.1fs ceiling, beats=%d) "
                        "— no callback can recover a wedged loop; loop thread stack:\n%s",
                        stalled, exit_s, snapshot()[1], loop_thread_stack(),
                    )
                finally:
                    os._exit(3)
            now = time.monotonic()
            if warns >= max_per_episode or (last_warn and now - last_warn < redump_s):
                stop.wait(0.25)
                continue
            last_warn = now
            warns += 1
            try:
                logger.warning(
                    "EVENT LOOP LAG %.0f ms (threshold %.0f ms, beats=%d) — loop thread stack:\n%s",
                    stalled * 1000.0, threshold_ms, snapshot()[1], loop_thread_stack(),
                )
            except Exception:  # noqa: BLE001 - a diagnostic must never fail the loop
                logger.debug("lag warning could not be logged", exc_info=True)
            stop.wait(0.25)

    threading.Thread(target=_watch, name="loop-lag-watchdog", daemon=True).start()


def beat() -> None:
    """Stamp one loop tick. Called from an asyncio task on the app's own loop."""
    global _BEAT_AT, _BEAT_COUNT, _LOOP_THREAD_IDENT, _LOOP
    if _LOOP_THREAD_IDENT is None:
        _LOOP_THREAD_IDENT = threading.get_ident()
    # Re-capture when the previous loop closed: a test (and a reload) starts a NEW
    # loop on a NEW thread, and a stale closed handle would answer 'not responsive'
    # for a healthy loop -- the false verdict this function exists to avoid.
    if _LOOP is None or _LOOP.is_closed():
        try:
            _LOOP = asyncio.get_running_loop()
        except RuntimeError:
            _LOOP = None
    with _LOCK:
        _BEAT_AT = time.monotonic()
        _BEAT_COUNT += 1


def responsive(timeout_s: float) -> bool:
    """Can the loop run a trivial callback RIGHT NOW?\r\n
\r\n
    THE MEASUREMENT THIS EXISTS FOR (2026-11-26/27): two states freeze the beat
    and silence every probe, and they demand opposite verdicts.
      busy   - a discovery sweep or yt-dlp extraction runs ON the loop thread, so
               the loop cannot start a callback: alive, late, must not be killed
               (measured 2026-11-27 01:14-01:17Z: 45 s of silence, then 200 in 17 ms);
      wedged - the loop sits idle in `_poll` and the ACCEPT PATH is gone, so a
               callback runs instantly while the socket never answers (measured
               2026-11-26, an hour of accepted-but-silent connections).
    """
    loop = _LOOP
    if loop is None or loop.is_closed():
        return False
    try:
        asyncio.run_coroutine_threadsafe(_noop(), loop).result(timeout_s)
    except (TimeoutError, RuntimeError):
        # A blocked loop (TimeoutError) or a loop this thread can no longer reach
        # (RuntimeError: closed / different thread) are the same answer to the caller
        # that asks 'can the loop run something right now?': no.
        return False
    return True

async def _noop() -> None:
    return None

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
        logging.getLogger("VOD.RIP").debug("stall dump sink unavailable", exc_info=True)
        return

    def _rotate_if_big() -> None:
        try:
            if sink.tell() > _MAX_BYTES:
                sink.close()
                os.replace(path, path + ".1")
                return open(path, "a", buffering=1, encoding="utf-8")
        except Exception:  # noqa: BLE001
            logging.getLogger("VOD.RIP").debug("stall dump rotation failed", exc_info=True)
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
                        logging.getLogger("VOD.RIP").debug("recovered-dump write failed", exc_info=True)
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
                sink.write(
                    "\n--- LOOP THREAD (sys._current_frames, NOT faulthandler: "
                    "the all_threads dump is capped at 100 and walks "
                    "newest-first, so it drops the loop thread in a busy "
                    "process; measured 2026-11-26 at 204 threads) ---\n"
                )
                _stack = loop_thread_stack()
                sink.write(_stack if _stack.endswith("\n") else _stack + "\n")
                faulthandler.dump_traceback(file=sink, all_threads=True)
                sink.flush()
                sink = _rotate_if_big()
            except Exception:  # noqa: BLE001
                logging.getLogger("VOD.RIP").debug("stall dump write failed", exc_info=True)
            time.sleep(0.2)

    _threading.Thread(target=_watch, name="loop-stall-dump", daemon=True).start()
