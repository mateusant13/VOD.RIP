"""A periodic pass must be able to name its own cost.

The watcher DM of 2026-11-08 accused this daemon of 9.8 MB/s of I/O and asked for
the file:line; `backend/logs/background.log` had nothing to answer with, because
the passes were silent. These tests pin the instrument: a pass that reads a
known number of bytes must report approximately that number, and an unmeasurable
host must say CANNOT-MEASURE rather than report zero.
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="io_counters measured on this host")


def test_a_pass_reports_the_bytes_it_read(tmp_path, caplog):
    import background_server as bs

    blob = tmp_path / "blob.bin"
    blob.write_bytes(os.urandom(12_000_000))

    def read_it():
        with open(blob, "rb") as handle:
            while handle.read(1 << 20):
                pass

    caplog.set_level(logging.INFO)
    bs._measured_pass("unit-read-12MB", read_it)

    line = next(r.message for r in caplog.records if "pass unit-read-12MB" in r.message)
    assert "CANNOT-MEASURE" not in line, line
    read_mb = float(line.split("read +")[1].split(" MB")[0])
    assert read_mb >= 11.0, f"reported {read_mb} MB for a 12 MB read: {line}"


def test_an_unmeasurable_host_says_so(monkeypatch, caplog):
    import background_server as bs

    monkeypatch.setattr(bs, "_io_snapshot", lambda: None)
    caplog.set_level(logging.INFO)
    bs._measured_pass("unit-unmeasurable", lambda: None)
    line = next(r.message for r in caplog.records if "pass unit-unmeasurable" in r.message)
    assert "CANNOT-MEASURE" in line, line
