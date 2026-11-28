"""Structured preview timing — logs to npm run dev / uvicorn console.

The console is not a record: a dev server started from a terminal loses every
line the moment the window scrolls away, so the owner's "clicked preview, stuck
forever" report had nothing to read (measured 2026-11-08: three independent
probes showed the same build playing a live preview in 1.8 s and a VOD click in
475 ms, and there was no way to see WHICH request his own click paid). Every
event is therefore also appended, one JSON object per line, to
``state/preview-timing.jsonl`` (rotated at 2 MB), so the next report is answered
by a file instead of by a reproduction attempt.
"""
from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import pathlib
import queue
import sys
import tempfile
import threading
import time
from typing import Optional

_DEFAULT_TIMING_LEDGER = pathlib.Path(__file__).resolve().parent.parent.parent / "state" / "preview-timing.jsonl"
_TIMING_LEDGER = _DEFAULT_TIMING_LEDGER

# A TEST MUST NOT WRITE THE PRODUCT'S LEDGER (measured 2026-11-26). The pytest
# arms `sid=live0001` / `sid=live-hed` appended their synthetic serves to
# `state/preview-timing.jsonl`, so every ledger-derived number described the
# SUITE, not the product: the budget rail read a `playlist_serve p95 = 3 000 ms`
# that was a test's own timeout (`fp=9b812c38 path=fetched segs=0`), and a
# fingerprint hunt spent a minute on a row only the suite emits.
# `PYTEST_CURRENT_TEST` is set by pytest for the duration of a test and absent
# outside it; the path is therefore resolved PER WRITE, never at import (the
# import happens during collection, when the variable does not exist yet).
# An explicit `VODRIP_PREVIEW_TIMING_LEDGER` still wins, for a probe that wants
# the real file while it runs under pytest.
def _ledger_path() -> pathlib.Path:
    explicit = os.environ.get("VODRIP_PREVIEW_TIMING_LEDGER", "").strip()
    if explicit:
        return pathlib.Path(explicit)
    # A caller that already redirected the module global wins: the pytest branch
    # exists to keep the SUITE off the product's `state/` file, not to override a
    # test (or a probe) that pointed the ledger somewhere of its own. Measured
    # 2026-11-27: six liveness arms monkeypatch `_TIMING_LEDGER` to a `tmp_path`
    # and then asserted on a file the drainer never wrote, because this function
    # answered with the pid-keyed temp path instead - the arms could not fail for
    # the reason they were written for.
    if _TIMING_LEDGER != _DEFAULT_TIMING_LEDGER:
        return _TIMING_LEDGER
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return pathlib.Path(tempfile.gettempdir()) / f"vodrip-preview-timing-test-{os.getpid()}.jsonl"
    return _TIMING_LEDGER

_TIMING_LEDGER_MAX_BYTES = 2 * 1024 * 1024
_TIMING_LEDGER_LOCK = threading.Lock()

# THE EVENT LOOP MUST NEVER TAKE `_TIMING_LEDGER_LOCK`, AND MUST NEVER WRITE A
# FILE FOR A MEASUREMENT. `log_preview_timing` is called ON THE LOOP from
# `POST /api/preview/timing` (the client's beacon on every milestone),
# `preview_session_seek` and `preview_create_session`; `_append_ledger` writes
# `state/preview-timing.jsonl` under a process-wide lock that every worker thread
# (proxy, hls, warm) also takes. So when a worker's write is slow, the LOOP is
# the waiter.
#
# Measured 2026-11-19 with tmp/timing_loop_control.py: a thread holding that lock
# for 3 s blocked the loop's emit for 2 703 ms and stopped a 100 ms ticker for
# 2.70 s. On the 08:11:37Z freeze the same path produced 28 s with no log line
# from any thread, then 12 `VOD.RIP.preview_timing` lines inside 322 ms (the
# queued writers released at once), while `loop_beat` stayed at 307 ticks and
# run.py's listener watchdog exited a live server - taking every open preview
# session with it.
#
# So an emit that comes FROM THE LOOP is a bounded queue put; ONE daemon drainer
# does the ledger append, the log line and the stdout mirror. Callers already off
# the loop (worker threads, the ledger reader) keep the direct synchronous write:
# the drainer exists to protect the loop, not to move other threads' work.
_EMIT_QUEUE: "queue.Queue[tuple[str, dict]]" = queue.Queue(maxsize=4096)
_EMIT_DRAINER_LOCK = threading.Lock()
_EMIT_DRAINER_STARTED = False
_EMIT_DRAINER_THREAD: Optional[threading.Thread] = None
_EMIT_DROPPED = 0
_EMIT_DROP_REPORT_EVERY = 100

# WRITE FAILURES ARE EVIDENCE, NOT NOISE (measured 2026-11-26). Every failure
# used to be swallowed at DEBUG and, worse, the ROTATION was inside the same
# `try` as the append: `os.replace` raises `PermissionError [WinError 32]` on
# Windows whenever ANY other handle holds the ledger open (the Node labeler in
# `scripts/verify-live-preview-3s.mjs` reads the tail on every poll, and
# `scripts/probe-live-start.py` reads it row by row), and once the file is over
# 2 MB every later append retried that replace and lost its row too. Measured
# with a reader holding the file open: 0 of 10 rows landed, the file never
# rotated, and not one line reached the log - a live product answering requests
# with a ledger that had silently stopped. So: rotation is housekeeping and may
# never cost a row; a failed write gets ONE rate-limited WARNING carrying the
# exception (a counter would be a second surface nobody reads);
# `state/preview-timing.jsonl` gets a `heartbeat` row a minute (~150 B) whose
# absence, or whose `write_failures=` going up, is readable without the code.
_LEDGER_WRITES_OK = 0
_LEDGER_WRITE_FAILURES = 0
_WRITE_WARN_EVERY_S = 60.0
_WRITE_WARN_LAST = 0.0
_WRITE_WARN_SUPPRESSED = 0
_ROTATE_RETRY_S = 30.0
_ROTATE_RETRY_AT = 0.0

_HEARTBEAT_SECONDS = 60.0
_HEARTBEAT_LOCK = threading.Lock()
_HEARTBEAT_STOP = threading.Event()
_HEARTBEAT_STARTED = False


def _now_iso() -> str:
    """UTC with a trailing `Z`, the same clock the API log prefix and every
    consumer of this ledger uses. It used to be `time.strftime`, i.e. LOCAL
    time with no offset, so a 14:53 row meant 17:53Z and
    `scripts/verify-owner-browser-arms.mjs` (which compares against
    `new Date(t0).toISOString()`) saw every fresh row as older than its window
    and broke out of the tail scan before the first match. Measured
    2026-11-26, UTC-3 box: the ledger minute +3 h lined up with the API's
    `/api/preview/` per-minute counts almost exactly."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _emit_now(line: str, record: dict) -> None:
    """The whole emit on the CALLER's thread: ledger line, log line, mirror."""
    _append_ledger(record)
    logger.info(line)
    # Mirror to inherited stdout ONLY when the logger will not emit. The mirror
    # existed because a uvicorn dev config swallowed child loggers, but with
    # run.py's config the logger DOES emit, so every timing event was written
    # twice into the same dev log - measured 2026-11-05: of 184 `(sid, fp)` keys
    # in `tmp/vodrip-devall-api.log`, 143 "duplicate" upstream_playlist fetches
    # were this double write, and only 8 were real (all at the 2 s live TTL).
    # A measurement surface that duplicates itself corrupts every census taken
    # from it, and it costs an extra flush per served fragment (PS20).
    if not logger.isEnabledFor(logging.INFO):
        _safe_stdout_write(line)


def _flush_emits_at_exit() -> None:
    """Give the drainer up to 2 s to empty the queue, then leave.

    Losing the last lines of a ledger at shutdown is acceptable; hanging the
    shutdown is not, so this waits on a deadline and never joins a thread that
    may be blocked in a file write.
    """
    deadline = time.monotonic() + 2.0
    while _EMIT_QUEUE.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.05)


def _start_drainer_locked() -> None:
    global _EMIT_DRAINER_STARTED, _EMIT_DRAINER_THREAD
    if _EMIT_DRAINER_STARTED and _EMIT_DRAINER_THREAD is not None \
            and _EMIT_DRAINER_THREAD.is_alive():
        return
    if _EMIT_DRAINER_STARTED:
        # A drainer that DIED leaves every later emit queued forever and the
        # ledger frozen with no line anywhere saying so. Restart it and say it
        # once: a restart is evidence the writer died, which is the thing the
        # next reader needs to know.
        logger.warning(
            "preview_timing: the ledger drainer thread had died - restarting it "
            "(%d line(s) were queued and the ledger was frozen until now)",
            _EMIT_QUEUE.qsize(),
        )
    else:
        atexit.register(_flush_emits_at_exit)
    _EMIT_DRAINER_STARTED = True
    _EMIT_DRAINER_THREAD = threading.Thread(
        target=_drain_emits, name="preview-timing-writer", daemon=True
    )
    _EMIT_DRAINER_THREAD.start()


def _drain_emits() -> None:
    while True:
        line, record = _EMIT_QUEUE.get()
        try:
            _emit_now(line, record)
        except Exception:  # noqa: BLE001 - a measurement must never break a preview
            # A warning with the exception, not a DEBUG that nobody reads: this
            # loop IS the ledger, and a swallowed row is a blind verdict later.
            logger.warning("preview_timing: drain swallowed one line", exc_info=True)
        finally:
            _EMIT_QUEUE.task_done()


def _emit(line: str, record: dict) -> None:
    """Emit from any thread. From the loop this is a bounded put, never a write."""
    global _EMIT_DROPPED
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _emit_now(line, record)
        return
    with _EMIT_DRAINER_LOCK:  # only around the one-time thread start
        _start_drainer_locked()
    try:
        _EMIT_QUEUE.put_nowait((line, record))
    except queue.Full:
        # DROP, never block: an unbounded or blocking queue would just move the
        # freeze. A silent drop is the class of defect this repo keeps paying
        # for, so the first drop of each hundred says so once.
        _EMIT_DROPPED += 1
        if _EMIT_DROPPED % _EMIT_DROP_REPORT_EVERY == 1:
            logger.warning(
                "preview_timing: emit queue full (%d) - %d line(s) dropped so far; "
                "the ledger writer is behind and the loop did NOT wait",
                _EMIT_QUEUE.maxsize,
                _EMIT_DROPPED,
            )


def _warn_ledger_write_failure(exc: BaseException) -> None:
    """ONE rate-limited WARNING carrying the exception; never DEBUG, never silent.

    The ledger is the product's evidence for every latency claim, so a write
    that fails is a fact about the product, not a detail: `log_preview_timing`
    already promises "one line per milestone", and the callers trust it. The
    price is bounded - the first failure logs in full, later ones inside
    `_WRITE_WARN_EVERY_S` only bump a counter printed by the next line that
    does get out, so a dead disk does not flood the console at the rate of the
    segments it is serving.
    """
    global _WRITE_WARN_LAST, _WRITE_WARN_SUPPRESSED
    now = time.monotonic()
    if now - _WRITE_WARN_LAST >= _WRITE_WARN_EVERY_S:
        suppressed = _WRITE_WARN_SUPPRESSED
        _WRITE_WARN_LAST = now
        _WRITE_WARN_SUPPRESSED = 0
        logger.warning(
            "preview_timing: ledger write FAILED (%d failure(s) so far, %d "
            "suppressed since the last warning) at %s: %s: %s",
            _LEDGER_WRITE_FAILURES,
            suppressed,
            _ledger_path(),
            type(exc).__name__,
            exc,
            exc_info=True,
        )
    else:
        _WRITE_WARN_SUPPRESSED += 1


def _rotate_ledger_once_due() -> None:
    """Rotate strictly as housekeeping: a failure may never cost a row.

    Windows refuses `os.replace` with `PermissionError [WinError 32]` while any
    other handle holds the file open, and the ledger is read live by the Node
    labeler in `scripts/verify-live-preview-3s.mjs` and by
    `scripts/probe-live-start.py`. The pre-fix code ran the replace inside the
    append's `try`, so a busy reader cost the row being written AND every row
    after it (measured 2026-11-26: 0 of 10 rows landed, the file never
    rotated, no log line anywhere). Rotation is retried after
    `_ROTATE_RETRY_S` instead of on every append, so a long reader costs one
    failed `os.replace` per interval rather than one per segment.
    """
    global _ROTATE_RETRY_AT
    if time.monotonic() < _ROTATE_RETRY_AT:
        return
    try:
        ledger = _ledger_path()
        if ledger.stat().st_size <= _TIMING_LEDGER_MAX_BYTES:
            return
    except FileNotFoundError:
        return
    except OSError:
        # Even the size probe failed; try again later rather than never.
        _ROTATE_RETRY_AT = time.monotonic() + _ROTATE_RETRY_S
        return
    try:
        os.replace(ledger, ledger.with_suffix(".jsonl.1"))
        _ROTATE_RETRY_AT = 0.0
    except OSError:
        # Somebody holds it open (the normal case: a live reader). The file just
        # keeps growing for a while - losing rows is the failure this guards.
        _ROTATE_RETRY_AT = time.monotonic() + _ROTATE_RETRY_S


def _append_ledger(record: dict) -> bool:
    """Append one line; never raises into a request path. True when it landed."""
    global _LEDGER_WRITES_OK, _LEDGER_WRITE_FAILURES
    try:
        with _TIMING_LEDGER_LOCK:
            ledger = _ledger_path()
            ledger.parent.mkdir(parents=True, exist_ok=True)
            _rotate_ledger_once_due()
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        _LEDGER_WRITES_OK += 1
        return True
    except Exception as exc:  # noqa: BLE001 - a measurement must never break a preview
        _LEDGER_WRITE_FAILURES += 1
        _warn_ledger_write_failure(exc)
        return False


logger = logging.getLogger("VOD.RIP.preview_timing")


def _ledger_health() -> dict:
    """Queue depth and write counters — the numbers a heartbeat row carries."""
    return {
        "queue_depth": _EMIT_QUEUE.qsize(),
        "queue_max": _EMIT_QUEUE.maxsize,
        "emit_dropped": _EMIT_DROPPED,
        "writes_ok": _LEDGER_WRITES_OK,
        "write_failures": _LEDGER_WRITE_FAILURES,
        "drainer_alive": bool(
            _EMIT_DRAINER_THREAD is not None and _EMIT_DRAINER_THREAD.is_alive()
        ),
    }


def _heartbeat_tick() -> None:
    """One `heartbeat` row: a dead ledger is then visible as an ABSENT stamp.

    Without this, a ledger whose writer stopped looks exactly like a product
    nobody clicked: the file just stops growing. A row a minute costs ~150 B
    (~220 KB/day at the 2 MB rotation) and turns "is the measurement surface
    alive?" into a fact anybody can read off the tail - it carries the queue
    depth and the write-failure count, so a writer that is behind or failing
    says so in its own last line instead of requiring the source.

    It goes through `_append_ledger` directly (not `_emit`): the heartbeat must
    be observable even when the queue is full, and it must never be dropped by
    the queue-full path it exists to report.
    """
    try:
        health = _ledger_health()
        ok = _append_ledger({
            "ts": _now_iso(),
            "platform": "system",
            "surface": "server",
            "event": "heartbeat",
            "open_ms": None,
            "seek_ms": None,
            "server_ms": None,
            "sid": "",
            "detail": " ".join(f"{k}={v}" for k, v in health.items()),
        })
        if not ok:
            logger.debug("preview_timing: heartbeat not written (append failed)")
    except Exception:  # noqa: BLE001 - a heartbeat must never break anything
        logger.warning("preview_timing: heartbeat failed", exc_info=True)


def _heartbeat_loop() -> None:
    while not _HEARTBEAT_STOP.wait(_HEARTBEAT_SECONDS):
        _heartbeat_tick()


def start_heartbeat() -> None:
    """Start the one-per-minute ledger stamp (idempotent, called from lifespan)."""
    global _HEARTBEAT_STARTED
    with _HEARTBEAT_LOCK:
        if _HEARTBEAT_STARTED:
            return
        _HEARTBEAT_STOP.clear()
        _HEARTBEAT_STARTED = True
    threading.Thread(target=_heartbeat_loop, name="preview-timing-heartbeat",
                     daemon=True).start()


def stop_heartbeat() -> None:
    """Stop the stamp (tests and lifespan shutdown)."""
    global _HEARTBEAT_STARTED
    _HEARTBEAT_STOP.set()
    with _HEARTBEAT_LOCK:
        _HEARTBEAT_STARTED = False


def _safe_stdout_write(line: str) -> None:
    """Write a line to stdout in a way that survives non-UTF-8 consoles.

    On Windows the inherited console is typically cp1252, which cannot
    encode characters like the U+2192 arrow ("\u2192"). A bare ``print``
    raises ``UnicodeEncodeError`` and aborts the caller. Encode as UTF-8
    with replacement and write to the raw buffer, falling back to a
    lossy ``print`` if even that is unavailable.
    """
    try:
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            buf.write((line + "\n").encode("utf-8", "replace"))
            buf.flush()
            return
    except Exception:
        logger.debug("preview_timing: swallowed in a best-effort path", exc_info=True)
    try:
        print(line, flush=True)
    except Exception:
        # Last-resort: drop unencodable chars and retry.
        try:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            logger.debug("preview_timing: swallowed in a best-effort path", exc_info=True)


def _platform_label(platform: str) -> str:
    p = (platform or "").strip()
    if not p:
        return "unknown"
    low = p.lower()
    if low == "youtube":
        return "YouTube"
    if low == "kick":
        return "Kick"
    if low == "twitch":
        return "Twitch"
    return p


# ── VOD warm misses (§58.3) ────────────────────────────────────────────────
#
# A channel-row expand that finds no warmable VOD entry is a SILENT miss: the
# gesture fires, no warm goes out, and the click later pays the cold resolve.
# Until this counter existed the only evidence was `session_created` returning at
# 313-328 ms instead of ~200 ms — which could equally mean "the warm was slow".
# The client reports each miss as a `vod_warm_miss` timing event; the population
# lives here so `/api/health` can answer "how often" on demand, the same rule §61
# applied to the playlist-body audit.
_VOD_WARM_MISS_LOCK = threading.Lock()
_VOD_WARM_MISSES = 0
_VOD_WARM_MISS_EMPTY_ROW = 0          # the row carried NO vodVideos yet
_VOD_WARM_MISS_NO_TWITCH_ENTRY = 0    # the row carried VODs, none warmable
_VOD_WARM_MISS_LAST_CHANNEL = ""


def note_vod_warm_miss(detail: str = "") -> None:
    """Count one expand that produced no warm. `detail` is the client's own
    `channel=<id> vod_videos=<n>` string; it decides which of the two causes the
    miss belongs to, and an unparseable detail still counts (a total that
    silently drops events is the defect this whole section is about)."""
    global _VOD_WARM_MISSES, _VOD_WARM_MISS_EMPTY_ROW, _VOD_WARM_MISS_NO_TWITCH_ENTRY
    global _VOD_WARM_MISS_LAST_CHANNEL
    vod_videos = None
    channel = ""
    for part in (detail or "").split():
        key, _, value = part.partition("=")
        if key == "vod_videos":
            try:
                vod_videos = int(value)
            except (TypeError, ValueError):
                vod_videos = None
        elif key == "channel":
            channel = value
    with _VOD_WARM_MISS_LOCK:
        _VOD_WARM_MISSES += 1
        if vod_videos == 0:
            _VOD_WARM_MISS_EMPTY_ROW += 1
        elif vod_videos is not None:
            _VOD_WARM_MISS_NO_TWITCH_ENTRY += 1
        if channel:
            _VOD_WARM_MISS_LAST_CHANNEL = channel


def vod_warm_miss_counters() -> dict:
    """Snapshot for `/api/health`. Reads the counters, never resets them."""
    with _VOD_WARM_MISS_LOCK:
        return {
            "vod_warm_misses": _VOD_WARM_MISSES,
            "vod_warm_misses_empty_row": _VOD_WARM_MISS_EMPTY_ROW,
            "vod_warm_misses_no_twitch_entry": _VOD_WARM_MISS_NO_TWITCH_ENTRY,
            "vod_warm_misses_last_channel": _VOD_WARM_MISS_LAST_CHANNEL,
        }


def __reset_vod_warm_misses_for_tests() -> None:
    global _VOD_WARM_MISSES, _VOD_WARM_MISS_EMPTY_ROW, _VOD_WARM_MISS_NO_TWITCH_ENTRY
    global _VOD_WARM_MISS_LAST_CHANNEL
    with _VOD_WARM_MISS_LOCK:
        _VOD_WARM_MISSES = 0
        _VOD_WARM_MISS_EMPTY_ROW = 0
        _VOD_WARM_MISS_NO_TWITCH_ENTRY = 0
        _VOD_WARM_MISS_LAST_CHANNEL = ""


def log_preview_timing(
    *,
    platform: str,
    surface: str,
    event: str,
    open_ms: Optional[float] = None,
    seek_ms: Optional[float] = None,
    session_id: str = "",
    server_ms: Optional[float] = None,
    detail: str = "",
) -> None:
    """One grep-friendly line per milestone (dev console)."""
    parts = [
        "PREVIEW_TIMING",
        f"platform={_platform_label(platform)}",
        f"surface={surface or 'main'}",
        f"event={event}",
    ]
    if open_ms is not None:
        parts.append(f"open_ms={open_ms:.0f}")
    if seek_ms is not None:
        parts.append(f"seek_ms={seek_ms:.0f}")
    if server_ms is not None:
        parts.append(f"server_ms={server_ms:.0f}")
    sid = (session_id or "")[:8]
    if sid:
        parts.append(f"sid={sid}")
    if detail:
        parts.append(detail)
    if (event or "").strip().lower() == "vod_warm_miss":
        note_vod_warm_miss(detail)
    line = " ".join(parts)
    # One emit, two thread shapes: the loop gets a bounded put, the worker
    # threads keep the direct write (see the module comment above _EMIT_QUEUE).
    _emit(line, {
        "ts": _now_iso(),
        "platform": platform,
        "surface": surface or "main",
        "event": event,
        "open_ms": None if open_ms is None else round(open_ms),
        "seek_ms": None if seek_ms is None else round(seek_ms),
        "server_ms": None if server_ms is None else round(server_ms),
        "sid": sid,
        "detail": detail,
    })


def log_server_session_created(
    session,
    *,
    resolve_ms: float,
) -> None:
    log_preview_timing(
        platform=getattr(session, "platform", ""),
        surface="server",
        event="session_created",
        server_ms=resolve_ms,
        session_id=getattr(session, "session_id", ""),
        detail=f"kind={getattr(session, 'kind', '?')} dash_window={getattr(session, 'dash_window_hls', False)}",
    )


def log_server_seg0_ready(session, *, since_create_ms: float) -> None:
    log_preview_timing(
        platform=getattr(session, "platform", ""),
        surface="server",
        event="seg0_ready",
        server_ms=since_create_ms,
        session_id=getattr(session, "session_id", ""),
    )


def log_server_seek_seg0(session, *, since_seek_ms: float, position_sec: float) -> None:
    log_preview_timing(
        platform=getattr(session, "platform", ""),
        surface="server",
        event="seek_seg0_ready",
        server_ms=since_seek_ms,
        session_id=getattr(session, "session_id", ""),
        detail=f"pos={position_sec:.1f}s",
    )


assert _platform_label("youtube") == "YouTube"
