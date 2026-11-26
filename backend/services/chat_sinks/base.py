"""Shared chat-sink plumbing: buffered rows flushed to the archive.

One ``ChatSink`` thread per live stream. Subclasses implement ``_run``
(a blocking connect/read loop) and push rows with ``handle_row``. Rows are
buffered in memory and flushed by a per-sink timer thread (``flush_interval``)
or as soon as the buffer reaches ``flush_max`` rows — the archive contract's
"flush every 5s or 100 rows" rule. Default flush target is
``archive_db.insert_messages``; tests inject a counting callback.

A failed flush REQUEUES the drained rows instead of dropping them: a
transient SQLite write-lock must not destroy live chat (measured
2026-11-26, ``background.log``: three ``database is locked`` flushes in 40 s
while the archive was busy). ``insert_messages`` is idempotent against
replay, so a retry cannot double-count.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_FLUSH_INTERVAL_SEC = 5.0
DEFAULT_FLUSH_MAX_ROWS = 100

# Retries on a transient SQLite lock, on the per-sink flusher thread only.
# 4 retries with a doubling 0.25 s backoff = 5 attempts over ~3.75 s of
# sleeping, on top of the attempt itself. The archive connection already
# waits busy_timeout (15 s default) per attempt, so this covers a writer
# that holds the lock for tens of seconds without blocking a read loop.
_FLUSH_RETRY_ATTEMPTS = 4
_FLUSH_RETRY_BACKOFF_SEC = 0.25
# The last flush after stop() is the last chance to land the rows; it may
# sleep (~0.75 s) because it already runs off the event loop.
_STOP_FLUSH_RETRY_ATTEMPTS = 2

# Hard cap on retained rows (oldest dropped first, logged). flush_max is 20
# for the live panel and 100 by default; even a 100 msg/s chat reaches 5 000
# rows in 50 s, i.e. past every transient lock this cap is meant to ride out,
# while keeping a wedged sink's footprint at a few MB instead of growing.
DEFAULT_BUFFER_CAP_ROWS = 5000
_BUFFER_DROP_LOG_SEC = 10.0


def _retriable_flush_error(exc: BaseException) -> bool:
    """SQLite's ``database is locked`` / ``busy`` is transient (another writer
    holds the write lock). Anything else is a schema/programming error."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class ChatSink(threading.Thread):
    """Daemon thread capturing chat for one live stream."""

    platform: str = ""  # 'twitch' | 'kick' | 'youtube'
    kind: str = "chat"

    def __init__(self, *, video_id: str, channel: str, title: str = "",
                 stream_start_ts: Optional[float] = None,
                 flush_interval: float = DEFAULT_FLUSH_INTERVAL_SEC,
                 flush_max: int = DEFAULT_FLUSH_MAX_ROWS,
                 flush_cb: Optional[Callable[[List[dict]], int]] = None,
                 buffer_cap: int = DEFAULT_BUFFER_CAP_ROWS,
                 log: Optional[logging.Logger] = None):
        super().__init__(daemon=True, name=f"{self.kind}-{self.platform}-{video_id[:12]}")
        self.video_id = video_id
        self.channel = channel
        self.title = title
        # Epoch ms of stream start (absolute). None → anchor offsets on the
        # first seen message (sink-side fallback).
        self.stream_start_ts = stream_start_ts
        self._rows: List[dict] = []
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()  # NB: not _stop — that shadows Thread._stop()
        self._flush_cb = flush_cb
        self._flush_interval = float(flush_interval)
        self._flush_max = int(flush_max)
        self._buffer_cap = max(int(buffer_cap), 1)
        self._rows_dropped = 0
        self._last_drop_log: Optional[float] = None
        # add_row's fast path backs off after a failed attempt: with the rows
        # requeued the buffer stays >= flush_max, so an ungated check would
        # call the callback (and block on busy_timeout) once per new row.
        self._fast_retry_at = 0
        self.disconnect_reason: Optional[str] = None
        self.rows_flushed = 0
        self._anchor_ms: Optional[float] = None
        self._log = log or logger

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        threading.Thread(target=self._flusher, daemon=True,
                         name=self.name + "-flush").start()
        super().start()

    def stop(self, timeout: float = 10.0) -> None:
        """Signal stop, interrupt the read loop, join, and flush leftovers."""
        # PURE INSERTION 2026-10-27: never JOIN on the event-loop thread.
        # Measured: live.py:_chat_sse_gen (finally) -> _ChatFanout.unsubscribe ->
        # sink.stop() -> join(timeout=10) + flush() ran on MainThread - py-spy
        # (today that teardown runs from live_events.MuxSession.close/_drop;
        # the same rule applies — never join on the loop thread.)
        # caught it idle in threading._wait_for_tstate_lock - and /api/health
        # timed out for the duration, so live#2/vod arms returned NO-VERDICT.
        # The shutdown itself is unchanged; only the thread that performs it moves.
        if threading.current_thread() is threading.main_thread():
            self._stop_evt.set()
            self._interrupt()
            threading.Thread(
                target=self._stop_offloop,
                args=(timeout,),
                daemon=True,
                name=self.name + "-stop",
            ).start()
            return
        self._stop_evt.set()
        self._interrupt()
        self.join(timeout=timeout)
        self.flush(retries=_STOP_FLUSH_RETRY_ATTEMPTS, force=True)

    def _stop_offloop(self, timeout: float) -> None:
        """PURE INSERTION 2026-10-27: the join+flush half of stop(), for callers
        that must not block the event loop (see the guard in stop())."""
        try:
            self.join(timeout=timeout)
        except Exception:
            logger.debug("base: swallowed in a best-effort path", exc_info=True)
        try:
            self.flush(retries=_STOP_FLUSH_RETRY_ATTEMPTS, force=True)
        except Exception:
            logger.debug("base: swallowed in a best-effort path", exc_info=True)

    def stop_requested(self) -> bool:
        return self._stop_evt.is_set()

    def _interrupt(self) -> None:
        """Subclass hook: close the socket / kill the process to unblock _run."""

    # -- row handling ------------------------------------------------------

    def handle_row(self, row: dict) -> None:
        """Anchor the offset when the parser could not (unknown stream start),
        then buffer the row."""
        ts_ms = _iso_to_epoch_ms(row.get("ts"))
        if row.get("offset_sec") is None and ts_ms is not None:
            if self._anchor_ms is None:
                self._anchor_ms = ts_ms
            row["offset_sec"] = max((ts_ms - self._anchor_ms) / 1000.0, 0.0)
        if row.get("offset_sec") is None:
            # No timestamp at all — receipt-relative; the ts column keeps truth.
            row["offset_sec"] = 0.0
        self.add_row(row)

    def add_row(self, row: dict) -> None:
        with self._lock:
            self._rows.append(row)
            n = len(self._rows)
            overflow = n - self._buffer_cap
            if overflow > 0:
                del self._rows[:overflow]
                self._rows_dropped += overflow
        if overflow > 0:
            self._log_drop(overflow)
        if n >= self._flush_max and n >= self._fast_retry_at:
            # FAST path: the read loop must never sleep on a wedged DB. A
            # saturated buffer is retried by the flusher thread on its own
            # cadence — attempting per row would storm the busy handler.
            self.flush(retries=0)

    def flush(self, *, retries: Optional[int] = None, force: bool = False) -> int:
        """Drain buffered rows through the flush callback; returns ACCEPTED rows.

        A transient SQLite lock requeues the drained rows at the FRONT of the
        buffer and retries (``retries`` attempts, doubling backoff) — dropped
        rows would be live chat loss, and the callback is replay-idempotent.
        Any other failure requeues too (bounded by ``buffer_cap``) and is
        logged; nothing is silently destroyed.

        ``retries=0`` is the fast path used by ``add_row``: one attempt, no
        sleeping, requeue on failure. Once stop is requested the flusher stops
        sleeping and requeues — ``stop()``'s final flush is the one that
        retries, and it passes ``force=True`` to override that check.
        """
        with self._lock:
            if not self._rows:
                return 0
            rows, self._rows = self._rows, []
        attempts = _FLUSH_RETRY_ATTEMPTS if retries is None else int(retries)
        for attempt in range(attempts + 1):
            try:
                n = self._flush_cb(rows) if self._flush_cb else self._default_flush(rows)
            except Exception as exc:
                retriable = _retriable_flush_error(exc)
                last = attempt >= attempts or (self._stop_evt.is_set() and not force)
                if retriable and not last:
                    time.sleep(_FLUSH_RETRY_BACKOFF_SEC * (2 ** attempt))
                    continue
                self._requeue(rows)
                if retries is not None and retries <= 0:
                    with self._lock:
                        self._fast_retry_at = len(self._rows) + self._flush_max
                if retriable:
                    self._log.info(
                        "chat sink %s flush requeued (%d rows, lock held): %s",
                        self.name, len(rows), exc)
                else:
                    self._log.warning(
                        "chat sink %s flush failed (%d rows requeued): %s",
                        self.name, len(rows), exc)
                return 0
            self.rows_flushed += n
            if self._fast_retry_at:
                self._fast_retry_at = 0
            return n

    def _requeue(self, rows: List[dict]) -> None:
        """Put failed rows back at the FRONT (they are older than anything
        appended while the callback ran), then enforce the buffer cap."""
        with self._lock:
            self._rows[:0] = rows
            overflow = len(self._rows) - self._buffer_cap
            if overflow > 0:
                del self._rows[:overflow]
                self._rows_dropped += overflow
        if overflow > 0:
            self._log_drop(overflow)

    def _log_drop(self, count: int) -> None:
        """Rate-limit the cap warning: a wedged sink would otherwise log per row."""
        now = time.monotonic()
        if self._last_drop_log is not None and now - self._last_drop_log < _BUFFER_DROP_LOG_SEC:
            return
        self._last_drop_log = now
        self._log.warning(
            "chat sink %s buffer cap %d hit (%d rows dropped, %d total): %s",
            self.name, self._buffer_cap, count, self._rows_dropped,
            self.disconnect_reason or "running")

    def _default_flush(self, rows: List[dict]) -> int:
        from services import archive_db

        return archive_db.insert_messages(self.platform, self.video_id, rows)

    # -- thread body -------------------------------------------------------

    def run(self) -> None:
        try:
            self._run()
        except Exception as exc:
            self.disconnect_reason = f"{type(exc).__name__}: {exc}"
            self._log.warning("chat sink %s ended: %s", self.name, self.disconnect_reason)
        else:
            self.disconnect_reason = self.disconnect_reason or "ended"

    def _run(self) -> None:  # subclass hook
        raise NotImplementedError

    def _flusher(self) -> None:
        while not self._stop_evt.wait(self._flush_interval):
            self.flush()
        # final drain happens in stop()


def _iso_to_epoch_ms(value: Optional[str]) -> Optional[float]:
    """Parse ISO-8601 (Z / ±HH:MM / naive-UTC) to epoch ms."""
    if not value:
        return None
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # MEASURED 2026-11-19: this used `time.timezone.utc`, and `time.timezone`
        # is the LOCAL OFFSET IN SECONDS (an int), not a tzinfo — `replace()`
        # raised TypeError for every naive timestamp, i.e. the one shape the
        # docstring promises. Naive means UTC here.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000.0


# Module self-check: buffering + anchor math without starting any thread.
def _selfcheck() -> None:
    flushed: List[List[dict]] = []
    sink = ChatSink(video_id="__selfcheck__", channel="x",
                    flush_interval=999.0, flush_max=3,
                    flush_cb=lambda rows: (flushed.append(rows), len(rows))[1])
    sink.handle_row({"username": "a", "text": "1", "ts": "2026-08-01T22:30:01Z"})
    assert sink._anchor_ms is not None, "missing offset + ts must set anchor"
    assert abs(sink._rows[0]["offset_sec"] - 0.0) < 1e-9
    sink2 = ChatSink(video_id="__selfcheck__", channel="x", flush_interval=999.0,
                     flush_max=10, flush_cb=lambda rows: (flushed.append(rows), len(rows))[1])
    sink2.handle_row({"offset_sec": 1.0, "username": "b", "text": "2"})
    sink2.handle_row({"offset_sec": 5.0, "username": "b", "text": "3"})
    assert sink2._anchor_ms is None, "known offsets must not touch the anchor"
    assert abs(sink2._rows[0]["offset_sec"] - 1.0) < 1e-9
    assert abs(sink2._rows[1]["offset_sec"] - 5.0) < 1e-9, sink2._rows
    sink3 = ChatSink(video_id="__selfcheck__", channel="x", flush_interval=999.0,
                     flush_max=2, flush_cb=lambda rows: (flushed.append(rows), len(rows))[1])
    sink3.add_row({"offset_sec": 1.0, "username": "c", "text": "4"})
    assert len(flushed) == 0, "no flush below flush_max"
    sink3.add_row({"offset_sec": 2.0, "username": "c", "text": "5"})
    assert len(flushed) == 1 and flushed[-1][0]["text"] == "4" \
        and flushed[-1][1]["text"] == "5", "flush_max must auto-flush"
    assert sink3.flush() == 0

    # Requeue on a transient lock, then succeed on the retry; rows are never lost.
    quiet = logging.getLogger("chat-sink-selfcheck")
    quiet.addHandler(logging.NullHandler())
    quiet.propagate = False
    calls: List[int] = []

    def _locking(rows: List[dict]) -> int:
        calls.append(len(rows))
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return len(rows)

    sink4 = ChatSink(video_id="__selfcheck__", channel="x", flush_interval=999.0,
                     flush_max=10, flush_cb=_locking, buffer_cap=4, log=quiet)
    sink4.add_row({"offset_sec": 1.0, "username": "d", "text": "6"})
    assert sink4.flush() == 1 and len(calls) == 2, "locked must retry, not drop"
    assert sink4._rows == [] and sink4.rows_flushed == 1, sink4.rows_flushed
    # Fast path (retries=0) requeues without sleeping.
    calls.clear()
    sink4.add_row({"offset_sec": 2.0, "username": "d", "text": "7"})
    assert sink4.flush(retries=0) == 0 and len(sink4._rows) == 1
    assert sink4._rows[0]["text"] == "7", "failed rows must come back at the FRONT"

    # A wedged callback + the fast path keep the buffer at the cap, oldest out.
    def _always_locked(rows: List[dict]) -> int:
        raise sqlite3.OperationalError("database is locked")

    sink5 = ChatSink(video_id="__selfcheck__", channel="x", flush_interval=999.0,
                     flush_max=2, flush_cb=_always_locked, buffer_cap=2, log=quiet)
    for i in range(6):
        sink5.add_row({"offset_sec": float(i), "username": "e", "text": f"cap{i}"})
    assert len(sink5._rows) == 2 and sink5._rows[-1]["text"] == "cap5", sink5._rows
    assert sink5._rows_dropped >= 3 and sink5.rows_flushed == 0, sink5._rows_dropped

    assert _iso_to_epoch_ms("2026-08-01T22:30:00Z") is not None
    assert _iso_to_epoch_ms("2026-08-01T22:30:00") == 1785623400000.0, "naive means UTC"
    assert _iso_to_epoch_ms("2026-08-01T22:30:00-03:00") == 1785634200000.0
    assert _iso_to_epoch_ms(None) is None


_selfcheck()
