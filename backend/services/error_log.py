"""Central server/application error logging with latest-500 retention.

Mirrors the live_captions error-ring precedent (services/live_captions.py)
but for the whole app: a process-wide ring plus a JSONL file under the
runtime data-root (``<appdata>/logs/errors.jsonl``) that retains the latest
500 error records. Secrets (cookies/tokens) are stripped before anything is
recorded; the ring never holds full request bodies.

Wire-in (each is independent and idempotent):
  * ``install_error_handler()`` — attach as a root logging.Handler so any
    ``logging.error``/``logger.exception`` (including Starlette's "Exception
    in ASGI application" for uncaught 500s) lands in the ring + file.
  * ``record_error(kind, message)`` — call directly from a FastAPI 500
    exception handler (see app.py) to capture the request path/method.

MEASURED 2026-10-26 — why the write path is asynchronous
--------------------------------------------------------
A py-spy dump taken while ``/api/health`` timed out showed the event loop
parked inside this module:

    record_error (services/error_log.py:169)
    _unhandled_exception_handler (app.py:1297)
    starlette/middleware/errors.py:176 -> uvicorn/protocols/http/httptools_impl.py:409
    asyncio/base_events.py:1936 -> run_forever

``record_error`` is called from the unhandled-exception handler, i.e. ON the
event loop, once per failing request; it took a lock and then did a
synchronous ``open("a")`` + write under it, plus a one-time full-file line
count under the same lock, plus rotation. Under an ECONNREFUSED storm every
failing request paid that, the loop never got back to serving, ``/api/health``
went dark for 60-99 s and the dev supervisor killed the process (exit 1). That
is the whole "flapping API": no access violation, no faulthandler frame, no
WER dump — the process was blocked, not crashing.

The contract now:
  * ``record_error`` NEVER touches the filesystem: sanitise, append to the
    ring, aggregate into a bounded pending map, return. Dict work only.
  * one daemon writer thread owns every open/write/rotate/count.
  * identical errors (kind + normalised message) COLLAPSE into one pending
    entry carrying ``count``, ``first_ts`` and ``last_ts``, so a storm cannot
    scale I/O with request failures.
  * the pending map is bounded (``_MAX_PENDING``); a new distinct key evicts
    the oldest pending entry and increments a visible drop counter. A full
    queue degrades the LOG, never the request.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_ERROR_RING_MAX = 500
_ERROR_RING: "collections.deque[dict]" = collections.deque(maxlen=_ERROR_RING_MAX)
_ERROR_RING_LOCK = threading.Lock()

# a fixed pattern set chosen deliberately small. Upgrade path if a
# new secret field appears: add its key here. Never log full request bodies.
_SECRET_KEYS = (
    "cookie",
    "po_token",
    "poToken",
    "visitor_data",
    "visitorData",
    "authorization",
    "x-api-key",
    "x-goog-visitor-id",
    "x-youtube-identity-token",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
)
_QUERY_PARAM_RE = re.compile(r"([?&](?:[^=&\s]*))=(?P<val>[^&\s]*)")
_URL_RE = re.compile(r"(https?://\S+)")


def _error_log_path() -> Path:
    try:
        from services.settings import _get_appdata_dir

        return _get_appdata_dir() / "logs" / "errors.jsonl"
    except Exception:
        return Path("logs") / "errors.jsonl"


def _sanitize_message(message: str) -> str:
    """Redact secret-bearing values (query params / cookie header values)."""
    text = str(message)

    # Keep common non-secret query params readable; redact the rest so a
    # leaked URL never carries an embedded token (e.g. YouTube/po tokens).
    _INNOCENT_KEYS = {
        "v", "channel", "q", "list", "index", "t", "start", "end",
        "start_time", "end_time", "limit", "offset", "page", "sort",
        "lang", "region", "hl", "gl",
    }

    def _qfix(m: "re.Match[str]") -> str:
        key = m.group(1).lstrip("?&").lower()
        if key in _INNOCENT_KEYS:
            return m.group(0)
        return f"{m.group(1)}=[REDACTED]"

    def _redact_url(match: "re.Match[str]") -> str:
        return _QUERY_PARAM_RE.sub(_qfix, match.group(0))

    text = _URL_RE.sub(_redact_url, text)
    # Strip cookie/authorization header style "key: value" and "key=value",
    # including "Bearer <token>" values (the bearer word + trailing token).
    for key in _SECRET_KEYS:
        text = re.sub(
            rf"(?i)({re.escape(key)}(\s*[:=]\s*))((?:bearer\s+)?[^\s,;\"']+)",
            rf"\1[REDACTED]",
            text,
        )
    return text[:500]


# In-memory count of lines currently in the JSONL file, or None when unknown
# (fresh process). ONLY the writer thread reads/writes this: it is not part of
# the request path any more (that was the 60-99 s stall), so it needs no lock.
# Rotation keeps the latest _ERROR_RING_MAX records by LINE COUNT independent
# of line length, without re-reading the file per error.
_ERROR_FILE_LINES: Optional[int] = None
# How many lines may accumulate past the retention bound before we compact.
# A small buffer amortizes the rewrite while keeping the file at ~500-564 lines.
_ERROR_ROTATE_SLACK = 64

# --- async write path -------------------------------------------------------
_WRITE_MIN_INTERVAL = 0.75   # writer wake cadence when idle
_MAX_PENDING = 64            # distinct aggregated errors held in memory
_MAX_LINES_PER_FLUSH = 64    # bounded I/O per flush
_SLOW_CALL_MS = 50.0         # acceptance bound for time spent in record_error

_PENDING: "dict[str, dict]" = {}
_PENDING_LOCK = threading.Lock()
_PENDING_CV = threading.Condition(_PENDING_LOCK)
_IN_FLIGHT = 0
_DROPPED = 0
_WRITTEN = 0
_WRITE_FAILURES = 0
_WRITER_PAUSED = False
_WRITER: Optional[threading.Thread] = None
_WRITER_LOCK = threading.Lock()
_LAST_FLUSH_TS = 0.0
_FLUSH_URGENT = False
# One receipt a minute for a persistently failing flush: the writer retries
# every _WRITE_MIN_INTERVAL, so an unwritable file would otherwise write a
# line per 0.75 s and bury the log it is trying to explain. The first failure
# after a successful flush always writes (reset in the success branch).
_WRITE_FAIL_WARN_EVERY_S = 60.0
_WRITE_FAIL_WARNED_AT = 0.0

_STATS = {"calls": 0, "max_ms": 0.0, "total_ms": 0.0, "over_budget": 0, "last_ms": 0.0}
_STATS_LOCK = threading.Lock()

_NORM_HEX_RE = re.compile(r"[0-9a-fA-F]{8,}")
_NORM_NUM_RE = re.compile(r"\d+")
_NORM_WS_RE = re.compile(r"\s+")


def _aggregate_key(kind: str, message: str) -> str:
    """Collapse value noise so a storm aggregates instead of fanning out.

    Ids, ports, byte counts and timings differ per failure; the SHAPE of the
    failure is what a reader needs, plus the count. Normalising digits and
    long hex runs is what turns 10 000 lines into one ``count: 10000`` line.
    """
    text = _NORM_HEX_RE.sub("<id>", message)
    text = _NORM_NUM_RE.sub("<n>", text)
    text = _NORM_WS_RE.sub(" ", text).strip()
    return f"{kind}|{text}"


def _count_error_file_lines(pp: Path) -> int:
    try:
        if not pp.exists():
            return 0
        with pp.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _rotate_error_file() -> None:
    """Compact the JSONL to the latest ``_ERROR_RING_MAX`` lines, atomically.

    Writer thread only. Uses temp + replace so a crash never leaves a
    truncated JSONL.
    """
    pp = _error_log_path()
    lines: list[str] = []
    try:
        if pp.exists():
            lines = pp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    lines = lines[-_ERROR_RING_MAX:]
    tmp = pp.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(pp)


def _write_batch(batch: "list[dict]") -> None:
    """Append one line per aggregated record. Writer thread only."""
    global _ERROR_FILE_LINES
    pp = _error_log_path()
    pp.parent.mkdir(parents=True, exist_ok=True)
    if _ERROR_FILE_LINES is None:
        # One-time-per-process hydration, on the writer thread, never the loop.
        _ERROR_FILE_LINES = _count_error_file_lines(pp)
    lines: list[str] = []
    for e in batch:
        row = {
            "ts": datetime.fromtimestamp(e["ts"], tz=timezone.utc).isoformat(),
            "kind": e["kind"],
            "message": e["message"],
        }
        if e.get("count", 1) > 1:
            row["count"] = e["count"]
            row["first_ts"] = datetime.fromtimestamp(e["first_ts"], tz=timezone.utc).isoformat()
            row["last_ts"] = datetime.fromtimestamp(e["last_ts"], tz=timezone.utc).isoformat()
        lines.append(json.dumps(row, ensure_ascii=False))
    if not lines:
        return
    with pp.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    _ERROR_FILE_LINES += len(lines)
    if _ERROR_FILE_LINES > _ERROR_RING_MAX + _ERROR_ROTATE_SLACK:
        try:
            _rotate_error_file()
            _ERROR_FILE_LINES = _ERROR_RING_MAX
        except OSError:
            logger.debug("error_log: swallowed in a best-effort path", exc_info=True)


def _writer_loop() -> None:
    global _IN_FLIGHT, _WRITTEN, _WRITE_FAILURES, _LAST_FLUSH_TS, _FLUSH_URGENT
    global _WRITE_FAIL_WARNED_AT
    while True:
        try:
            with _PENDING_CV:
                if _WRITER_PAUSED:
                    _PENDING_CV.wait(_WRITE_MIN_INTERVAL)
                    continue
                if not _PENDING:
                    _PENDING_CV.wait(_WRITE_MIN_INTERVAL)
                    if _WRITER_PAUSED or not _PENDING:
                        continue
                # Minimum spacing between flushes: a storm is bounded by WALL
                # CLOCK, not by how many requests failed. Without this the
                # writer would wake per notify and a 60 s storm could still
                # write thousands of lines.
                delay = _WRITE_MIN_INTERVAL - (time.monotonic() - _LAST_FLUSH_TS)
                if delay > 0 and not _FLUSH_URGENT:
                    _PENDING_CV.wait(delay)
                    if _WRITER_PAUSED or not _PENDING:
                        continue
                _FLUSH_URGENT = False
                items = list(_PENDING.items())[:_MAX_LINES_PER_FLUSH]
                for k, _v in items:
                    _PENDING.pop(k, None)
                batch = [v for _k, v in items]
                _IN_FLIGHT += len(batch)
            try:
                _write_batch(batch)
                _WRITTEN += len(batch)
                _LAST_FLUSH_TS = time.monotonic()
                _WRITE_FAIL_WARNED_AT = 0.0
            except Exception as exc:
                _WRITE_FAILURES += len(batch)
                _LAST_FLUSH_TS = time.monotonic()
                # `errors.jsonl` holding 1 line against 2 500 API turns only
                # shows up in this counter — say it where the file is read.
                now = time.monotonic()
                if now - _WRITE_FAIL_WARNED_AT >= _WRITE_FAIL_WARN_EVERY_S:
                    _WRITE_FAIL_WARNED_AT = now
                    logger.warning(
                        "error_log: flush of %d record(s) lost — the retained "
                        "errors.jsonl is now stale while error_log_stats() reports "
                        "write_failures=%d: %s: %s",
                        len(batch), _WRITE_FAILURES, type(exc).__name__, exc,
                    )
            finally:
                with _PENDING_LOCK:
                    _IN_FLIGHT -= len(batch)
        except Exception:
            time.sleep(_WRITE_MIN_INTERVAL)


def _ensure_writer() -> None:
    global _WRITER, _WRITER_PAUSED
    if _WRITER is not None and _WRITER.is_alive():
        return
    with _WRITER_LOCK:
        if _WRITER is not None and _WRITER.is_alive():
            return
        # Measurement/debug knob (off by default): start with the writer stopped
        # so a fleet operator can prove the NEGATIVE CONTROL - that a stalled
        # log writer degrades the log and not the request path. Same code path
        # pause_error_writer_for_tests() drives; never enabled in production.
        if os.environ.get("VODRIP_ERROR_WRITER_PAUSED", "").strip().lower() in ("1", "true", "yes", "on"):
            _WRITER_PAUSED = True
        t = threading.Thread(target=_writer_loop, name="vodrip-error-writer", daemon=True)
        t.start()
        _WRITER = t


def record_error(kind: str, message: str) -> None:
    """Record an error. NON-BLOCKING: dict work only, never a file syscall.

    Sanitises, appends to the in-memory ring, then aggregates into a bounded
    pending map that the writer thread drains. Returns in microseconds; the
    only work proportional to a storm is one integer increment on an existing
    key, so a storm CANNOT scale I/O with request failures.
    """
    global _DROPPED
    t0 = time.perf_counter()
    try:
        ts = time.time()
        safe = _sanitize_message(message)
        with _ERROR_RING_LOCK:
            _ERROR_RING.append({"ts": ts, "kind": kind, "message": safe})
        key = _aggregate_key(kind, safe)
        with _PENDING_CV:
            cur = _PENDING.get(key)
            if cur is not None:
                cur["count"] += 1
                cur["last_ts"] = ts
            elif len(_PENDING) < _MAX_PENDING:
                _PENDING[key] = {
                    "ts": ts,
                    "first_ts": ts,
                    "last_ts": ts,
                    "kind": kind,
                    "message": safe,
                    "count": 1,
                }
                _PENDING_CV.notify()
            else:
                # Bounded queue: evict the OLDEST pending record, keep the new
                # signal, and make the loss visible instead of slowing a request.
                try:
                    _PENDING.pop(next(iter(_PENDING)))
                except (StopIteration, KeyError):
                    logger.debug("error_log: swallowed in a best-effort path", exc_info=True)
                _PENDING[key] = {
                    "ts": ts,
                    "first_ts": ts,
                    "last_ts": ts,
                    "kind": kind,
                    "message": safe,
                    "count": 1,
                }
                _DROPPED += 1
    except Exception:
        # The logging path must never itself raise into the request.
        logger.debug("error_log: swallowed in a best-effort path", exc_info=True)
    finally:
        ms = (time.perf_counter() - t0) * 1000.0
        with _STATS_LOCK:
            _STATS["calls"] += 1
            _STATS["last_ms"] = ms
            _STATS["total_ms"] += ms
            if ms > _STATS["max_ms"]:
                _STATS["max_ms"] = ms
            if ms > _SLOW_CALL_MS:
                _STATS["over_budget"] += 1
        _ensure_writer()


def error_log_stats() -> dict:
    """Bounded-queue + latency telemetry for this module (never raises)."""
    try:
        with _PENDING_LOCK:
            pending = len(_PENDING)
            in_flight = _IN_FLIGHT
            dropped = _DROPPED
            paused = _WRITER_PAUSED
        with _STATS_LOCK:
            stats = dict(_STATS)
        writer = _WRITER
        return {
            "calls": stats["calls"],
            "max_call_ms": round(stats["max_ms"], 3),
            "last_call_ms": round(stats["last_ms"], 3),
            "avg_call_ms": round(stats["total_ms"] / stats["calls"], 3) if stats["calls"] else 0.0,
            "over_budget_ms": _SLOW_CALL_MS,
            "over_budget_calls": stats["over_budget"],
            "pending": pending,
            "in_flight": in_flight,
            "pending_capacity": _MAX_PENDING,
            "dropped": dropped,
            "written": _WRITTEN,
            "write_failures": _WRITE_FAILURES,
            "writer_alive": bool(writer and writer.is_alive()),
            "writer_paused": paused,
        }
    except Exception:
        return {"stats_unavailable": True}


def flush_error_log(timeout: float = 3.0) -> bool:
    """Drain pending records. For tests and shutdown only, never a request."""
    global _FLUSH_URGENT
    _ensure_writer()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _PENDING_LOCK:
            empty = not _PENDING and _IN_FLIGHT == 0
        if empty:
            return True
        with _PENDING_CV:
            # Bypass the flush spacing: an explicit drain is a caller request.
            _FLUSH_URGENT = True
            _PENDING_CV.notify_all()
        time.sleep(0.005)
    with _PENDING_LOCK:
        return not _PENDING and _IN_FLIGHT == 0


def pause_error_writer_for_tests(paused: bool = True) -> None:
    """Stop/resume the writer. Used by the negative-control test and by anyone
    measuring what a stalled disk does to the request path."""
    global _WRITER_PAUSED
    with _PENDING_LOCK:
        _WRITER_PAUSED = bool(paused)
    with _PENDING_CV:
        _PENDING_CV.notify_all()


def get_error_ring(limit: int = 50) -> list[dict]:
    """Return the latest up to ``limit`` (max 500) error records."""
    cap = max(1, min(limit, _ERROR_RING_MAX))
    # In-process ring first: it is the live truth and costs no I/O.
    with _ERROR_RING_LOCK:
        live = list(_ERROR_RING)
    if live:
        return live[-cap:]
    try:
        # Fall back to the bounded JSONL so the endpoint survives a restart.
        lines = _error_log_path().read_text(encoding="utf-8", errors="replace").splitlines()
        rows = []
        for line in lines[-_ERROR_RING_MAX:]:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        if rows:
            return rows[-cap:]
    except OSError:
        logger.debug("error_log: swallowed in a best-effort path", exc_info=True)
    return []


def clear_error_ring_for_tests() -> None:
    global _ERROR_FILE_LINES, _DROPPED, _WRITTEN, _WRITE_FAILURES, _IN_FLIGHT
    global _WRITE_FAIL_WARNED_AT
    with _ERROR_RING_LOCK:
        _ERROR_RING.clear()
    with _PENDING_LOCK:
        _PENDING.clear()
        _DROPPED = 0
        _WRITTEN = 0
        _WRITE_FAILURES = 0
        _IN_FLIGHT = 0
    with _STATS_LOCK:
        for k in _STATS:
            _STATS[k] = 0 if k != "max_ms" else 0.0
    _WRITE_FAIL_WARNED_AT = 0.0
    # Force the next write to re-hydrate the on-disk line count (tests
    # seed/overwrite the JSONL directly between cases).
    _ERROR_FILE_LINES = None


class _ErrorFileHandler(logging.Handler):
    """Root handler forwarding ERROR+ log records into the ring/file."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if getattr(record, "vodrip_error_recorded", False):
                return
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                message = f"{message}: {record.exc_info[1]}"
            record_error(record.levelname.lower(), message)
        except Exception:
            logger.debug("error_log: swallowed in a best-effort path", exc_info=True)


_INSTALLED = False
_INSTALL_LOCK = threading.Lock()


def install_error_handler(loglevel: int = logging.ERROR) -> "Optional[logging.Handler]":
    """Attach a root ERROR handler once (idempotent). Returns the handler.

    Called from run.py ``_install_logging`` and __main_launcher__
    ``_setup_logging``; the root logger's existing handlers continue to write
    the normal app.log / console.
    """
    global _INSTALLED
    with _INSTALL_LOCK:
        if _INSTALLED:
            return None
        handler = _ErrorFileHandler(level=loglevel)
        root = logging.getLogger()
        root.addHandler(handler)
        _INSTALLED = True
        return handler
