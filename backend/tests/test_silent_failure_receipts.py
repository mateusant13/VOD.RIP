"""A swallowed failure must leave a receipt in the FILE log, not a debug line.

WHY (measured 2026-11-26): both daemons install an INFO-level file handler
(``background_server.py:613``, ``worker_server.py:2083``) and
``grep -c DEBUG backend/logs/background.log.1`` returns 0 against 685
``logger.debug`` sites — so every ``exc_info=True`` written at DEBUG in those
trees reaches nowhere. Two incidents already paid for it: the 2026-11-09
duplicate-daemon run came from a heartbeat write failing invisibly, and
``errors.jsonl`` holds one line against 2 500+ API turns because its writer's
failure was a counter increment with no line.

Contract fixed here, per site:
  * the failure keeps its old return value / fallback (behaviour unchanged),
  * ONE record at a level that survives an INFO file handler,
  * that record carries the consequence AND the exception type in the same
    message, so a reader of the log alone can act on it.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from types import SimpleNamespace

from routers import preview
from services import archive_db, archive_watchdog, error_log


def _messages(records, needle: str) -> list[str]:
    return [r.getMessage() for r in records if needle in r.getMessage()]


# ── arm 1: archive_db.worker_heartbeat skips the stamp after 2 locks ─────────
def test_heartbeat_skip_names_the_stale_reader_and_the_exception(monkeypatch, caplog):
    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(archive_db, "execute", _locked)
    # The pid-column path is the one that reaches the retry loop; a fresh DB
    # would instead fail the ALTER and (correctly) raise.
    monkeypatch.setattr(archive_db, "_HB_PID_COL", True)
    monkeypatch.setattr(archive_db, "_HB_SKIP_WARN_AT", 0.0)

    with caplog.at_level(logging.WARNING, logger="services.archive_db"):
        assert archive_db.worker_heartbeat("receipt-arm", pid=None) is None
        # Rate limit: a worker stamps every poll iteration, so the next skip
        # inside the same minute must NOT write a second line.
        assert archive_db.worker_heartbeat("receipt-arm", pid=None) is None

    hits = _messages(caplog.records, "heartbeat 'receipt-arm' skipped")
    assert len(hits) == 1, hits
    msg = hits[0]
    assert "OperationalError" in msg and "database is locked" in msg, msg
    assert "stale heartbeat" in msg and "Indexing" in msg, msg


# ── arm 2: error_log's writer loses a batch ────────────────────────────────
def test_error_log_flush_failure_is_visible_where_the_file_is_read(
    monkeypatch, caplog, tmp_path
):
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "appdata"))
    error_log.clear_error_ring_for_tests()

    def _disk_gone(_batch):
        raise OSError("disk full writing errors.jsonl")

    def _wait_failures(n: int) -> int:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            got = error_log.error_log_stats()["write_failures"]
            if got >= n:
                return got
            time.sleep(0.01)
        return error_log.error_log_stats()["write_failures"]

    monkeypatch.setattr(error_log, "_write_batch", _disk_gone)
    error_log.pause_error_writer_for_tests(False)
    try:
        with caplog.at_level(logging.WARNING, logger="services.error_log"):
            error_log.record_error("receipt-arm", "one failed request")
            assert _wait_failures(1) == 1
            # Rate limit: the writer retries every 0.75 s, so a second lost
            # batch inside the same minute must NOT write a second line.
            error_log.record_error("receipt-arm", "another failed request")
            assert _wait_failures(2) >= 2
            # The request path is untouched: record_error still returns None
            # and the ledger stays the single source the stats report.
            assert error_log.record_error("receipt-arm", "third") is None
    finally:
        error_log.pause_error_writer_for_tests(True)

    hits = _messages(caplog.records, "flush of")
    assert len(hits) == 1, hits
    msg = hits[0]
    assert "OSError" in msg and "disk full" in msg, msg
    assert "flush of 1 record(s) lost" in msg and "write_failures=1" in msg, msg
    assert "stale" in msg, msg


# ── arm 3: the watchdog pass runs with zero channels ───────────────────────
def test_watchdog_channels_failure_names_the_zero_channel_pass(caplog):
    archive_watchdog._stop.clear()

    def _provider():
        # One iteration only: the loop's own `_stop.wait(0.0)` ends it after
        # this pass, so the arm measures the pass, not a 60 s poll cadence.
        archive_watchdog._stop.set()
        raise RuntimeError("settings file unreadable")

    try:
        with caplog.at_level(logging.WARNING, logger="services.archive_watchdog"):
            archive_watchdog._run_loop(
                _provider, lambda ch: {}, lambda cap: None, 0.0, 0.0,
            )
    finally:
        archive_watchdog._stop.set()

    hits = _messages(caplog.records, "channels unavailable")
    assert len(hits) == 1, hits
    msg = hits[0]
    assert "RuntimeError" in msg and "settings file unreadable" in msg, msg
    assert "reconciles 0 channels" in msg and "live captures" in msg, msg


# ── arm 4: a preview badge read fails and serves a wrong answer ────────────
def test_preview_badge_read_failure_reports_the_false_flags(monkeypatch, caplog):
    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(archive_db, "transcript_available", _locked)
    session = SimpleNamespace(
        platform="twitch", vod_url="https://www.twitch.tv/videos/1234567890"
    )

    with caplog.at_level(logging.WARNING, logger="routers.preview"):
        got = preview._preview_archive_capabilities(session)

    assert got == (False, False), got  # unchanged fallback
    hits = _messages(caplog.records, "archive badge read failed")
    assert len(hits) == 1, hits
    msg = hits[0]
    assert "OperationalError" in msg and "database is locked" in msg, msg
    assert "transcript_available=False, has_chat=False" in msg, msg


# ── arm 5: the off-path warm skips its cache entry (benign, still audible) ─
def test_preview_badge_warm_skip_is_reported_at_info(monkeypatch, caplog):
    def _boom(_session):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(preview, "_preview_archive_capabilities", _boom)
    session = SimpleNamespace(
        platform="twitch", vod_url="https://www.twitch.tv/videos/1234567890"
    )

    with caplog.at_level(logging.INFO, logger="routers.preview"):
        assert preview._preview_caps_warm(session) is None

    hits = _messages(caplog.records, "badge warm skipped")
    assert len(hits) == 1, hits
    msg = hits[0]
    assert "OperationalError" in msg and "database is locked" in msg, msg
    assert "no cache entry written" in msg, msg
