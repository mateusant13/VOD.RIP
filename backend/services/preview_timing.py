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
import threading
import time
from typing import Optional

_TIMING_LEDGER = pathlib.Path(__file__).resolve().parent.parent.parent / "state" / "preview-timing.jsonl"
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
_EMIT_DROPPED = 0
_EMIT_DROP_REPORT_EVERY = 100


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
    global _EMIT_DRAINER_STARTED
    if _EMIT_DRAINER_STARTED:
        return
    _EMIT_DRAINER_STARTED = True
    threading.Thread(target=_drain_emits, name="preview-timing-writer", daemon=True).start()
    atexit.register(_flush_emits_at_exit)


def _drain_emits() -> None:
    while True:
        line, record = _EMIT_QUEUE.get()
        try:
            _emit_now(line, record)
        except Exception:  # noqa: BLE001 - a measurement must never break a preview
            logger.debug("preview_timing: drain swallowed", exc_info=True)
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


def _append_ledger(record: dict) -> None:
    """Append one line; best effort, never raises into a request path."""
    try:
        with _TIMING_LEDGER_LOCK:
            _TIMING_LEDGER.parent.mkdir(parents=True, exist_ok=True)
            try:
                if _TIMING_LEDGER.stat().st_size > _TIMING_LEDGER_MAX_BYTES:
                    os.replace(_TIMING_LEDGER, _TIMING_LEDGER.with_suffix(".jsonl.1"))
            except FileNotFoundError:
                pass
            with _TIMING_LEDGER.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - a measurement must never break a preview
        logger.debug("preview_timing: ledger append swallowed", exc_info=True)

logger = logging.getLogger("VOD.RIP.preview_timing")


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
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "platform": platform,
        "surface": surface or "main",
        "event": event,
        "open_ms": None if open_ms is None else round(open_ms),
        "seek_ms": None if seek_ms is None else round(seek_ms),
        "server_ms": None if server_ms is None else round(server_ms),
        "sid": sid,
        "detail": detail,
    })



_CLICK_EVENTS = frozenset({
    "preview_open", "preview_failed", "preview_stalled", "first_playable", "full_path",
    "session_created", "session_pending", "retry", "hls_fatal", "canplay",
    "session_flipped_progressive", "seek_start", "seek_playable", "seek_failed",
})


def read_click_digest(*, limit: int = 20, failures_only: bool = False) -> list:
    """Reconstruct the last N preview clicks from the ledger, one row per click.

    THE LEDGER WAS AN ARCHIVE, NOT AN ANSWER. Measured 2026-11-12: 3 224 rows in
    `state/preview-timing.jsonl` where 2 635 are server housekeeping
    (`playlist_refresh` 1 324 + `live_keepwarm` 1 311), and a real owner failure
    was two lines — `preview_failed ... reason=start_timeout:playback` — with no
    status, no error, no buffered range under them. Reading it required knowing
    which event names mattered and pairing them by hand across `sid`.

    This returns ONE record per click: its URL, platform/kind, the measured
    segments, whether it failed, and the evidence string the client attached.

    JOIN RULE. The client sets `session_id` on every milestone except
    `preview_open`, and several previews can be in flight at once, so a naive
    "current click" walk attaches a YouTube failure to a Kick clip that already
    succeeded (that bug was real in the first version of this function). Instead:
    every `preview_open` claims the FIRST later client milestone on its own
    surface+platform whose sid is not yet claimed, and everything after that
    joins by sid. Server rows (`surface=server`) have a sid and join the click
    that claimed it.

    Cost: a linear read of the ledger tail, no index, no write.
    """
    try:
        if not _TIMING_LEDGER.exists():
            return []
        with _TIMING_LEDGER.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except Exception:  # noqa: BLE001 - a reader must never fail a request
        logger.debug("preview_timing: digest read failed", exc_info=True)
        return []

    recs: list = []
    for raw in lines[-6000:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        if str(rec.get("event") or "") in _CLICK_EVENTS:
            recs.append(rec)

    def _plat(rec) -> str:
        return str(rec.get("platform") or "").lower()

    def _surf(rec) -> str:
        return str(rec.get("surface") or "")

    def _sid(rec) -> str:
        return str(rec.get("sid") or "")

    # Pass 1 — every client-side preview_open, in order, claims a sid.
    opens = [i for i, r in enumerate(recs) if str(r.get("event")) == "preview_open"]
    claimed: set = set()
    clicks: list = []
    for oi, idx in enumerate(opens):
        rec = recs[idx]
        click = {
            "ts": rec.get("ts"),
            "surface": _surf(rec),
            "platform": _plat(rec),
            "url": (str(rec.get("detail") or "").split(" click")[0] or "")[:160],
            "sid": "",
            "kind": "",
            "click_to_open_ms": _parse_int(str(rec.get("detail") or ""), "click→open="),
            "open_to_playable_ms": None,
            "outcome": "open",
            "evidence": "",
        }
        # The next open on the same surface bounds this click's search window.
        end = len(recs)
        for later in opens[oi + 1:]:
            if _surf(recs[later]) == _surf(rec) and _plat(recs[later]) == _plat(rec):
                end = later
                break
        for j in range(idx + 1, end):
            nxt = recs[j]
            if _plat(nxt) != _plat(rec):
                continue
            # Server rows carry the sid and arrive BEFORE the client's own
            # session_created on a warm path (the resolve lands first), so they
            # are the earliest reliable claim. Measured on the previous version:
            # the YouTube watch click kept sid="" while its session f3cd45de
            # failed at 60 003 ms, because only client rows were consulted.
            s = _sid(nxt)
            if s and s not in claimed:
                click["sid"] = s
                claimed.add(s)
                break
        clicks.append(click)
    if not clicks:
        return []

    # Pass 2 — join every milestone to the click that owns its sid.
    by_sid = {c["sid"]: c for c in clicks if c["sid"]}
    for rec in recs:
        s = _sid(rec)
        click = by_sid.get(s) if s else None
        if click is None:
            continue
        event = str(rec.get("event") or "")
        if event in ("first_playable", "full_path"):
            ms = rec.get("open_ms")
            if event == "first_playable" and isinstance(ms, (int, float)):
                click["open_to_playable_ms"] = round(ms)
                if click["outcome"] == "open":
                    click["outcome"] = "ok"
        elif event == "preview_failed":
            click["outcome"] = "FAILED"
            click["open_to_playable_ms"] = rec.get("open_ms")
            click["evidence"] = str(rec.get("detail") or "")[:1400]
        elif event == "preview_stalled":
            if click["outcome"] != "FAILED":
                click["outcome"] = "STALLED"
            click["evidence"] = (click["evidence"] + " || " + str(rec.get("detail") or ""))[:1400]
        elif event == "session_created" and not click["kind"]:
            detail = str(rec.get("detail") or "")
            if "kind=" in detail:
                click["kind"] = detail.split("kind=", 1)[1].split()[0]

    if failures_only:
        clicks = [c for c in clicks if c["outcome"] in ("FAILED", "STALLED")]
    return clicks[-limit:]


def _parse_int(text: str, marker: str) -> Optional[int]:
    """`click→open=31ms` -> 31; `click→open=unknown` -> None (never 0)."""
    try:
        idx = text.find(marker)
        if idx < 0:
            return None
        tail = text[idx + len(marker):]
        digits = ""
        for ch in tail:
            if ch.isdigit():
                digits += ch
            else:
                break
        return int(digits) if digits else None
    except Exception:  # noqa: BLE001
        return None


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
