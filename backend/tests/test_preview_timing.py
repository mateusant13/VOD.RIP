"""Preview timing log helper."""
import pytest

from services import preview_timing as PT
from services.preview_timing import log_preview_timing, _platform_label


@pytest.fixture(autouse=True)
def _scratch_ledger(tmp_path, monkeypatch):
    """Never write probe rows into the product's real ledger.

    Measured 2026-11-26: `test_log_preview_timing_smoke` had put 4 rows with
    `"detail": "test"` and `sid=abcd1234` into `state/preview-timing.jsonl`.
    The ledger is the product's evidence, so a test that appends to it corrupts
    the next census taken from it (and the fixture here is the reason a test
    file about the ledger's health can trust its own tail).
    """
    q = PT.queue.Queue(maxsize=64)
    monkeypatch.setattr(PT, "_TIMING_LEDGER", tmp_path / "preview-timing.jsonl")
    monkeypatch.setattr(PT, "_EMIT_QUEUE", q)
    monkeypatch.setattr(PT, "_EMIT_DRAINER_STARTED", False)
    yield


def test_platform_label():
    assert _platform_label("youtube") == "YouTube"
    assert _platform_label("Kick") == "Kick"


def test_log_preview_timing_smoke(caplog):
    import logging
    caplog.set_level(logging.INFO, logger="VOD.RIP.preview_timing")
    log_preview_timing(
        platform="youtube",
        surface="main",
        event="first_playable",
        open_ms=1234.5,
        session_id="abcd1234efgh5678",
        detail="test",
    )
    assert any("PREVIEW_TIMING" in r.message for r in caplog.records)
    assert any("open_ms=1234" in r.message for r in caplog.records)


def test_safe_stdout_write_handles_non_encodable_chars():
    """The console writer must not raise on chars the Windows cp1252 console
    can't encode (e.g. the U+2192 arrow), which previously crashed /api/preview/timing."""
    from services.preview_timing import _safe_stdout_write

    # Should not raise even though '→' is unencodable on a cp1252 stdout.
    _safe_stdout_write("PREVIEW_TIMING event=seek_ms=12 → arrow")
    _safe_stdout_write("plain line")
