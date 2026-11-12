import json
import time

from services import error_log
from services.error_log import (
    _ERROR_RING_MAX,
    _ERROR_ROTATE_SLACK,
    _error_log_path,
    clear_error_ring_for_tests,
    error_log_stats,
    flush_error_log,
    get_error_ring,
    pause_error_writer_for_tests,
    record_error,
)


def test_error_log_keeps_latest_500_and_redacts_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "appdata"))
    clear_error_ring_for_tests()
    log_path = _error_log_path()
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        "\n".join(json.dumps({"ts": i, "kind": "old", "message": f"old-{i}"}) for i in range(500))
        + "\n",
        encoding="utf-8",
    )

    record_error("request", "cookie=SECRET authorization=Bearer TOKEN https://example.test/x?token=QUERY")
    # The write path is asynchronous now (it used to block the event loop for
    # 60-99 s under a storm - see the module docstring). Drain it explicitly.
    assert flush_error_log(5.0) is True

    # record_error is APPEND-ONLY: a single error must not rewrite the file.
    # The file may now hold _ERROR_RING_MAX + 1 lines; rotation is amortized.
    file_rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(file_rows) == _ERROR_RING_MAX + 1

    # The API still surfaces exactly the latest 500 records (oldest dropped).
    clear_error_ring_for_tests()  # force the on-disk fallback path
    rows = get_error_ring(_ERROR_RING_MAX)
    assert len(rows) == _ERROR_RING_MAX
    assert rows[0]["message"] == "old-1"
    assert "SECRET" not in rows[-1]["message"]
    assert "TOKEN" not in rows[-1]["message"]
    assert "QUERY" not in rows[-1]["message"]
    assert "[REDACTED]" in rows[-1]["message"]


def test_error_log_amortized_rotation_keeps_window(tmp_path, monkeypatch):
    """Drive many GENUINELY DIFFERENT errors; the file is compacted, latest 500 survive."""
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "appdata"))
    clear_error_ring_for_tests()
    # Aggregation would collapse new-0..new-113 into one record (they differ only
    # by digits). Disable it here so this test keeps measuring rotation itself.
    monkeypatch.setattr(error_log, "_aggregate_key", lambda kind, message: f"{kind}|{message}")
    monkeypatch.setattr(error_log, "_MAX_PENDING", 10_000)
    log_path = _error_log_path()
    log_path.parent.mkdir(parents=True)

    # Seed a full window, then push well past the rotation slack.
    log_path.write_text(
        "\n".join(json.dumps({"ts": i, "kind": "old", "message": f"old-{i}"}) for i in range(_ERROR_RING_MAX))
        + "\n",
        encoding="utf-8",
    )
    for i in range(_ERROR_ROTATE_SLACK + 50):
        record_error("bulk", f"new-{i}")
    assert flush_error_log(10.0) is True

    # Rotation fired: file is back within the retention window (+slack).
    file_lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(file_lines) <= _ERROR_RING_MAX + _ERROR_ROTATE_SLACK

    # And the API contract is unchanged: exactly the latest 500, newest last.
    clear_error_ring_for_tests()  # force the on-disk fallback path
    rows = get_error_ring(_ERROR_RING_MAX)
    assert len(rows) == _ERROR_RING_MAX
    assert rows[-1]["message"] == f"new-{_ERROR_ROTATE_SLACK + 49}"
    assert all(r["message"].startswith(("old-", "new-")) for r in rows)


def test_error_log_counter_resets_on_clear(tmp_path, monkeypatch):
    """clear_error_ring_for_tests re-hydrates the line counter."""
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "appdata"))
    clear_error_ring_for_tests()
    log_path = _error_log_path()
    log_path.parent.mkdir(parents=True)
    log_path.write_text("x\n", encoding="utf-8")  # deliberately not JSON
    record_error("k", "m")
    assert flush_error_log(5.0) is True
    # The writer hydrated from the seeded file (1 line) + the one it appended.
    assert error_log._ERROR_FILE_LINES == 2
    # The unreadable first line is skipped by get_error_ring, the new one kept.
    clear_error_ring_for_tests()  # force the on-disk fallback path
    assert get_error_ring(1)[0]["message"] == "m"


# ---------------------------------------------------------------------------
# The fix that made /api/health answerable: the error path must not block the
# caller, and a storm must not scale I/O with request failures.
# ---------------------------------------------------------------------------
def test_error_storm_is_fast_and_aggregated(tmp_path, monkeypatch):
    """10 000 identical failures cost the caller microseconds and ONE log line."""
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "appdata"))
    clear_error_ring_for_tests()
    log_path = _error_log_path()
    log_path.parent.mkdir(parents=True)

    # This is the ECONNREFUSED shape that starved the loop: same error, varying port.
    for i in range(10_000):
        record_error("request", f"ECONNREFUSED 127.0.0.1:{3000 + i} (upstream refused)")
    assert flush_error_log(10.0) is True

    stats = error_log_stats()
    # Acceptance: the loop must never spend more than the budget inside here.
    assert stats["max_call_ms"] < 50.0, stats
    assert stats["calls"] >= 10_000
    assert stats["dropped"] == 0

    rows = [json.loads(l) for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    # The storm is bounded by WALL CLOCK (one flush per _WRITE_MIN_INTERVAL),
    # never by how many requests failed: a handful of aggregated lines, not 10k.
    assert len(rows) <= 10, f"{len(rows)} lines written for 10 000 failures"
    assert stats["written"] == len(rows), stats
    # Nothing was lost: the counts still add up to every failure.
    assert sum(r.get("count", 1) for r in rows) == 10_000
    assert all(r["first_ts"] <= r["last_ts"] for r in rows)
    # The aggregate keeps a real example message (the key is what normalises),
    # so a reader sees the failure shape and the count, not a specific port.
    assert all(r["message"].startswith("ECONNREFUSED 127.0.0.1:") for r in rows)


def test_error_queue_degrades_log_not_request(tmp_path, monkeypatch):
    """NEGATIVE CONTROL: writer stopped -> calls still fast, drops visible."""
    monkeypatch.setenv("VODRIP_APP_DATA", str(tmp_path / "appdata"))
    clear_error_ring_for_tests()
    # Distinct keys so the bounded pending map actually fills up.
    monkeypatch.setattr(error_log, "_aggregate_key", lambda kind, message: f"{kind}|{message}")
    log_path = _error_log_path()
    log_path.parent.mkdir(parents=True)

    pause_error_writer_for_tests(True)
    try:
        t0 = time.perf_counter()
        for i in range(500):
            record_error("storm", f"distinct failure {i}")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        stats = error_log_stats()
        assert stats["max_call_ms"] < 50.0, stats
        assert stats["dropped"] > 0, stats          # the loss is visible...
        assert stats["pending"] <= stats["pending_capacity"], stats
        # ...and the request path never paid for it.
        assert elapsed_ms < 5000.0, elapsed_ms
        # Reading errors still works while the writer is stopped.
        assert len(get_error_ring(10)) == 10
    finally:
        pause_error_writer_for_tests(False)
    # Once resumed, the queue drains (the newest keys survived).
    assert flush_error_log(10.0) is True
    assert error_log_stats()["pending"] == 0
