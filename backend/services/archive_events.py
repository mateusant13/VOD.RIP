"""Acoustic-event detection for the archive — PANNs Cnn14 (laugh/clap/scream/music…).

Pipeline stage (the one piece the VOD.RIP transcription stack was missing):
  ffmpeg decode (16k mono) -> Silero VAD speech regions -> resample to 32k
  -> Cnn14_DecisionLevelMax framewise scores (10 ms frames over 527 AudioSet
  classes) -> thresholded runs -> ``audio_events`` rows (start, end, event,
  score). Runs standalone via kind='events' jobs or automatically after each
  transcribe job when VODRIP_EVENTS_ENABLED=1.

Design notes:
  * Only VAD speech regions are scored (the same dead-air skip the whisper
    stage uses): a 13.5 h VOD becomes ~7.5 h of windows, ~28 s of GPU work.
  * SoundEventDetection (frame-level) is used instead of AudioTagging
    (clip-level) so events carry real boundaries — the paste's "acoustic
    event detection" needs timestamps, not flags.
  * Model + weights are the package defaults (Cnn14_DecisionLevelMax_mAP=
    0.385.pth under the AI-models folder /panns_data); panns_inference is
    imported lazily on first use, so a worker with events disabled never
    pays its import cost. A checkpoint still in a legacy home (~/panns_data
    or <cache>/panns_data) is reused until the models folder is populated.

  Env knobs (all optional, VODRIP_WHISPER_* style):
  VODRIP_EVENTS_ENABLED     0|1   auto-run after each transcribe job (default 1)
  VODRIP_EVENTS_THRESHOLD        frame-probability threshold (default 0.35)
  VODRIP_EVENTS_MIN_SEC          minimum event duration (default 0.4)
  VODRIP_EVENTS_WINDOW_SEC       SED window length (default 30)
  VODRIP_EVENTS_DEVICE           cuda|cpu (default: cuda when available)
  VODRIP_EVENTS_CLASSES          comma-separated AudioSet labels (default: interest set)
  VODRIP_EVENTS_CHECKPOINT       Cnn14_DecisionLevelMax .pth path
                                 (default <AI-models folder>/panns_data/Cnn14_DecisionLevelMax_mAP=0.385.pth)
"""
from __future__ import annotations

import logging
import threading
import os
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from services import archive_db
from services import http_opener

logger = logging.getLogger(__name__)

SR_16K = 16000
SR_32K = 32000
FRAME_SEC = 0.01  # SED hop 320 @ 32 kHz -> one score vector per 10 ms

# Env knobs (all optional).
ENABLED_ENV = "VODRIP_EVENTS_ENABLED"
THRESHOLD_ENV = "VODRIP_EVENTS_THRESHOLD"
MIN_SEC_ENV = "VODRIP_EVENTS_MIN_SEC"
WINDOW_ENV = "VODRIP_EVENTS_WINDOW_SEC"
DEVICE_ENV = "VODRIP_EVENTS_DEVICE"
CLASSES_ENV = "VODRIP_EVENTS_CLASSES"
CHECKPOINT_ENV = "VODRIP_EVENTS_CHECKPOINT"

# 0.5 dropped every real event on music-heavy stream VODs (measured: genuine
# laughter scores 0.4-0.53 under background music; Speech/Music dominate at
# 0.84-0.87 but are outside the interest set). 0.35 surfaces those runs while
# staying above the 0.28-0.36 noise floor.
DEFAULT_THRESHOLD = 0.35
DEFAULT_MIN_SEC = 0.4
DEFAULT_WINDOW_SEC = 30.0

# The paste's interest set (laughter, scream, clapping, cheering, crying, …)
# mapped onto AudioSet v1 label names; entries missing from the model's 527
# labels are dropped at runtime (e.g. 'Scream' is not a v1 label).
DEFAULT_CLASSES = [
    "Laughter",
    "Clapping",
    "Cheering",
    "Applause",
    "Crying, sobbing",
    "Cough",
    "Music",
    "Singing",
    "Gunshot, gunfire",
    "Explosion",
    "Shout",
    "Whoop",
    "Sigh",
    "Gasp",
    "Whistle",
]

_sed: Any = None  # lazily-built SoundEventDetection (module-global, like the whisper cache)
_sed_device: Optional[str] = None  # device the loaded _sed copy was built for
_sed_lock = threading.RLock()
_sed_infer_lock = threading.Lock()


# --- configuration -------------------------------------------------------

def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        logger.warning("Bad %s=%r — using %s", name, os.environ.get(name), default)
        return default


def events_enabled() -> bool:
    """True when events auto-run after each transcribe job (default ON).

    VODRIP_EVENTS_ENABLED=0 opts out (tests/constrained boxes); any other
    value or an unset var means enabled — the laughs/screams stage is part
    of a normal transcription now, not an opt-in extra."""
    return os.environ.get(ENABLED_ENV, "").strip().lower() not in ("0", "false", "no", "off")



def event_classes(available: Optional[list[str]] = None) -> list[str]:
    """Interest classes for detection: env override (comma list) else default set.

    available: the model's label list; classes it lacks are dropped (pure —
    tests pass a fake list). None = trust the env/default (used at runtime)."""
    raw = os.environ.get(CLASSES_ENV, "").strip()
    wanted = [c.strip() for c in raw.split(",") if c.strip()] if raw else list(DEFAULT_CLASSES)
    if available is None:
        return wanted
    return [c for c in wanted if c in available]


def _effective_device() -> str:
    """Device for the PANNs SED model — honors the transcribe-lane pin.

    GPU-01: a CPU-lane events job must never steal the RTX from the parakeet
    GPU lane. The device is the calling pool thread's pin (set by
    archive_transcribe._worker_thread_init) when present, else the compute-
    probe default (_detect_device, which ignores Virtual Display Driver
    adapters — never adapter names). The old torch.cuda.is_available() check
    returned True on the virtual display and ignored the pin entirely.
    """
    forced = os.environ.get(DEVICE_ENV, "").strip().lower()
    if forced in ("cuda", "cpu"):
        return forced
    try:
        from services.archive_transcribe import _detect_device, _thread_pin

        pin = _thread_pin()
        if pin is not None:
            return pin[0]
        return _detect_device()[0]
    except Exception:  # standalone import (no archive_transcribe) -> CPU
        return "cpu"


def _legacy_checkpoint_homes() -> list[Path]:
    """Legacy PANNs weight homes (checked in order when the models-folder
    copy is absent): ~/panns_data (historical default) and the heavy-cache
    root <cache>/panns_data (pre-ownership-fix layout)."""
    roots = [Path.home() / "panns_data"]
    try:
        from services.settings import cache_root

        root = cache_root()
        if root is not None:
            roots.append(root / "panns_data")
    except Exception:
        logger.debug("archive_events: swallowed in a best-effort path", exc_info=True)
    return roots


def _checkpoint_path() -> str:
    env = os.environ.get(CHECKPOINT_ENV, "").strip()
    if env:
        return env
    # Model weights live under the AI-models folder (whisper cache root);
    # a checkpoint still in a legacy home is reused instead of re-downloaded
    # (~300 MB) — one clear log line when that happens.
    from services.disk_hygiene import whisper_cache_dir

    name = "Cnn14_DecisionLevelMax_mAP=0.385.pth"
    primary = whisper_cache_dir() / "panns_data" / name
    if primary.is_file():
        return str(primary)
    for legacy in _legacy_checkpoint_homes():
        if (legacy / name).is_file():
            logger.warning(
                "PANNs checkpoint found at legacy %s — reusing it; new "
                "downloads land in the AI-models folder (%s)",
                legacy, primary,
            )
            return str(legacy / name)
    return str(primary)


# --- model ---------------------------------------------------------------

def _ensure_checkpoint() -> str:
    """Checkpoint path, downloading it on first use (Zenodo record 3987831).

    ~300 MB one-time cost per machine; cached next to the model. A failed
    download raises FileNotFoundError with the manual path — the events
    stage is best-effort, so a transcribe job still completes without it."""
    ckpt = _checkpoint_path()
    if Path(ckpt).is_file():
        return ckpt
    url = ("https://zenodo.org/record/3987831/files/"
           "Cnn14_DecisionLevelMax_mAP=0.385.pth")
    logger.warning("PANNs checkpoint missing — downloading %s (%.0f MB) -> %s",
                   url, 300, ckpt)
    part = str(ckpt) + ".part"
    try:
        import shutil
        import urllib.request

        Path(ckpt).parent.mkdir(parents=True, exist_ok=True)
        with http_opener.open_url(url, timeout=60) as resp, open(part, "wb") as f:
            shutil.copyfileobj(resp, f, length=1024 * 256)
        os.replace(part, ckpt)
    except Exception as exc:
        try:
            Path(part).unlink(missing_ok=True)
        except Exception:
            logger.debug("archive_events: swallowed in a best-effort path", exc_info=True)
        raise FileNotFoundError(
            f"PANNs checkpoint download failed: {exc} — place "
            f"Cnn14_DecisionLevelMax_mAP=0.385.pth at {ckpt} "
            "(zenodo record 3987831)"
        )
    logger.info("PANNs checkpoint downloaded to %s", ckpt)
    return ckpt


def _sed_model() -> Any:
    with _sed_lock:
        return _sed_model_unlocked()


def _sed_model_unlocked() -> Any:
    """Lazy singleton SoundEventDetection (heavy imports stay out of module load).

    GPU-01: the singleton is per-device — a CPU-lane job that found the CUDA
    copy from a previous GPU-lane run reloads on CPU (and vice versa), so a
    CPU-pinned events job never runs inference on the RTX parakeet lane is
    using. Reload is cheap (model already on disk); VRAM is the scarce part."""
    global _sed, _sed_device
    want = _effective_device()
    if _sed is not None and _sed_device != want:
        logger.info("PANNs SED lane switch %s -> %s (dropping %s copy)",
                    _sed_device, want, _sed_device)
        _sed = None
        _sed_device = None
    if _sed is None:
        import os as _os

        _os.environ.setdefault("MPLBACKEND", "Agg")  # panns imports matplotlib
        from services.panns_import import import_panns

        SoundEventDetection = import_panns().SoundEventDetection

        ckpt = _ensure_checkpoint()
        from services.archive_transcribe import (
            _parakeet_threads, transcription_cpu_limiter,
        )
        threads = _parakeet_threads()
        try:
            import torch
            torch.set_num_threads(threads)
        except Exception:
            logger.debug("archive_events: swallowed in a best-effort path", exc_info=True)
        t0 = time.monotonic()
        with transcription_cpu_limiter(threads):
            _sed = SoundEventDetection(checkpoint_path=ckpt, device=want)
        _sed_device = want
        logger.info("PANNs SED loaded from %s in %.1fs (device=%s)",
                    ckpt, time.monotonic() - t0, want)
    return _sed


def _release_sed_on_idle() -> None:
    """Drop the SED singleton under real memory pressure, on any lane.

    MEASURED 2026-11-15 (audit D3): this used to drop the singleton on EVERY
    `finally` of a CPU-lane job, so the next job paid a fresh
    `SoundEventDetection` construction — 312.3 MiB of weight reads and 2.5-34.6 s
    of wall (8.6 s for a 9.3 s job with zero events; `worker.log:473` 34.6 s,
    `:2486` 26.9 s). The old rule existed so a CPU lane would not sit on a GPU
    asset, but the asset it actually holds is RAM, not a device: the copy is only
    worth dropping when the box is genuinely short of it.

    So the release is now DEMAND-DRIVEN: `system_pressure.free_vram_mb()` below
    its floor, or the process's RSS/private commit above a declared ceiling,
    drops it; a quiet box keeps it and the next job loads zero bytes. Getting it
    back is one load, so the failure mode of keeping it too long is bounded by
    the same pressure the guard already measures.

    The release applies to EVERY lane. It used to return early unless the
    calling thread was CPU-pinned, which meant the GPU lane — the one whose
    private commit reached 9 900 MB — could never drop its copy. Under the
    commit gate that early return is backwards: the 418 MB measured to
    disappear when the singleton drops is exactly what a lane over its ceiling
    needs to give back.
    """
    global _sed, _sed_device
    with _sed_lock:
        if _sed is None:
            return
        reason = _sed_release_pressure()
        if reason is None:
            return
        try:
            from services.archive_transcribe import _thread_pin

            lane = str(_thread_pin())
        except Exception:
            logger.debug("archive_events: swallowed in a best-effort path", exc_info=True)
            lane = "unknown"
        _sed = None
        _sed_device = None
        # Dropping the reference is not a release on a CUDA lane: the weights
        # and the ORT arena are cached by torch until gc + empty_cache run.
        # MEASURED 2026-11-26: `_sed = None` alone left the commit in place,
        # while gc.collect() + torch.cuda.empty_cache() returned 418.2 MB
        # (4 484.5 -> 4 066.4 private). The commit the ceiling measures only
        # moves after this block.
        try:
            import gc

            gc.collect()
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001 - a release must never fail a job
            logger.debug("archive_events: SED release sweep failed", exc_info=True)
        logger.info("PANNs SED released on idle (lane %s): %s", lane, reason)


# Process RSS above this is the ceiling at which the SED copy stops being free.
# One PANNs model is 312.3 MiB, so a box already this deep only pays more by
# holding it. Env-tunable like the other memory floors.
_SED_RELEASE_RSS_MB = float(os.environ.get("VODRIP_SED_RELEASE_RSS_MB", "12000"))
# Free VRAM below this mirrors `system_pressure`'s own transcription floor.
_SED_RELEASE_VRAM_MB = float(os.environ.get("VODRIP_SED_RELEASE_VRAM_MB", "900"))
# And the number that actually fires: PRIVATE COMMIT. MEASURED 2026-11-26, the
# RSS gate above could never trip in the process it was written for — the
# transcribe child runs at rss ~1 000 MB while its private commit reaches
# 9 900 MB, so `rss >= 12 000` was dead code and the SED copy (418 MB of
# commit, measured drop: 4 484.5 -> 4 066.4) stayed resident through every
# job. Commit is what the ceiling in archive_transcribe.py measures, so the
# release must read the same counter.
_SED_RELEASE_COMMIT_MB = float(
    os.environ.get("VODRIP_SED_RELEASE_COMMIT_MB", "4200")
)


def _sed_release_pressure() -> Optional[str]:
    """Why the SED copy should be dropped right now, or None for "keep it"."""
    try:
        from services import system_pressure as _sp

        free = _sp.free_vram_mb()
        if free is not None and free <= _SED_RELEASE_VRAM_MB:
            return f"free_vram_mb={free:.0f} <= {_SED_RELEASE_VRAM_MB:.0f}"
    except Exception:
        logger.debug("archive_events: pressure probe unavailable", exc_info=True)
    try:
        import psutil

        info = psutil.Process().memory_info()
        rss_mb = info.rss / (1024.0 * 1024.0)
        if rss_mb >= _SED_RELEASE_RSS_MB:
            return f"process rss={rss_mb:.0f} MB >= {_SED_RELEASE_RSS_MB:.0f} MB"
        commit_mb = info.private / (1024.0 * 1024.0)
        if commit_mb >= _SED_RELEASE_COMMIT_MB:
            return (
                f"process private commit={commit_mb:.0f} MB >= "
                f"{_SED_RELEASE_COMMIT_MB:.0f} MB"
            )
    except Exception:
        logger.debug("archive_events: rss probe unavailable", exc_info=True)
    return None


# --- pure detection core (no model — unit-testable) ----------------------

def extract_events(
    framewise_probs: "Any",
    classes: list[str],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    min_sec: float = DEFAULT_MIN_SEC,
    offset_sec: float = 0.0,
) -> list[dict]:
    """Turn a (n_frames, len(classes)) probability matrix into event rows.

    For each class: frames at/above the threshold form runs; runs shorter
    than min_sec are dropped; the row score is the run's max probability.
    Pure numpy — the unit tests feed synthetic matrices."""
    import numpy as np

    probs = np.asarray(framewise_probs, dtype=np.float64)
    if probs.ndim != 2 or probs.shape[1] != len(classes):
        raise ValueError(f"framewise_probs must be (n_frames, {len(classes)})")
    min_frames = max(1, int(round(min_sec / FRAME_SEC)))
    out: list[dict] = []
    for ci, label in enumerate(classes):
        mask = probs[:, ci] >= threshold
        i = 0
        n = len(mask)
        while i < n:
            if not mask[i]:
                i += 1
                continue
            j = i
            while j + 1 < n and mask[j + 1]:
                j += 1
            if j - i + 1 >= min_frames:
                seg = probs[i : j + 1, ci]
                out.append({
                    "start_sec": round(offset_sec + i * FRAME_SEC, 3),
                    "end_sec": round(offset_sec + (j + 1) * FRAME_SEC, 3),
                    "event": label,
                    "score": round(float(seg.max()), 4),
                })
            i = j + 1
    return out


def merge_events(events: Iterable[dict], gap_sec: float = 0.25) -> list[dict]:
    """Merge same-class runs closer than gap_sec (window boundaries can split
    one continuous event); the merged score is the max of the parts."""
    merged: list[dict] = []
    for ev in sorted(events, key=lambda e: (e["event"], e["start_sec"])):
        if merged and (
            merged[-1]["event"] == ev["event"]
            and ev["start_sec"] - merged[-1]["end_sec"] <= gap_sec
        ):
            merged[-1]["end_sec"] = max(merged[-1]["end_sec"], ev["end_sec"])
            merged[-1]["score"] = max(merged[-1]["score"], ev["score"])
        else:
            merged.append(dict(ev))
    return merged


# --- video-level pipeline ------------------------------------------------

def detect_events(
    audio_16k: "Any",
    speech: list[tuple[float, float]],
    classes: Optional[list[str]] = None,
    *,
    progress_cb: Optional[Callable[[float, float], None]] = None,
    shards: Optional[Any] = None,
) -> list[dict]:
    """Score VAD speech regions with the SED model; returns event rows.

    audio_16k: mono 16 kHz float32 samples (decode_audio output). speech:
    [(start_sec, end_sec)] regions — only these are scored. The audio is
    resampled to the model's 32 kHz once, then sliced into fixed windows
    (VODRIP_EVENTS_WINDOW_SEC, default 30 s) per region.

    shards: _ShardedAudio from services.archive_transcribe (bounded-RAM
    path) — when given, audio_16k is ignored and each speech region is
    pulled from the shards and resampled locally, so peak RAM is bounded by
    one region instead of the whole file (2x the file at 32 kHz). Event rows
    keep the same absolute offsets either way."""
    import numpy as np
    import librosa
    from services.archive_transcribe import _parakeet_threads, transcription_cpu_limiter

    if classes is None:
        classes = event_classes(_labels_of(_sed_model()))
    if not classes:
        return []
    sed = _sed_model()
    threshold = _env_float(THRESHOLD_ENV, DEFAULT_THRESHOLD)
    min_sec = _env_float(MIN_SEC_ENV, DEFAULT_MIN_SEC)
    window = max(5.0, _env_float(WINDOW_ENV, DEFAULT_WINDOW_SEC))

    t0 = time.monotonic()
    label_to_ix = {lab: i for i, lab in enumerate(sed.labels)}
    cls_idx = [label_to_ix[c] for c in classes]
    win_samples = int(window * SR_32K)
    events: list[dict] = []
    done_sec = 0.0
    total_speech = sum(e - s for s, e in speech)

    def _score_region(seg: "Any", offset: float) -> None:
        for ws in range(0, len(seg), win_samples):
            chunk = seg[ws : ws + win_samples]
            if len(chunk) < win_samples:  # pad the tail window with zeros
                chunk = np.pad(chunk, (0, win_samples - len(chunk)))
            with _sed_infer_lock, transcription_cpu_limiter(_parakeet_threads()):
                frame = sed.inference(chunk[None, :])  # (1, n_frames, 527)
            frame = np.asarray(frame[0])[:, cls_idx]
            events.extend(extract_events(
                frame, classes, threshold=threshold, min_sec=min_sec,
                offset_sec=offset + ws / SR_32K,
            ))

    if shards is not None:
        for start, end in speech:
            seg = librosa.resample(shards.read(start, end),
                                   orig_sr=SR_16K, target_sr=SR_32K)
            _score_region(seg, start)
            done_sec += end - start
            if progress_cb:
                progress_cb(done_sec, total_speech)
    else:
        audio = librosa.resample(np.asarray(audio_16k, dtype=np.float32),
                                 orig_sr=SR_16K, target_sr=SR_32K)
        logger.info("resampled %d 16k samples -> 32k in %.1fs",
                    len(audio_16k), time.monotonic() - t0)
        for start, end in speech:
            seg = audio[int(start * SR_32K) : int(end * SR_32K)]
            _score_region(seg, start)
            done_sec += end - start
            if progress_cb:
                progress_cb(done_sec, total_speech)
    merged = merge_events(events)
    logger.info("PANNs: %d raw runs -> %d events for %.1fs speech (%.1fs wall)",
                len(events), len(merged), done_sec, time.monotonic() - t0)
    return merged


def _labels_of(sed: Any) -> list[str]:
    return list(getattr(sed, "labels", []) or [])


def detect_events_video(
    platform: str,
    video_id: str,
    *,
    audio: Optional[Any] = None,
    speech: Optional[list[tuple[float, float]]] = None,
    shards: Optional[Any] = None,
    progress_cb: Optional[Callable[[float, float], None]] = None,
) -> dict:
    """Run the events stage for one archived video; replaces old event rows.

    Mirrors transcribe_video: resolve the row, decode, VAD, score, upsert
    (delete-then-insert). Returns a stats dict for job reporting. No-speech
    videos skip without loading the model.

    audio/speech: when given (the transcribe job's events_cb hook passes its
    own decoded audio + VAD regions through), decode and VAD are NOT re-run —
    a 13.5h VOD would otherwise pay ~19 min of duplicated CPU work. The
    standalone kind='events' path leaves them None and decodes itself.

    shards: _ShardedAudio from services.archive_transcribe (bounded-RAM
    path) — when given, audio is None and regions are pulled from the shards,
    so the stage never materializes the full (2x-resampled) file."""
    from services.archive_transcribe import decode_audio, vad_speech_seconds

    rows = archive_db.query(
        "SELECT * FROM videos WHERE platform = ? AND video_id = ?",
        (platform, video_id),
    )
    if not rows:
        raise KeyError(f"no archived video {platform}/{video_id}")
    path = rows[0]["archive_path"]
    t0 = time.monotonic()
    if audio is None and shards is None:
        if not path or not os.path.isfile(path):
            raise FileNotFoundError(f"archive file missing for {platform}/{video_id}: {path}")
        audio = decode_audio(path)
    if shards is not None:
        total_sec = shards.total_sec
        if speech is None:
            from services.archive_transcribe import _vad_speech_seconds_sharded

            speech = _vad_speech_seconds_sharded(shards)
    else:
        total_sec = audio.size / SR_16K
        if speech is None:
            speech = vad_speech_seconds(audio)
    speech_sec = sum(e - s for s, e in speech)
    dead_air_sec = max(0.0, total_sec - speech_sec)
    stats = {
        "platform": platform,
        "video_id": video_id,
        "model": "Cnn14_DecisionLevelMax",
        "device": _effective_device(),
        "total_sec": round(total_sec, 3),
        "speech_sec": round(speech_sec, 3),
        "dead_air_sec": round(dead_air_sec, 3),
        "dead_air_pct": round(dead_air_sec / total_sec * 100.0, 1) if total_sec else 0.0,
    }

    # No-speech skip: same 3 s rule as transcription — report without ever
    # loading the model (which costs ~10 s + VRAM).
    try:
        if speech_sec < 3.0:
            stats.update({"events": 0, "wall_sec": round(time.monotonic() - t0, 3),
                          "speed_x": 0.0, "skipped": "no-speech"})
            return stats

        classes = event_classes(_labels_of(_sed_model()))
        events = detect_events(audio, speech, classes, progress_cb=progress_cb, shards=shards)
        archive_db.delete_audio_events(platform, video_id)  # replace-on-rerun
        archive_db.insert_audio_events(platform, video_id, events)
        wall = time.monotonic() - t0
        stats.update({
            "events": len(events),
            "classes": len(classes),
            "wall_sec": round(wall, 3),
            "speed_x": round(total_sec / wall, 2) if wall > 0 else 0.0,
        })
        logger.info("events %s/%s: %d rows (%.1fs total, %.1f%% dead air skipped)",
                    platform, video_id, len(events), total_sec, stats["dead_air_pct"])
        return stats
    finally:
        _release_sed_on_idle()


# --- module self-check (pure logic — no model load, no GPU) ---------------
#
# `python -m services.archive_events`, NOT at import. The check calls
# `extract_events`, which imports numpy — and a numpy import commits ~620 MB
# of OpenBLAS thread-pool arena in THIS process (measured 2026-11-09 on this
# box: 10 MB -> 632 MB private, 35 MB RSS, i.e. commit charge with no resident
# pages). `archive_transcribe` imports this module at load time, so every
# transcribe child paid that before it had fetched a single byte of audio: the
# child parked on a Cloudflare-blocked Kick fetch held ~1.9 GB of private
# commit while doing no work (owner measurement 2026-11-09, pid 49872). A
# fetch-only pass needs no numpy, so the check moves behind the `__main__`
# guard it was always meant to be.
if __name__ == "__main__":
    _classes = ["Laughter", "Clapping", "Scream"]
    _frames = [[0.9, 0.1, 0.8], [0.9, 0.1, 0.8], [0.9, 0.9, 0.8],
               [0.1, 0.9, 0.8], [0.1, 0.9, 0.1], [0.1, 0.9, 0.1]]
    _ev = extract_events(_frames, _classes, threshold=0.5, min_sec=0.0)
    # Laughter 0.00-0.03 (frames 0-2), Clapping 0.02-0.06 (2-5), Scream 0.00-0.04 (0-3)
    assert [e["event"] for e in _ev] == ["Laughter", "Clapping", "Scream"], _ev
    assert abs(_ev[0]["start_sec"] - 0.0) < 1e-9 and abs(_ev[0]["end_sec"] - 0.03) < 1e-9
    assert _ev[0]["score"] == 0.9 and _ev[1]["score"] == 0.9, "run score = max frame prob"
    assert _ev[2]["score"] == 0.8 and abs(_ev[2]["end_sec"] - 0.04) < 1e-9
    _ev2 = extract_events(_frames, _classes, threshold=0.5, min_sec=0.05)
    assert _ev2 == [], "runs shorter than min_sec must drop (0.03-0.04s < 0.05s)"
    _merged = merge_events([
        {"start_sec": 0.0, "end_sec": 1.0, "event": "Laughter", "score": 0.7},
        {"start_sec": 1.1, "end_sec": 2.0, "event": "Laughter", "score": 0.9},
        {"start_sec": 5.0, "end_sec": 6.0, "event": "Laughter", "score": 0.5},
    ])
    assert len(_merged) == 2 and _merged[0]["end_sec"] == 2.0 and _merged[0]["score"] == 0.9
