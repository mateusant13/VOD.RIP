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


def test_safe_stdout_write_handles_non_encodable_chars(monkeypatch):
    """The console writer must not raise on chars the Windows cp1252 console
    can't encode (e.g. the U+2192 arrow), which previously crashed /api/preview/timing.

    "Did not raise" is satisfied by a writer that printed nothing at all, so the
    claim here is the BYTES: the raw-buffer path emits the line UTF-8 encoded
    with a newline, an unencodable code point is replaced rather than dropped
    silently, and the no-buffer fallback still puts the (ASCII-replaced) line
    on the console instead of losing it.
    """
    import io
    import sys

    from services.preview_timing import _safe_stdout_write

    class _Console:
        """A cp1252-like stdout: `.write` refuses the arrow, `.buffer` takes bytes."""

        def __init__(self) -> None:
            self.buffer = io.BytesIO()

        def write(self, text):  # the fallback path when there is no buffer
            text.encode("cp1252")  # raises UnicodeEncodeError on '→', as cp1252 does
            self.buffer.write(text.encode("cp1252"))
            return len(text)

        def flush(self) -> None:
            pass

    console = _Console()
    monkeypatch.setattr(sys, "stdout", console)

    _safe_stdout_write("PREVIEW_TIMING event=seek_ms=12 → arrow")
    _safe_stdout_write("plain line")
    written = console.buffer.getvalue()
    assert written == (
        "PREVIEW_TIMING event=seek_ms=12 → arrow\n" "plain line\n"
    ).encode("utf-8"), written
    assert b"\xe2\x86\x92" in written, "the arrow was dropped instead of written as UTF-8"

    # A lone surrogate cannot be UTF-8 encoded at all; "replace" must turn it
    # into '?' rather than raise, and the rest of the line must still land.
    console.buffer = io.BytesIO()
    _safe_stdout_write("bad \ud800 tail")
    assert console.buffer.getvalue() == b"bad ? tail\n", console.buffer.getvalue()

    # Fallback: an stdout with NO `.buffer` (a captured/redirected stream).
    # `print` then goes through cp1252, which cannot encode the arrow, and the
    # ASCII-replace retry is what must keep the line.
    class _NoBuffer:
        def __init__(self) -> None:
            self.lines: list[str] = []

        def write(self, text):
            if "→" in text:
                raise UnicodeEncodeError("cp1252", text, 0, 1, "unencodable")
            self.lines.append(text)
            return len(text)

        def flush(self) -> None:
            pass

    bare = _NoBuffer()
    monkeypatch.setattr(sys, "stdout", bare)
    _safe_stdout_write("arrow → here")
    assert "".join(bare.lines) == "arrow ? here\n", bare.lines
