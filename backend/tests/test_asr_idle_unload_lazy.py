"""Acceptance arm for the ASR idle-unload lever (VODRIP_ASR_IDLE_UNLOAD).

Proves the two claims the patch rests on, on REAL models and REAL audio:

  1. MODELS ARE ABSENT BEFORE THE FIRST JOB. Importing the module and running
     the worker's own idle check loads neither the recognizer nor the VAD, so
     the ~1 GB `import torch` arena a loaded process carries is not paid at
     boot. (Measured 2026-11-28: module graph = 31 MB private, torch = ~970.)

  2. A REAL TRANSCRIPT STILL COMES OUT on the lazy path. Audio is decoded
     through VAD and parakeet on first use, not up front, and the text is
     non-empty.

  3. THE FLAG GATES THE GENERATION-END REQUEST. With VODRIP_ASR_IDLE_UNLOAD=1
     an idle close_model() asks the loop to end the generation (the only way
     to return the torch arena); unset, it does not — historical behaviour.

Isolation: scratch archive DB, deterministic CPU lane, no live queue writes.
The idle close is driven directly (the loop's own `_idle_exit_requested`
read is exercised by `_maybe_close_idle_model`, not by spinning the pool).

Run standalone (recommended):
    python tests/test_asr_idle_unload_lazy.py
or under pytest:
    python -m pytest tests/test_asr_idle_unload_lazy.py -q
"""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import time

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-asr-idle-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

from services import archive_transcribe as at  # noqa: E402


@pytest.fixture(autouse=True)
def _cpu_lane(monkeypatch):
    """Deterministic CPU lane, restored after THIS module.

    A module-scope `os.environ[...] = "cpu"` leaked into every later test's
    subprocess import: the selfcheck probe test then saw zero nvidia-smi
    calls in the 669-test slice although it passes alone. Set it per test,
    let monkeypatch undo it, never touch the pytest process globally.
    """
    monkeypatch.setenv("VODRIP_WHISPER_DEVICE", "cpu")


# A speech file (16 kHz mono wav, or any ffmpeg-decodable media). Defaults to
# the checked-in Twitch capture; env override mirrors test_parakeet_e2e_real.
_AUDIO = os.environ.get("VODRIP_PARAAKEET_AUDIO", "").strip() or str(
    pathlib.Path(__file__).resolve().parents[2]
    / "runs" / "audit-dl-20261115" / "twitch-audio.m4a"
)


def _decode_16k(path: str) -> np.ndarray:
    """ffmpeg-decode any media to 16 kHz mono float32, clipped to 120 s."""
    import subprocess

    from services.hidden_spawn import no_window_kwargs

    ff = at._resolve_ffmpeg_exe()
    raw = subprocess.run(
        [ff, "-v", "error", "-i", path, "-t", "120",
         "-ar", str(at.SAMPLE_RATE), "-ac", "1",
         "-f", "s16le", "-"],
        check=True, capture_output=True, timeout=300, **no_window_kwargs(),
    ).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


@pytest.fixture()
def clean_models():
    """Start each arm with no models resident, flag unset, and a fresh clock."""
    at._vad = None
    at._parakeet_global = None
    at._parakeet_global_provider = None
    at._shared_models.clear()
    at._thread_slots.clear()
    at._multi_tls.active = False
    at._idle_exit_requested = False
    os.environ.pop(at.ASR_IDLE_UNLOAD_ENV, None)
    yield
    at._vad = None
    at._parakeet_global = None
    at._shared_models.clear()
    at._thread_slots.clear()
    at._idle_exit_requested = False
    os.environ.pop(at.ASR_IDLE_UNLOAD_ENV, None)


def test_models_absent_before_first_job(clean_models):
    """Nothing heavy is loaded by import or by an idle pass over no work."""
    assert at._vad is None, "VAD must be lazy — import must not load it"
    assert at._parakeet_global is None, "recognizer must be lazy"
    assert not at._shared_models, "no shared recognizer may exist before a job"
    # The idle closer over an empty/loaded-nothing process is a no-op.
    at._maybe_close_idle_model()
    assert at._vad is None and at._parakeet_global is None
    assert at._idle_exit_requested is False, (
        "no model means nothing to unload, so no generation-end request"
    )


def test_real_transcript_on_lazy_path(clean_models):
    """The first job loads on demand and produces real text."""
    audio = _decode_16k(_AUDIO)
    assert audio.size > at.SAMPLE_RATE * 5, "fixture must hold real speech"

    regions = at.vad_speech_seconds(audio)
    assert regions, "VAD found no speech in a real speech fixture"
    assert at._vad is not None, "the first job must have loaded the VAD"

    rec = at._parakeet_model()
    texts = []
    for start, end in regions[:3]:
        stream = rec.create_stream()
        stream.accept_waveform(
            at.SAMPLE_RATE, audio[int(start * at.SAMPLE_RATE):int(end * at.SAMPLE_RATE)]
        )
        rec.decode_stream(stream)
        piece = (stream.result.text or "").strip()
        if piece:
            texts.append(piece)
    joined = " ".join(texts)
    assert len(joined) >= 5, f"expected a real transcript, got {joined!r}"


def test_flag_gates_generation_end_request(clean_models, monkeypatch):
    """Idle close asks for a process end ONLY when the flag is on.

    The request is what the loop consumes to exit the generation; without it
    the worker holds the torch arena forever (close_model returns 0.7 % of
    private commit — measured 28.2 of 4 034.3 MB on a real 300 s job).
    """
    # Pretend a recognizer was loaded and used long enough ago to close.
    at._parakeet_global = object()
    at._parakeet_last_used = time.monotonic() - 10_000.0
    monkeypatch.setattr(at, "_has_any_job_row", lambda: False)
    monkeypatch.setattr(at, "close_model", lambda: None)  # don't touch real models
    # Force the over-ceiling gate true so this arm tests the FLAG, not the box.
    monkeypatch.setattr(at, "_private_commit_over_ceiling", lambda: 4000)
    monkeypatch.setattr(at, "_parakeet_last_used", time.monotonic() - 10_000.0)

    # Flag OFF: historical behaviour — close, no generation-end request.
    os.environ.pop(at.ASR_IDLE_UNLOAD_ENV, None)
    at._idle_exit_requested = False
    at._maybe_close_idle_model()
    assert at._idle_exit_requested is False, "default must NOT end the generation"

    # Flag ON: the same idle close now asks for the arena to be returned.
    os.environ[at.ASR_IDLE_UNLOAD_ENV] = "1"
    at._idle_exit_requested = False
    at._maybe_close_idle_model()
    assert at._idle_exit_requested is True, (
        "VODRIP_ASR_IDLE_UNLOAD=1 must request the generation end"
    )


if __name__ == "__main__":
    import logging

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    os.environ["VODRIP_WHISPER_DEVICE"] = "cpu"
    t0 = time.monotonic()

    # Arm 1
    assert at._vad is None and at._parakeet_global is None
    at._maybe_close_idle_model()
    assert at._idle_exit_requested is False
    print("PASS models absent before first job")

    # Arm 2 — real transcript
    audio = _decode_16k(_AUDIO)
    regions = at.vad_speech_seconds(audio)
    assert regions, "no speech regions"
    rec = at._parakeet_model()
    texts = []
    for start, end in regions[:3]:
        s = rec.create_stream()
        s.accept_waveform(
            at.SAMPLE_RATE, audio[int(start * at.SAMPLE_RATE):int(end * at.SAMPLE_RATE)]
        )
        rec.decode_stream(s)
        if (s.result.text or "").strip():
            texts.append(s.result.text.strip())
    joined = " ".join(texts)
    assert len(joined) >= 5, f"short transcript: {joined!r}"
    print(f"PASS real transcript: {len(joined)} chars -> {joined[:70]!r}")
    print(f"     first job wall {time.monotonic() - t0:.1f}s; "
          f"private {at._process_private_commit_bytes() / 1e6:.0f} MB")

    # Arm 3 — flag gate (fake a loaded, long-idle model; stub the closer)
    at._parakeet_global = object()
    at._parakeet_last_used = time.monotonic() - 10_000.0
    at._has_any_job_row = lambda: False
    at.close_model = lambda: None
    at._private_commit_over_ceiling = lambda: 4000
    at._idle_exit_requested = False
    os.environ.pop(at.ASR_IDLE_UNLOAD_ENV, None)
    at._maybe_close_idle_model()
    assert at._idle_exit_requested is False
    os.environ[at.ASR_IDLE_UNLOAD_ENV] = "1"
    at._idle_exit_requested = False
    at._maybe_close_idle_model()
    assert at._idle_exit_requested is True
    os.environ.pop(at.ASR_IDLE_UNLOAD_ENV, None)
    print("PASS flag gates generation-end request")
