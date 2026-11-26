"""The ledger must survive a failed write, warn about it, and prove it is alive.

WHY THIS FILE EXISTS (measured 2026-11-26)
`state/preview-timing.jsonl` is the product's own evidence for every preview
latency claim. Two mechanisms could stop it writing while the app kept
answering requests, and BOTH were silent:

  * the drainer thread unwound on any unexpected exception (a `threading.Thread`
    that raises just dies; `_EMIT_QUEUE` keeps accepting and nothing is written
    again, with no line anywhere saying so);
  * `_append_ledger` ran the 2 MB ROTATION inside the append's `try`. Windows
    refuses `os.replace` with `PermissionError [Win32 32]` while another handle
    holds the file open, and the ledger is read live by
    `scripts/verify-live-preview-3s.mjs` and `scripts/probe-live-start.py`.
    Once the file was over the ceiling, EVERY later append retried the failing
    replace and lost its row; the failure itself was swallowed at DEBUG.

Reproduced before the fix, with a reader holding the file open:

    rows landed of 10: 0
    ledger size still under max, never rotated: 62
    WARNINGS EMITTED: none (swallowed at DEBUG)

So each arm below fails on the pre-fix code in its own way:

  * broken-write arm — the writer raises once; the drainer must survive, emit a
    WARNING (not a DEBUG) and land the NEXT row;
  * rotation arm     — a live reader holds the file; every row must still land;
  * heartbeat arm    — a `heartbeat` row must actually appear on its timer and
    must carry the queue depth, because a frozen ledger is otherwise
    indistinguishable from a product nobody clicked.
"""
from __future__ import annotations

import logging
import time

import pytest

from services import preview_timing as PT


def _record(event: str) -> dict:
    return {
        "ts": PT._now_iso(),
        "platform": "twitch",
        "surface": "server",
        "event": event,
        "open_ms": None,
        "seek_ms": None,
        "server_ms": 1,
        "sid": "",
        "detail": "",
    }


def _rows(path) -> list[str]:
    try:
        return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln]
    except FileNotFoundError:
        return []


def _wait_for_row(path, needle: str, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if any(needle in row for row in _rows(path)):
            return True
        time.sleep(0.02)
    return False


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    """A scratch ledger plus the module's real drainer thread for this test.

    The drainer reads `_EMIT_QUEUE` and `_TIMING_LEDGER` as module globals, so a
    per-test queue keeps one test's rows out of the next one's file. The thread
    is per-test too: `_start_drainer_locked` is what the product runs, and
    pointing it at a fresh queue is the only way to assert on exactly the rows
    the test put there.
    """
    path = tmp_path / "preview-timing.jsonl"
    q = PT.queue.Queue(maxsize=64)
    monkeypatch.setattr(PT, "_TIMING_LEDGER", path)
    monkeypatch.setattr(PT, "_TIMING_LEDGER_MAX_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(PT, "_EMIT_QUEUE", q)
    monkeypatch.setattr(PT, "_EMIT_DRAINER_STARTED", False)
    # `raising=False`: the counters and thread handle below are what the fix
    # ADDS. On the pre-fix module they do not exist, and an AttributeError here
    # would let every arm "fail" without ever exercising the write path; with
    # `raising=False` each arm reaches its own assertion and fails on BEHAVIOUR.
    for name, value in (
        ("_EMIT_DRAINER_THREAD", None),
        ("_LEDGER_WRITES_OK", 0),
        ("_LEDGER_WRITE_FAILURES", 0),
        ("_WRITE_WARN_LAST", 0.0),
        ("_WRITE_WARN_SUPPRESSED", 0),
        ("_ROTATE_RETRY_AT", 0.0),
    ):
        monkeypatch.setattr(PT, name, value, raising=False)
    yield path
    # The drainer this test started is a daemon blocked on a queue this test
    # owns; it is never referenced again, and monkeypatch restore has already
    # put the module's queue back.


def _enqueue(event: str) -> None:
    PT._EMIT_QUEUE.put_nowait((f"PREVIEW_TIMING event={event}", _record(event)))


def test_the_drainer_survives_a_failed_write_warns_and_keeps_going(ledger, caplog):
    """RED on the pre-fix code: the failure was logged at DEBUG, so no WARNING."""
    caplog.set_level(logging.DEBUG, logger="VOD.RIP.preview_timing")
    real_emit_now = PT._emit_now
    calls = {"n": 0}

    def broken_once(line, record):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated disk fault")
        real_emit_now(line, record)

    PT._emit_now = broken_once
    try:
        with PT._EMIT_DRAINER_LOCK:
            PT._start_drainer_locked()
        _enqueue("first_after_break")
        _enqueue("second_after_break")
        assert _wait_for_row(ledger, "second_after_break"), (
            "the drainer did not land the row after a failed write - a dead "
            "drainer freezes the ledger while the app keeps answering"
        )
    finally:
        PT._emit_now = real_emit_now

    assert calls["n"] >= 2, "the broken writer was never driven twice"
    warnings = [
        r for r in caplog.records
        if r.levelno >= logging.WARNING and "drain swallowed" in r.message
    ]
    assert warnings, (
        "a swallowed row produced no WARNING; a measurement surface that fails "
        "quietly makes every later verdict blind"
    )
    assert warnings[0].exc_info is not None, "the WARNING must carry the exception"


def test_a_ledger_write_failure_is_a_warning_not_a_debug(tmp_path, caplog, monkeypatch):
    """RED on the pre-fix code: `_append_ledger` swallowed at DEBUG.

    The failure is real and Windows-shaped: the ledger's PARENT is a regular
    file, so `mkdir(parents=True)` fails the way a full/locked volume does. No
    monkeypatched `open`, so the arm exercises the production write path.
    """
    caplog.set_level(logging.DEBUG, logger="VOD.RIP.preview_timing")
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    path = blocker / "preview-timing.jsonl"
    monkeypatch.setattr(PT, "_TIMING_LEDGER", path)
    monkeypatch.setattr(PT, "_WRITE_WARN_LAST", 0.0, raising=False)

    landed = PT._append_ledger(_record("must_warn"))
    assert landed is False, "a write that cannot land reported success"
    warnings = [
        r for r in caplog.records
        if r.levelno >= logging.WARNING and "ledger write FAILED" in r.message
    ]
    assert warnings, "a failed ledger write was logged below WARNING"
    assert warnings[0].exc_info is not None, "the WARNING must carry the exception"
    assert str(path) in warnings[0].getMessage()
    assert PT._LEDGER_WRITE_FAILURES >= 1


def test_write_warnings_are_rate_limited(monkeypatch, caplog):
    """A dead volume must not flood the console at the rate of the segments."""
    caplog.set_level(logging.DEBUG, logger="VOD.RIP.preview_timing")
    warn = getattr(PT, "_warn_ledger_write_failure", None)
    assert warn is not None, "no rate-limited writer warning exists at all"
    monkeypatch.setattr(PT, "_WRITE_WARN_LAST", 0.0, raising=False)
    monkeypatch.setattr(PT, "_WRITE_WARN_SUPPRESSED", 0, raising=False)

    for _ in range(5):
        warn(OSError("boom"))
    warnings = [
        r for r in caplog.records
        if r.levelno >= logging.WARNING and "ledger write FAILED" in r.message
    ]
    assert len(warnings) == 1, f"5 failures inside the window logged {len(warnings)} times"
    assert PT._WRITE_WARN_SUPPRESSED == 4


def test_a_live_reader_holding_the_file_costs_no_rows(ledger, monkeypatch, caplog):
    """RED on the pre-fix code: 0 of 5 rows landed while a reader held the file.

    The reader is a real open handle, not a mock: Windows refuses `os.replace`
    with it held, which is exactly what the Node labeler and
    `probe-live-start.py` do to this file on a live product.
    """
    caplog.set_level(logging.DEBUG, logger="VOD.RIP.preview_timing")
    ledger.write_text("x" * 100 + "\n", encoding="utf-8")
    monkeypatch.setattr(PT, "_TIMING_LEDGER_MAX_BYTES", 50)
    monkeypatch.setattr(PT, "_ROTATE_RETRY_AT", 0.0)

    reader = ledger.open("r", encoding="utf-8")
    try:
        reader.read()
        for i in range(5):
            assert PT._append_ledger(_record(f"under_reader_{i}")) is True
    finally:
        reader.close()

    text = ledger.read_text(encoding="utf-8")
    missing = [i for i in range(5) if f"under_reader_{i}" not in text]
    assert not missing, (
        f"rows {missing} were lost because a rotation failed - rotation is "
        "housekeeping and must never cost a row"
    )


def test_rotation_still_happens_once_the_reader_lets_go(ledger, monkeypatch):
    """The other side: the retry must not disable rotation forever."""
    ledger.write_text("x" * 100 + "\n", encoding="utf-8")
    monkeypatch.setattr(PT, "_TIMING_LEDGER_MAX_BYTES", 50)
    monkeypatch.setattr(PT, "_ROTATE_RETRY_AT", 0.0)
    rotated = ledger.with_suffix(".jsonl.1")

    assert PT._append_ledger(_record("rotate_now")) is True
    assert rotated.exists(), "a free file over the ceiling was never rotated"
    assert "rotate_now" in ledger.read_text(encoding="utf-8")


def test_heartbeat_rows_carry_the_queue_depth(ledger, monkeypatch, caplog):
    """RED on the pre-fix code: no heartbeat existed at all."""
    caplog.set_level(logging.DEBUG, logger="VOD.RIP.preview_timing")
    assert hasattr(PT, "start_heartbeat"), "no heartbeat mechanism exists at all"
    monkeypatch.setattr(PT, "_HEARTBEAT_SECONDS", 0.05)
    PT.start_heartbeat()
    try:
        assert _wait_for_row(ledger, '"event": "heartbeat"', timeout_s=5.0), (
            "no heartbeat row appeared: a frozen ledger is then invisible"
        )
    finally:
        PT.stop_heartbeat()

    rows = [r for r in _rows(ledger) if '"event": "heartbeat"' in r]
    assert rows, "heartbeat row missing"
    assert "queue_depth=" in rows[-1]
    assert "write_failures=" in rows[-1]
    assert "drainer_alive=" in rows[-1]


def test_rows_carry_a_utc_timestamp(ledger):
    """RED on the pre-fix code: rows were LOCAL naive, 3 h off the API log.

    Every consumer compares `row.ts` to `new Date(t0).toISOString()`
    (`scripts/verify-owner-browser-arms.mjs`), so a local stamp made a fresh
    row look older than the window and the tail scan broke out at once.
    A `Z`-suffixed UTC stamp is the shape the rest of the product's logs use.
    """
    from datetime import datetime, timezone

    assert PT._append_ledger(_record("utc_stamp")) is True
    row = __import__("json").loads(_rows(ledger)[-1])
    ts = row["ts"]
    assert ts.endswith("Z"), f"ts is not UTC-marked: {ts!r}"
    parsed = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    skew = abs((datetime.now(timezone.utc) - parsed).total_seconds())
    assert skew < 120, f"ts is {skew:.0f}s from real UTC - another clock leaked in"
