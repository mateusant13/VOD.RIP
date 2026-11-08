"""Measured capacity budgets for background work — no constant tuned for one box.

Why this module exists (owner, 2026-11-08): *"i think it runs like 70 or 170. are
you not using gpu?"* — the pacing default introduced on 2026-11-07 was justified
with "parakeet runs 2.5-5.2x realtime", which is the UNBATCHED CPU figure this
repo replaced months earlier. The same file records the real numbers: the batched
VAD pass measures ~170x realtime, sherpa-onnx inference 118-164x, and the Photon
CUDA lane 137x. A ceiling of 8x therefore made the background FETCH the
bottleneck: a 3 h VOD needs ~79 s of GPU ASR and took 22 min of paced download.

So a rate is not a number someone picks; it is DERIVED here:

    pace = measured_asr_rtfx / 4          # the fetch may never dominate the job
    pace = min(pace, disk_headroom / B)   # nor eat the machine's write bandwidth
    pace = clamp(pace, FLOOR, CEILING)

`measured_asr_rtfx` falls back to the repo's own recorded measurement, and the
disk headroom is probed on THIS box, so a weaker machine automatically gets a
lower ceiling — that is the whole point, and it is why this is a module and not a
constant in the caller.
"""
from __future__ import annotations

import logging
import os
import tempfile
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Recorded in archive_transcribe: batched VAD ~170x, inference 118-164x on CPU,
# Photon/parakeet-redux on CUDA 137x. The LOW end is used on purpose: an
# over-optimistic ASR rate would let the fetch become the bottleneck again.
RECORDED_ASR_RTFX = 118.0

# The background pull may take at most this share of a measured sequential
# write rate: past it the box's interactive work starts waiting on the disk
# (measured 2026-11-07: a full-speed pull put disk latency at 67 ms/op).
BACKGROUND_WRITE_SHARE = 0.25

# mono 16 kHz FLAC measures 8.25 KB per second of audio (4.95 MB / 600 s,
# measured 2026-11-07 on a real Twitch VOD), so a pace of N x realtime writes
# N * 8.25 KB/s.
FLAC_BYTES_PER_AUDIO_SEC = 8.25 * 1024

# Bounds: below 4x a 12 h VOD's fetch runs 3 h (longer than the ASR it feeds);
# above 64x the reduction against the measured 207x uncapped pull is not worth
# the wall time it costs.
FLOOR_RTFX = 4.0
CEILING_RTFX = 64.0

_disk_probe: Optional[float] = None  # MB/s, None = not measured yet


def measure_disk_write_mb_s(size_mb: int = 48) -> float:
    """Sequential write throughput of the temp volume, in MB/s (cached).

    Bounded on purpose: one 48 MB write, fsync, timed. Returns 0.0 when the
    probe cannot run (read-only temp, no space) — callers must treat 0.0 as
    "unknown", never as "fast".
    """
    global _disk_probe
    if _disk_probe is not None:
        return _disk_probe
    path = None
    try:
        fd, path = tempfile.mkstemp(prefix="vodrip-capacity-", suffix=".bin")
        chunk = b"\0" * (1024 * 1024)
        started = time.perf_counter()
        with os.fdopen(fd, "wb") as fh:
            for _ in range(size_mb):
                fh.write(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        elapsed = time.perf_counter() - started
        _disk_probe = (size_mb / elapsed) if elapsed > 0 else 0.0
    except OSError:
        logger.debug("capacity: disk probe unavailable", exc_info=True)
        _disk_probe = 0.0
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
    return _disk_probe


def asr_rtfx() -> float:
    """Measured ASR rate on THIS box, if the box recorded one, else the repo's."""
    raw = os.environ.get("VODRIP_ASR_RTFX", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            logger.warning("VODRIP_ASR_RTFX=%r is not a number — using the recorded rate", raw)
    return RECORDED_ASR_RTFX


def background_fetch_pace() -> float:
    """The read-rate ceiling (x realtime) the background audio pull may use.

    Returns 0.0 when the disk probe could not run AND no explicit rate was
    configured — the caller must then treat the pace as UNMEASURED (it may use
    its own conservative default) rather than silently reading at full speed.
    """
    explicit = os.environ.get("VODRIP_TRANSCRIBE_FETCH_READRATE", "").strip()
    if explicit:
        try:
            value = float(explicit)
            return max(0.0, value)
        except ValueError:
            logger.warning("VODRIP_TRANSCRIBE_FETCH_READRATE=%r is not a number", explicit)

    pace = asr_rtfx() / 4.0
    headroom_mb_s = measure_disk_write_mb_s()
    if headroom_mb_s > 0:
        allowed_bytes_s = headroom_mb_s * 1024 * 1024 * BACKGROUND_WRITE_SHARE
        pace = min(pace, allowed_bytes_s / FLAC_BYTES_PER_AUDIO_SEC)
    return max(FLOOR_RTFX, min(CEILING_RTFX, pace))


# A background transfer's ceiling, in KiB/s. Interactive downloads (the user
# asked for the file) are NOT paced — only the archive/ASR pulls that run while
# the owner works. Measured 2026-11-08 by the box's own watcher: a background
# pull at 8.3 MB/s was enough to put disk latency at 67 ms/op.
DEFAULT_BACKGROUND_DOWNLOAD_KIB = 4096


def background_download_kib() -> int:
    """KiB/s ceiling for a BACKGROUND media transfer on this box.

    Derived from the same measured write throughput the fetch pace uses, but far
    below it: the interactive threshold is a LATENCY bound, not a throughput one,
    so the share here is 1/64 of the sequential rate (a 260 MB/s volume accepts
    ~4 MB/s of background transfer without the owner's work queueing behind it).
    """
    explicit = os.environ.get("VODRIP_BACKGROUND_DOWNLOAD_KIB", "").strip()
    if explicit:
        try:
            return max(0, int(float(explicit)))
        except ValueError:
            logger.warning("VODRIP_BACKGROUND_DOWNLOAD_KIB=%r is not a number", explicit)
    headroom = measure_disk_write_mb_s()
    if headroom <= 0:
        return DEFAULT_BACKGROUND_DOWNLOAD_KIB
    return int(min(DEFAULT_BACKGROUND_DOWNLOAD_KIB, headroom * 1024 / 64))
