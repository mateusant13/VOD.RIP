"""The transcribe child's commit ceiling: a report is not a bound.

MEASURED 2026-11-26 in backend/logs/worker.log (child pid 59956, one 10.7 h
episode, 4 370 chunks): `private commit 3789 MB is over the declared 2600 MB
ceiling` at 16:47:24, then `private commit 23764 MB` at 16:48:24 — +20 GB inside
ONE 60 s sampling interval, while the process kept transcribing. Two defects,
both pinned here:

  1. THE RETAINER OUTLIVED ITS CHUNK. `_clips_to_audio` built a `parts` list
     and then `np.concatenate(parts)` it, so a batch held 2x its own audio;
     `_decode_streams_safe` held every OfflineStream (features + audio) until
     the function returned, and nothing dropped either at the chunk boundary.
  2. THE OVER-CEILING VERDICT DID NOTHING. `memory_ceiling.sample()` returned
     `over: True` and the child carried on. Now the boundary samples itself,
     NAMES its retainers in MB, drops them, re-samples, and clamps the decode
     to one window for the rest of the process.

Arm 1 is RED on the pre-fix code (a synthetic series of decoded arrays through
the chunk loop keeps the previous chunk's buffer alive), arm 2 pins the acting
branch. No model, no GPU, no network: the recognizer is injected and the
sharded audio is real int16 PCM, read through the production `_ShardedAudio`.
"""

from __future__ import annotations

import gc
import logging
import sys
import weakref
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import archive_transcribe as at  # noqa: E402


# --- production-shaped shard files -----------------------------------------

def _sharded(tmp_path: Path, total_sec: float, shard_sec: float = 30.0) -> at._ShardedAudio:
    """Real _ShardedAudio over real int16 PCM (production storage format)."""
    n = max(1, int(np.ceil(total_sec / shard_sec)))
    files = []
    for i in range(n):
        lo, hi = at._shard_sample_bounds(i, shard_sec)
        n_s = max(0, min(hi, int(total_sec * at.SAMPLE_RATE)) - lo)
        p = tmp_path / f"shard-{i:03d}.pcm"
        p.write_bytes((np.arange(n_s, dtype=np.int16) % 251).tobytes())
        files.append(p)
    return at._ShardedAudio(files, shard_sec)


class _RecordingStream:
    """One OfflineStream stand-in that keeps what production keeps: the audio
    it was fed (sherpa copies the waveform into the stream's feature buffer)."""

    def __init__(self) -> None:
        self.samples = None
        self.result = _EmptyResult()

    def accept_waveform(self, sample_rate, samples) -> None:  # noqa: ARG002
        self.samples = samples


class _EmptyResult:
    text = ""
    tokens: list = []
    timestamps: list = []
    ys_log_probs = None


class _Rec:
    """Recognizer stand-in: real stream objects, no inference."""

    def __init__(self) -> None:
        self.streams: list[_RecordingStream] = []

    def create_stream(self):
        s = _RecordingStream()
        self.streams.append(s)
        return s

    def decode_streams(self, streams) -> None:  # noqa: ARG002
        return None

    def decode_stream(self, stream) -> None:  # noqa: ARG002
        return None


# --- arm 1 (RED before the fix): no chunk outlives its boundary -------------

def test_previous_chunk_buffer_is_dead_after_the_next_chunk_starts(tmp_path):
    """A chunk's audio must not be pinned by the chunk after it.

    The pre-fix `_clips_to_audio` appended every clip to `parts` and returned
    `np.concatenate(parts)` without dropping `parts`, and the sequential chunk
    loop never released `batch_audio` — so at the instant chunk i+1's audio
    exists, chunk i's is still alive. Driving the production `_clips_to_audio`
    + release exactly as the loop does makes the previous buffer collectable:
    if the retainer registry or `parts` still held it, the weakref would be
    live and this arm fails."""
    sharded = _sharded(tmp_path, 60.0)
    previous: weakref.ref | None = None
    for i in range(20):
        run = [(i, (2.0 * i, 2.0 * i + 1.5))]
        audio, clips, offsets = at._clips_to_audio(sharded, run)
        assert audio.size > 0, "the batch buffer must be real audio"
        assert clips and offsets
        if previous is not None:
            gc.collect()
            assert previous() is None, (
                f"chunk {i}: the PREVIOUS chunk's buffer is still referenced — "
                "a chunk outlived its boundary (this is the +20 GB retainer)"
            )
        previous = weakref.ref(audio)
        del audio
        at._release_retained_chunk_buffers()


#: A batch may spend at most this multiple of its own audio on building it.
#: MEASURED 2026-11-26 over a production-shaped batch (8 x 60 s windows through
#: real `_ShardedAudio`): the pre-fix `parts` + `np.concatenate(parts)` build
#: peaks at EXACTLY 2.00x (every part alive while the copy is written). The
#: single-destination build measures 1.19x at 8 windows and 1.05x at 32 (the
#: destination plus the one clip being copied in), so 1.5x is the line between
#: "one copy" and "two", with headroom for a shard-boundary split.
BATCH_BUILD_PEAK_RATIO = 1.5
#: MEASURED 2026-11-26: `_ShardedAudio.read` used to hold the int16 read, its
#: float32 astype, the /32768 temp AND the concatenate result at once — 2.00x
#: the returned window. Filling one destination in place measures 1.25x (the
#: window plus one shard's int16 temp).
WINDOW_READ_PEAK_RATIO = 1.5


def test_batch_buffer_is_one_allocation_not_a_parts_copy(tmp_path):
    """Building a batch costs the batch, not TWICE the batch.

    Pre-fix, `_clips_to_audio` appended every clip to `parts` and returned
    `np.concatenate(parts)`: for the whole construction every part AND the
    concatenated copy were alive, measured at 2.00x the batch. The batch is a
    committed retainer for the entire decode, so on the 23 764 MB run that
    doubling is paid on the thing that blew the ceiling."""
    import tracemalloc

    sharded = _sharded(tmp_path, 600.0, shard_sec=300.0)
    run = [(i, (60.0 * i, 60.0 * i + 60.0)) for i in range(8)]
    batch_bytes = 480.0 * at.SAMPLE_RATE * 4

    tracemalloc.start()
    try:
        audio, clips, offsets = at._clips_to_audio(sharded, run)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert audio.size == int(round(480.0 * at.SAMPLE_RATE))
    assert audio.dtype == np.float32
    assert len(clips) == len(offsets) == 8
    assert peak / batch_bytes <= BATCH_BUILD_PEAK_RATIO, (
        f"building the batch peaked at {peak / 1e6:.2f} MB for {batch_bytes / 1e6:.2f} MB "
        f"of audio ({peak / batch_bytes:.2f}x, cap {BATCH_BUILD_PEAK_RATIO}x) — "
        "a parts list plus a concatenated copy is the 2x retainer"
    )
    # A single ownership: the array IS the registry entry, so releasing the
    # registry releases the audio (nothing else holds it).
    assert at._retained_chunk_buffers()["batch_audio"] is audio
    at._release_retained_chunk_buffers()
    assert not at._retained_chunk_buffers()


def test_sharded_window_read_fills_one_destination(tmp_path):
    """A window read costs one window, not four copies of it.

    `_ShardedAudio.read` is the producer of every batch this process decodes,
    so its transient peak is charged to the same ceiling. Pre-fix it built a
    `parts` list, concatenated it, and (when padding was needed) remapped that
    into a third array — all while the int16 read and its float32 astype were
    still alive. The rewrite writes each shard straight into the destination,
    which also pads by construction."""
    import tracemalloc

    sharded = _sharded(tmp_path, 600.0, shard_sec=300.0)
    window_bytes = 60.0 * at.SAMPLE_RATE * 4

    tracemalloc.start()
    try:
        audio = sharded.read(0.0, 60.0)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert audio.size == int(round(60.0 * at.SAMPLE_RATE))
    assert audio.dtype == np.float32
    assert peak / window_bytes <= WINDOW_READ_PEAK_RATIO, (
        f"reading a 60 s window peaked at {peak / 1e6:.2f} MB for "
        f"{window_bytes / 1e6:.2f} MB of audio ({peak / window_bytes:.2f}x, "
        f"cap {WINDOW_READ_PEAK_RATIO}x) — a parts list plus concatenate plus "
        "a padded remap is four copies of the same window"
    )
    # The in-place fill must still reproduce the samples exactly across a shard
    # boundary (this fixture's shards are 300 s, so cut the window on one).
    cut = sharded.shard_sec - 2.0
    straddle = sharded.read(cut, cut + 6.0)
    assert np.array_equal(straddle[:2 * at.SAMPLE_RATE], sharded.read(cut, cut + 2.0))
    assert np.array_equal(straddle[2 * at.SAMPLE_RATE:], sharded.read(cut + 2.0, cut + 6.0))

    # A SUFFIX decode is the one case that pads: the plan is longer than the
    # decoded span, so a window past the span is answered with silence of the
    # right length instead of a short array (which would mistime every later
    # sample). Same files, `total_samples` from the plan.
    span_sec = sharded.total_sec
    suffix = at._ShardedAudio(
        sharded.files, sharded.shard_sec, total_samples=int(span_sec * 2 * at.SAMPLE_RATE),
    )
    assert np.array_equal(suffix.read(0.0, span_sec), sharded.read(0.0, span_sec)), (
        "same samples inside the decoded span"
    )
    past = suffix.read(span_sec, span_sec + 10.0)
    assert past.size == 10 * at.SAMPLE_RATE
    assert not past.any(), "the pad past the decoded span must be silence"


def test_decode_streams_are_released_at_the_batch_boundary(tmp_path):
    """`_decode_streams_safe`'s stream set must not survive the decode call.

    Production retains every OfflineStream (and the waveform/features it
    copied) for the whole call; the registry now names that set so the
    boundary drops it. A retainer that is still registered after the decode
    returned is the leak the ceiling guard would have to chase."""
    sharded = _sharded(tmp_path, 60.0)
    run = [(0, (0.0, 2.0)), (1, (10.0, 12.0))]
    audio, clips, offsets = at._clips_to_audio(sharded, run)
    rec = _Rec()
    out = at._transcribe_batch_parakeet(
        rec, audio, clips, None, clip_offsets=offsets, batch_size=2,
    )
    assert len(out) == 2
    assert len(rec.streams) == 2, "one stream per clip, as production does"
    assert "decode" not in at._retained_chunk_buffers(), (
        "the decoded batch's streams are still retained after the call returned"
    )


# --- arm 2: the over-ceiling verdict ACTS -----------------------------------

def _over_ceiling_sample(monkeypatch, *, over: bool) -> dict:
    """Patch the module seam the guard reads, keeping the real contract."""
    calls: list[dict] = []

    def _sample(ceiling_mb=at.CHILD_PRIVATE_COMMIT_CEILING_MB, *, owner=""):
        rec = {
            "private_mb": 9_000.0 if over else 1_000.0,
            "ceiling_mb": float(ceiling_mb),
            "over": over,
            "owner": owner,
            "at": 0.0,
        }
        calls.append(rec)
        return rec

    monkeypatch.setattr(at._memory_ceiling, "sample", _sample)
    return {"calls": calls}


def test_over_ceiling_drops_the_retainers_and_logs_them(
    tmp_path, monkeypatch, caplog,
):
    """Over the declared ceiling: NAME what is held, DROP it, prove the drop,
    and clamp the batch — never keep transcribing as if the sample were advice."""
    sharded = _sharded(tmp_path, 60.0)
    audio, clips, offsets = at._clips_to_audio(sharded, [(0, (0.0, 3.0))])
    held_mb = audio.nbytes / 1e6
    assert held_mb > 0.1
    ref = weakref.ref(audio)
    del audio

    seam = _over_ceiling_sample(monkeypatch, over=True)
    monkeypatch.setattr(at, "_commit_ceiling_clamped", False)
    monkeypatch.setattr(at, "_private_commit_mb", lambda: 9_000.0)
    calls: list[int] = []
    monkeypatch.setattr(at, "_empty_cuda_cache", lambda: calls.append(1))

    with caplog.at_level(logging.WARNING, logger=at.logger.name):
        verdict = at._commit_ceiling_check(where="chunk 7/4370")

    assert verdict["over"] is True
    assert verdict["ceiling_mb"] == float(at.CHILD_PRIVATE_COMMIT_CEILING_MB)
    # Named: the log line must carry the retainer and its MB, or the operator
    # learns a total and not a cause.
    assert "batch_audio" in verdict["retainers"], verdict["retainers"]
    # Per-retainer MB is rounded to 0.1 in the report, so the total is too.
    assert verdict["dropped_mb"] == pytest.approx(held_mb, abs=0.15)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "batch_audio" in text
    assert "9000" in text and str(int(at.CHILD_PRIVATE_COMMIT_CEILING_MB)) in text
    assert "chunk 7/4370" in text
    # Dropped: the registry is empty, the buffer collectable, the cache emptied.
    assert at._retained_chunk_buffers() == {}
    gc.collect()
    assert ref() is None, "the release must actually free the buffer"
    assert calls == [1], "torch's cache is returned when torch is the tenant"
    # Clamped: the batch that blew the ceiling is never sized again.
    assert at._commit_ceiling_clamped is True
    assert verdict["clamped"] is True
    assert at._parakeet_host_batch_cap() == 1
    assert at._commit_ceiling_check(where="chunk 8/4370")["clamped"] is True
    # Still sampled every boundary after the clamp: the boundary row is what a
    # plateau claim reads, so a clamped process must not go silent.
    assert len(seam["calls"]) == 2


def test_under_ceiling_keeps_the_batch_and_the_buffers(monkeypatch, caplog):
    """Under the ceiling: nothing is dropped, nothing is clamped, and the
    boundary row still prints this process's number (that row IS the plateau
    evidence, so a silent boundary would hide it)."""
    _over_ceiling_sample(monkeypatch, over=False)
    monkeypatch.setattr(at, "_commit_ceiling_clamped", False)
    buf = np.zeros(at.SAMPLE_RATE, dtype=np.float32)
    at._retain_chunk_buffer("batch_audio", buf)

    with caplog.at_level(logging.INFO, logger=at.logger.name):
        verdict = at._commit_ceiling_check(where="chunk 3/4370")

    assert verdict["over"] is False
    assert verdict["private_mb"] == 1_000.0
    assert verdict["dropped_mb"] == 0.0
    assert at._retained_chunk_buffers()["batch_audio"] is buf
    assert at._commit_ceiling_clamped is False
    rows = [r.getMessage() for r in caplog.records]
    assert any("chunk 3/4370 private_mb=1000" in m for m in rows), rows
    at._release_retained_chunk_buffers()


def test_ceiling_guard_survives_an_unreadable_probe(monkeypatch):
    """A probe that throws is not a reason to fail a chunk: the guard returns
    a not-over verdict and the decode continues."""
    def _boom(*a, **k):  # noqa: ARG001
        raise RuntimeError("no psutil here")

    monkeypatch.setattr(at._memory_ceiling, "sample", _boom)
    verdict = at._commit_ceiling_check(where="chunk 0/1")
    assert verdict["over"] is False
    assert verdict["where"] == "chunk 0/1"


def test_boundary_row_is_the_plateau_evidence(tmp_path, monkeypatch, caplog):
    """Twenty consecutive chunk boundaries, each releasing its own buffer,
    print a private_mb row that does not trend upward: the retained total is
    a constant, not a growing series. This is the harness form of the
    plateau claim — a real run prints the same rows on the real model."""
    sharded = _sharded(tmp_path, 120.0)
    series = [4_100.0 + 3.0 * (i % 4) for i in range(20)]

    def _sample(ceiling_mb=at.CHILD_PRIVATE_COMMIT_CEILING_MB, *, owner=""):  # noqa: ARG001
        mb = series[len(calls)]
        calls.append(mb)
        return {
            "private_mb": mb, "ceiling_mb": float(ceiling_mb),
            "over": mb > ceiling_mb, "owner": owner, "at": 0.0,
        }

    calls: list[float] = []
    monkeypatch.setattr(at._memory_ceiling, "sample", _sample)
    monkeypatch.setattr(at, "_commit_ceiling_clamped", False)

    retained: list[float] = []
    with caplog.at_level(logging.INFO, logger=at.logger.name):
        for i in range(20):
            audio, _clips, _offsets = at._clips_to_audio(
                sharded, [(i, (2.0 * i, 2.0 * i + 1.0))],
            )
            del audio
            retained.append(at._release_retained_chunk_buffers())
            at._commit_ceiling_check(where=f"chunk {i + 1}/20")
    rows = [r.getMessage() for r in caplog.records if "private_mb=" in r.getMessage()]
    assert len(rows) == 20, rows
    printed = [float(m.split("private_mb=")[1].split()[0]) for m in rows]
    assert printed == series, "one row per boundary, in order"
    assert max(printed) - min(printed) < 10.0, (
        "the boundary series must be flat, not a trend"
    )
    assert len(set(retained)) == 1 and retained[0] > 0, (
        f"every chunk releases the same bytes; got {retained}"
    )
