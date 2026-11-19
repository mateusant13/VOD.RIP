"""decode_audio's PCM pipe drain is rate-limited (DM 8148445aadf9f1ee5965.md).

Measured 2026-11: ``python.exe(4284)`` = ``backend/worker_server.py`` was the
top disk pressure on the machine at 55.9 MB/s across 3 procs (signals
disk+creation), then 0.00 MB/s six seconds later — one ffmpeg decoding one
VOD's audio while ``capture_output=True`` (``communicate()``) read the pipe
flat out, i.e. the decode read the source at disk speed.

These tests run the SAME synthetic PCM through ``decode_audio`` twice, with
``hidden_spawn.Popen`` monkeypatched (the production spawn path is exactly
what the function must use) so no ffmpeg is needed:

  * unlimited arm (``VODRIP_DECODE_MAX_MBPS=0``): the reference, returns
    immediately;
  * throttled arm (``VODRIP_DECODE_MAX_MBPS=1``): 4 MiB at 1 MiB/s must take
    at least 2.5 s and return byte-identical float32 samples.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import archive_transcribe as at  # noqa: E402
from services import hidden_spawn  # noqa: E402

_PAYLOAD_BYTES = 4 * 1024 * 1024  # 1 048 576 float32 samples


class _FakeStdout:
    """A pipe-shaped stdout: read(n) returns at most n bytes, b"" at EOF."""

    def __init__(self, data: bytes, proc: "_FakePopen") -> None:
        self._data = data
        self._pos = 0
        self._proc = proc
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        self._proc.reads.append((time.monotonic(), self._pos))
        return chunk

    def close(self) -> None:
        self.closed = True


class _FakeStderr:
    def __init__(self, data: bytes, proc: "_FakePopen") -> None:
        self._data = data
        self._proc = proc

    def read(self) -> bytes:
        self._proc.stderr_drained = True
        return self._data

    def close(self) -> None:
        pass


class _FakePopen:
    """Stand-in for ``hidden_spawn.Popen``: emits ``data`` over the pipe."""

    def __init__(self, data: bytes, stderr: bytes = b"", exit_code: int = 0) -> None:
        self.reads: list = []  # (monotonic timestamp, bytes consumed so far)
        self.killed = False
        self.stderr_drained = False
        self.kwargs: dict = {}
        self.cmd: list = []
        self.stdout = _FakeStdout(data, self)
        self.stderr = _FakeStderr(stderr, self)
        self._returncode = exit_code

    def wait(self, timeout=None):  # noqa: ARG002 - mirrors subprocess.Popen
        return self._returncode

    def poll(self):
        return self._returncode

    def kill(self) -> None:
        self.killed = True
        self._returncode = -9

    @property
    def returncode(self):
        return self._returncode


def _install_fake(monkeypatch, data: bytes, *, stderr: bytes = b"", exit_code: int = 0):
    """Route hidden_spawn.Popen → fake; refuse the old communicate() path."""
    spawned: list = []

    def _fake_popen(cmd, **kw):
        if kw.get("stdout") is None or kw.get("stderr") is None:
            raise AssertionError(f"decode_audio must pipe stdout+stderr: {kw}")
        proc = _FakePopen(data, stderr=stderr, exit_code=exit_code)
        proc.cmd = list(cmd)
        proc.kwargs = kw
        spawned.append(proc)
        return proc

    def _fake_run(*args, **kw):
        raise AssertionError(
            "decode_audio must not use hidden_spawn.run/communicate() — "
            "it drains the PCM pipe at disk speed"
        )

    monkeypatch.setattr(hidden_spawn, "Popen", _fake_popen)
    monkeypatch.setattr(hidden_spawn, "run", _fake_run)
    return spawned


def _payload() -> bytes:
    rng = np.random.default_rng(1234)
    return rng.standard_normal(_PAYLOAD_BYTES // 4).astype(np.float32).tobytes()


def test_unlimited_budget_returns_immediately(monkeypatch):
    """VODRIP_DECODE_MAX_MBPS=0 restores the old drain-at-full-speed behaviour."""
    payload = _payload()
    monkeypatch.setenv(at.DECODE_MAX_MBPS_ENV, "0")
    spawned = _install_fake(monkeypatch, payload)

    started = time.monotonic()
    audio = at.decode_audio("fake-vod.mp4", ffmpeg_bin="ffmpeg")
    elapsed = time.monotonic() - started

    assert elapsed < 1.0, f"unlimited drain slept {elapsed:.2f}s"
    assert len(spawned) == 1
    assert spawned[0].reads[-1][1] == _PAYLOAD_BYTES  # whole payload consumed
    assert spawned[0].stderr_drained
    assert audio.dtype == np.float32 and audio.ndim == 1
    assert audio.size == _PAYLOAD_BYTES // 4
    assert audio.flags.writeable


def test_throttled_budget_matches_unlimited_and_takes_its_time(monkeypatch):
    """1 MiB/s over 4 MiB must pace the drain AND change no sample."""
    payload = _payload()

    monkeypatch.setenv(at.DECODE_MAX_MBPS_ENV, "0")
    _install_fake(monkeypatch, payload)
    reference = at.decode_audio("fake-vod.mp4", ffmpeg_bin="ffmpeg")

    monkeypatch.setenv(at.DECODE_MAX_MBPS_ENV, "1")
    spawned = _install_fake(monkeypatch, payload)
    started = time.monotonic()
    throttled = at.decode_audio("fake-vod.mp4", ffmpeg_bin="ffmpeg")
    elapsed = time.monotonic() - started

    assert elapsed >= 2.5, f"throttle did not pace the drain ({elapsed:.2f}s)"
    assert len(spawned) == 1
    proc = spawned[0]
    first_ts = proc.reads[0][0]
    last_ts = proc.reads[-1][0]
    assert last_ts - first_ts >= 2.5, "reads came back unpaced"
    assert proc.reads[-1][1] == _PAYLOAD_BYTES
    assert proc.stderr_drained
    assert np.array_equal(throttled, reference)
    assert np.array_equal(throttled.view(np.uint32), reference.view(np.uint32))
    assert throttled.dtype == np.float32 and throttled.ndim == 1


def test_failed_decode_keeps_the_existing_error(monkeypatch):
    """A non-zero child still raises the same RuntimeError wording."""
    monkeypatch.setenv(at.DECODE_MAX_MBPS_ENV, "0")
    _install_fake(monkeypatch, b"", stderr=b"boom", exit_code=1)

    try:
        at.decode_audio("fake-vod.mp4", ffmpeg_bin="ffmpeg")
    except RuntimeError as exc:
        assert str(exc) == "ffmpeg decode failed for fake-vod.mp4: boom"
    else:
        raise AssertionError("a failed ffmpeg decode must raise RuntimeError")


def test_the_default_budget_also_paces(monkeypatch):
    """The knob has a default, and the DEFAULT is what the app actually runs.

    Without this arm, raising the default to a value that re-creates the
    measured burst (the DM's 55.9 MB/s) keeps every other test green: they pin
    `1` and `0`, never "unset". 4 MiB at the declared default of 8 MiB/s takes
    at least 0.4 s; with the pacing sleep deleted this arm goes RED.
    """
    payload = _payload()
    monkeypatch.delenv(at.DECODE_MAX_MBPS_ENV, raising=False)
    spawned = _install_fake(monkeypatch, payload)

    started = time.monotonic()
    audio = at.decode_audio("fake-vod.mp4", ffmpeg_bin="ffmpeg")
    elapsed = time.monotonic() - started

    assert at._decode_max_bytes_per_sec() == 8 * 1024 * 1024
    assert elapsed >= 0.4, f"the default budget did not pace the drain ({elapsed:.2f}s)"
    assert spawned[0].reads[-1][1] == _PAYLOAD_BYTES
    assert audio.size == _PAYLOAD_BYTES // 4


def _shard_payload(shards: int = 4, shard_sec: float = 1.0) -> bytes:
    """int16 PCM covering `shards` shards at the module's SAMPLE_RATE."""
    samples = int(shard_sec * at.SAMPLE_RATE) * shards
    rng = np.random.default_rng(4321)
    return (rng.standard_normal(samples) * 8000).astype(np.int16).tobytes()


def test_decode_to_shards_honours_the_budget(monkeypatch):
    """The SHARD decode must be paced by the same budget as decode_audio.

    Measured 2026-11-19: this path had no budget at all, so a live
    transcription was the box's top IO producer (4.8 MB/s read + 4.8 MB/s
    write, 1 832 ops/s) while `decode_audio` next door paced itself. A budget
    on one decode path and not the other is not a budget.
    """
    payload = _shard_payload(shards=4, shard_sec=1.0)  # 4 shards * 32 kB/s*2
    monkeypatch.setenv(at.DECODE_MAX_MBPS_ENV, "0.064")  # 64 kB/s => ~2 s
    spawned = _install_fake(monkeypatch, payload)

    started = time.monotonic()
    shards = list(at._decode_to_shards("fake-vod.flac", out_dir=None, shard_sec=1.0))
    elapsed = time.monotonic() - started

    assert len(spawned) == 1, "the shard decode must spawn exactly one ffmpeg"
    assert len(shards) == 4, f"expected 4 shards, got {len(shards)}"
    assert elapsed >= 0.5, f"the shard drain was not paced ({elapsed:.2f}s)"
    # every byte still made it through: pacing must not truncate the decode
    assert sum(a.size for _s, a in shards) * 2 == len(payload)


def test_decode_to_shards_unlimited_is_fast(monkeypatch):
    """The control: with the budget off the same decode must NOT pace.

    Without this arm the first test passes on a `time.sleep` that always
    runs, which proves nothing about the budget.
    """
    payload = _shard_payload(shards=4, shard_sec=1.0)
    monkeypatch.setenv(at.DECODE_MAX_MBPS_ENV, "0")
    _install_fake(monkeypatch, payload)

    started = time.monotonic()
    shards = list(at._decode_to_shards("fake-vod.flac", out_dir=None, shard_sec=1.0))
    elapsed = time.monotonic() - started

    assert len(shards) == 4
    assert elapsed < 0.5, f"an unlimited shard drain slept {elapsed:.2f}s"
