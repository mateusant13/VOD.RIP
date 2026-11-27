"""Concurrent `_silence_stderr` must never poison fd 2 process-wide.

Regression guard for the refcount fix: before it, an interleaved enter/exit
restored devnull as the "original" fd and stderr died for the whole process.

MEASURED 2026-11-27: this file defined zero `test_*` functions -- it was a
script whose checks ran at import, so `pytest --collect-only` reported
"no tests collected" and the guard never ran in any suite. Now it is two real
arms, and the strict one asserts on the BYTES that reach fd 2 rather than on
"did not raise".
"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from services.ytdlp_hls import _silence_stderr  # noqa: E402

SILENCED = b"SHOULD-BE-SILENCED\n"
ALIVE = b"STDERR_ALIVE\n"


def _hammer(rounds: int = 60) -> None:
    def worker() -> None:
        for _ in range(rounds):
            with _silence_stderr():
                os.write(2, SILENCED)
                time.sleep(0.0005)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def test_concurrent_silence_never_swallows_stderr():
    """Strict: after the storm, fd 2 still reaches the real sink, and nothing
    written inside a `_silence_stderr()` block leaked out to it."""
    saved = os.dup(2)
    sink_path = tempfile.mktemp(suffix=".fd2")
    sink = os.open(sink_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        os.dup2(sink, 2)
        _hammer()
        os.write(2, ALIVE)
        os.fsync(sink)
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        os.close(sink)

    with open(sink_path, "rb") as f:
        # Windows fd 2 is opened in text mode by the C runtime, so the bytes
        # arrive CRLF-expanded. Compare line content, not line endings.
        body = f.read().replace(b"\r\n", b"\n")
    os.unlink(sink_path)

    assert ALIVE in body, (
        f"fd 2 was poisoned: the post-storm write never reached the sink. "
        f"captured={body[:200]!r}"
    )
    assert SILENCED not in body, (
        "a write made INSIDE _silence_stderr() escaped to the real fd 2 -- "
        f"the redirect is not holding. captured={body[:200]!r}"
    )


def test_silence_restores_after_nesting():
    """The depth counter must return fd 2 to the real sink, not to devnull."""
    saved = os.dup(2)
    sink_path = tempfile.mktemp(suffix=".fd2b")
    sink = os.open(sink_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        os.dup2(sink, 2)
        with _silence_stderr():
            with _silence_stderr():
                os.write(2, SILENCED)
        os.write(2, ALIVE)
        os.fsync(sink)
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        os.close(sink)

    with open(sink_path, "rb") as f:
        # Windows fd 2 is opened in text mode by the C runtime, so the bytes
        # arrive CRLF-expanded. Compare line content, not line endings.
        body = f.read().replace(b"\r\n", b"\n")
    os.unlink(sink_path)

    assert body == ALIVE, f"expected exactly {ALIVE!r}, got {body[:200]!r}"
