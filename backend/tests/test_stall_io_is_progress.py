"""A child that MOVES BYTES is working, even at 0.00 s CPU.

MEASURED 2026-11-12 (backend/logs/worker.log, row transcribe-twitch-2914873637):

    19:29:45  the fetch COMPLETED — audio.flac, 316 174 898 B, 18 343.3 s
    19:33:35  Parakeet recognizer loaded (provider=cuda threads=2)
    19:36:22  stall watchdog: ASR worker wedged: no observable progress for
              150s while consuming 0.00s CPU ... killing child pid 43676
    19:36:23  child cost: child io 4152.4 MB + self io 132.8 MB over 3016.3s
    19:36:23  stall: job released -> status=queued attempts 0->1
    19:36:23  scratch: removed 1 job dir(s) killed child 43676 left behind

The child's tree had moved 4 152.4 MB during the silence the verdict called
frozen, and the card was at 77 % utilisation: a host thread parked in a CUDA
synchronise burns no CPU while the decode proceeds. The verdict threw away a
whole decode pass over a FINISHED 316 MB fetch (`audio.flac`, 18 343.3 s — the
entire VOD). That file survived on disk only because `_has_resumable_prefix`
protects a sized dir; the attempt and its work did not.

These arms drive worker_server._stall_state directly (pure, clock-injected) and
pin both directions: bytes moving == healthy, bytes frozen == still condemned.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

os.environ.setdefault(
    "VODRIP_ARCHIVE_DB", str(Path(tempfile.mkdtemp(prefix="stall-io-")) / "archive.db")
)

import worker_server as ws  # noqa: E402


def _armed(io_bytes=0.0):
    """A holder as the watchdog leaves it right after its first tick."""
    holder: dict = {}
    assert ws._stall_state(
        holder, 0.0, marks="job=running#", cpu_seconds=10.0, io_bytes=io_bytes
    ) is None
    return holder


def test_a_gpu_sync_child_that_moves_bytes_is_not_wedged():
    """THE MEASURED CASE: 0.00 s CPU, frozen marks, gigabytes moving."""
    holder = _armed(io_bytes=0.0)
    now = 0.0
    # 20 polls a second apart, each moving ~4 MB of pure io with ZERO cpu.
    for _ in range(20):
        now += 1.0
        assert ws._stall_state(
            holder, now, marks="job=running#",
            cpu_seconds=10.0,            # not one extra CPU tick
            io_bytes=now * 4e6,          # but bytes keep moving
            bound_s=10.0,
        ) is None, "bytes moving is progress; the CUDA-sync child must survive"


def test_a_child_that_moves_nothing_is_still_condemned():
    """The negative arm: silence on BOTH counters is a wedge, as before."""
    holder = _armed(io_bytes=500.0)
    reason = ws._stall_state(
        holder, 50.0, marks="job=running#",
        cpu_seconds=10.0, io_bytes=500.0, bound_s=10.0,
    )
    assert reason is not None, "a child burning no CPU and moving no byte is wedged"
    assert "no observable progress" in reason


def test_an_unmeasurable_io_reading_never_invents_motion():
    """None is 'no evidence' — it must not read as progress NOR as a wedge."""
    holder = _armed(io_bytes=None)
    assert ws._stall_state(
        holder, 5.0, marks="job=running#", cpu_seconds=10.0,
        io_bytes=None, bound_s=10.0,
    ) is None
    # It also never resets the clock by pretending bytes moved: with cpu
    # frozen and io unmeasurable the bound still expires.
    reason = ws._stall_state(
        holder, 50.0, marks="job=running#", cpu_seconds=10.0,
        io_bytes=None, bound_s=10.0,
    )
    assert reason is not None


def test_the_io_floor_is_sized_against_the_measured_shapes():
    """A real phase clears the floor by an order of magnitude; a stall is 0."""
    moved_per_poll = 1.42e6 * ws._STALL_POLL_S   # the killed child's own rate
    assert moved_per_poll > 10 * ws._STALL_IO_MOTION_BYTES, (
        f"1.42 MB/s over a {ws._STALL_POLL_S:.0f}s poll moved {moved_per_poll:.0f} B, "
        f"only {moved_per_poll / ws._STALL_IO_MOTION_BYTES:.1f}x the floor"
    )
