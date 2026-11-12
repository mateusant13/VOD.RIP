"""ChildIoMeter: the io instrument that answers a stutter DM for this tree.

The first version of this instrument measured at child EXIT and reported
`io 0.0 MB` for a child that had read 96 MB — psutil cannot read a dead pid.
That is the defect these two arms pin: the busy arm MUST see the bytes, the idle
arm MUST stay quiet (a quiet child is the other half of the same answer).
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import worker_server  # noqa: E402


class _Sink:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, text: str) -> None:
        self.lines.append(text.rstrip("\n"))


def _run_child(code: str, args: list[str], life_s: float) -> tuple[float | None, str]:
    """Spawn `code` hidden, meter it while alive, return (child bytes, log line)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    stop = threading.Event()
    before = worker_server._tree_io_bytes()
    started = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-c", code, *args],
        creationflags=flags,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    meter = worker_server.ChildIoMeter(proc.pid, stop)
    meter.start()
    try:
        time.sleep(life_s)
        proc.wait(timeout=60)
    finally:
        stop.set()
        meter.join(timeout=30)
    sink = _Sink()
    worker_server._child_cost(sink, before, meter, started, proc.returncode)
    line = next(text for text in sink.lines if "child cost:" in text)
    return meter.total(), line


@pytest.mark.parametrize(
    "code,args,moved_floor",
    [
        ("import time; time.sleep(4)", [], 0.0),
        (
            "import sys, time\n"
            "fh = open(sys.argv[1], 'rb')\n"
            "fh.read()\n"
            "fh.close()\n"
            "time.sleep(2)\n",
            ["@bigfile@"],
            20_000_000,
        ),
    ],
    ids=["idle", "busy"],
)
def test_child_io_is_attributed_while_the_child_lives(
    code: str, args: list[str], moved_floor: float, tmp_path
) -> None:
    big = tmp_path / "probe.bin"
    big.write_bytes(b"q" * 24_000_000)
    args = [str(big) if a == "@bigfile@" else a for a in args]

    moved, line = _run_child(code, args, 4.5)

    assert moved is not None, line
    assert "CANNOT-MEASURE" not in line, line
    # The line states a rate and names the ceiling it is judged against.
    assert "MB/s" in line and "ceiling" in line, line
    assert moved >= moved_floor, line
