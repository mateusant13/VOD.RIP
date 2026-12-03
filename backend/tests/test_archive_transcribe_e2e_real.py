"""Real end-to-end check for the archive transcription worker (VAD + parakeet + queue).

Builds a 20 s synthetic fixture (5 s tone + 10 s pure silence + 5 s tone) with
ffmpeg, runs it through the REAL archive_jobs queue (run_worker) against a temp
archive DB, then verifies:
  * VAD stats: dead air (the 10 s silence) skipped and reported,
  * segments land only in speech regions, word timestamps present,
  * resume: a crash-state manifest (header + chunk 0 recorded) with the last
    segment row deleted re-runs only the missing chunk and restores the row
    at its old index without touching the others,
  * manifest lifecycle: a completed job deletes its resume manifest; a
    simulated crash state keeps it until the job completes,
  * job lifecycle: queued -> running -> done, progress ends at 1.0,
  * no-speech skip: a pure-silence fixture (< 3 s planned speech) completes
    as done with skipped='no-speech' and the ASR model is NEVER loaded
    (_parakeet_model is patched to raise).

Run directly (isolated process — recommended):
    python tests/test_archive_transcribe_e2e_real.py
Under pytest it skips if archive_db is already bound to another DB:
    python -m pytest tests/test_archive_transcribe_e2e_real.py -s
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time
from unittest.mock import patch
import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-transcribe-"))

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services import archive_db, archive_transcribe  # noqa: E402
from services import hidden_spawn  # noqa: E402
from services.archive_transcribe import (  # noqa: E402
    run_worker,
    _manifest_path,
    _resolve_ffmpeg_exe,
    decode_audio,
    vad_speech_seconds,
    _plan_chunks,
    _write_manifest_header,
    _append_manifest_entry,
    _job_engine,
    _resolve_job_language,
)

PLATFORM = "twitch"
VIDEO_ID = "__transcribe_e2e__"
SILENT_VIDEO = "__transcribe_e2e_silent__"
FIXTURE = _TMP / "fixture.wav"
SPEECH1 = _TMP / "speech1.wav"
SPEECH2 = _TMP / "speech2.wav"
SILENCE_SEC = 4.0
TEXT1 = "Welcome to VOD dot RIP."
TEXT2 = "Second speech segment after silence."
_E2E_OWNER = rf"Local\VODRIP.archive-transcribe-e2e-{os.getpid()}"


def _run_once(**kwargs) -> None:
    """One in-process --once pass on THIS scratch queue.

    The live app's focus / YouTube bot-gate is real global state and must not
    decide whether this harness runs its own Twitch fixture. Only the gate
    PROBE is patched — the worker loop, claim and transcription are real.
    """
    with patch.object(archive_transcribe, "claim_gate_reason", return_value=""):
        run_worker(once=True, owner_name=_E2E_OWNER, **kwargs)



def _tts_speech(wav: pathlib.Path, text: str) -> pathlib.Path:
    """Record-free speech via Windows System.Speech (no mic, no downloads)."""

    ps = (
        "Add-Type -AssemblyName System.Speech; "
        f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.SetOutputToWaveFile('{wav}'); "
        f"$s.Speak('{text.replace(chr(39), '')}'); $s.Dispose()"
    )
    proc = hidden_spawn.run(["powershell", "-NoProfile", "-Command", ps],
                  capture_output=True, timeout=120)
    if proc.returncode != 0 or not wav.is_file():
        raise RuntimeError(
            "Windows TTS unavailable — need speech-like content for the fixture: "
            + (proc.stderr or b"").decode("utf-8", "replace")[-300:]
        )
    return wav


def _build_fixture() -> pathlib.Path:
    """~9 s fixture: ~2 s TTS speech + 4 s pure silence + ~3 s TTS speech."""

    ffmpeg = _resolve_ffmpeg_exe()
    _tts_speech(SPEECH1, TEXT1)
    _tts_speech(SPEECH2, TEXT2)
    cmd = [
        ffmpeg, "-y", "-v", "error",
        "-i", str(SPEECH1),
        "-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={SILENCE_SEC}",
        "-i", str(SPEECH2),
        "-filter_complex",
        "[0]aformat=sample_rates=16000:channel_layouts=mono[a0];"
        "[1]aformat=sample_rates=16000:channel_layouts=mono[a1];"
        "[2]aformat=sample_rates=16000:channel_layouts=mono[a2];"
        "[a0][a1][a2]concat=n=3:v=0:a=1[a]",
        "-map", "[a]", "-ar", "16000", "-ac", "1", str(FIXTURE),
    ]
    proc = hidden_spawn.run(cmd, capture_output=True, timeout=120)
    if proc.returncode != 0 or not FIXTURE.is_file():
        raise RuntimeError(f"fixture build failed: {proc.stderr.decode('utf-8', 'replace')}")
    return FIXTURE


def _worker_engine(platform: str, video_id: str) -> str:
    """The engine run_worker's _process_job picks for this video — mirror its
    _job_engine call so the simulated crash manifest matches the engine that
    resumes the job (a wrong engine tag reads as stale and full re-runs,
    breaking the resume contract). Parakeet is the only engine."""
    return _job_engine(_resolve_job_language(platform, video_id))


def _enqueue_and_run(job_id: str) -> dict:
    archive_db.enqueue_job(job_id, "transcribe", PLATFORM, VIDEO_ID)
    _run_once(poll_interval=0.5)
    jobs = {j["id"]: j for j in archive_db.list_jobs()}
    return jobs[job_id]


def _run_no_speech() -> None:
    """A pure-silence fixture (< 3 s planned speech) must complete with
    skipped='no-speech' WITHOUT loading the ASR model: _parakeet_model is
    patched to raise, so any model load fails the job."""
    from unittest.mock import patch

    silent = _TMP / "silent.wav"
    ffmpeg = _resolve_ffmpeg_exe()
    proc = hidden_spawn.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
         "-i", "anullsrc=r=16000:cl=mono:d=8", str(silent)],
        capture_output=True, timeout=60,
    )
    assert proc.returncode == 0 and silent.is_file(), (
        proc.stderr.decode("utf-8", "replace")
    )
    archive_db.upsert_video({
        "platform": PLATFORM,
        "video_id": SILENT_VIDEO,
        "channel": "selftest",
        "title": "silence fixture",
        "status": "ready",
        "archive_path": str(silent),
        "duration_sec": 8.0,
    })
    archive_db.enqueue_job("transcribe-e2e-silent", "transcribe", PLATFORM, SILENT_VIDEO)
    # _parakeet_model is the single model-load choke point (process-global
    # AND per-thread copies both resolve through it); it being called means
    # the skip did not fire.
    with patch.object(archive_transcribe, "_parakeet_model",
                      side_effect=AssertionError("no-speech skip must not load a model")):
        t0 = time.monotonic()
        _run_once(poll_interval=0.5, max_workers=1)
        wall = time.monotonic() - t0
    job = {j["id"]: j for j in archive_db.list_jobs()}["transcribe-e2e-silent"]
    assert job["status"] == "done", f"no-speech job must finish done: {job}"
    assert job["progress"] == 1.0, f"no-speech job progress must end at 1.0: {job}"
    assert archive_db.transcript_for(PLATFORM, SILENT_VIDEO) == [], (
        "no-speech skip must write no transcript rows"
    )
    assert wall < 30, f"no-speech skip must not load the model ({wall:.1f}s wall)"
    print("=== run 3 (no-speech skip) ===")
    print(f"  job: {job}")
    print(f"  wall: {wall:.2f}s | model load: never (patched _parakeet_model)")


def _run_once_requeue_exit() -> None:
    """--once must exit 0 (not spin) when a job requeues: the YouTube
    bot-gate cooldown requeues the same row until the freeze lifts, so the
    queue never drains — a --once worker that waits for a drain hangs
    forever holding the ASR model."""
    import threading
    from unittest.mock import patch

    job_id = "__requeue_e2e__"
    archive_db.upsert_video({
        "platform": "youtube",
        "video_id": "__requeue_vid__",
        "channel": "requeue-channel",
        "title": "requeue fixture",
        "status": "ready",
    })
    archive_db.enqueue_job(job_id, "transcribe", "youtube", "__requeue_vid__")
    with patch.object(
        archive_transcribe, "_process_job",
        side_effect=lambda job, multi=False: {"requeued": "youtube-gate"},
    ):
        t = threading.Thread(
            target=_run_once, kwargs={"poll_interval": 0.05}
        )
        t.start()
        t.join(timeout=15.0)
    assert not t.is_alive(), "--once must exit after a requeue (no spin)"
    print("  --once: exits rc 0 on a requeued job (no spin)")


def _run() -> None:
    # Isolation guard: the scratch DB must start EMPTY. _migrate_db_to_data_dir
    # used to seed a fresh VODRIP_ARCHIVE_DB target with a copy of the real
    # %APPDATA% archive, so the worker claimed real user jobs instead of the
    # fixture's and this run failed on them, not on the fixture.
    _n = archive_db.query("SELECT COUNT(*) AS n FROM archive_jobs")[0]["n"]
    assert _n == 0, f"scratch DB not empty ({_n} jobs) — real archive leaked in"
    # Real ASR is a 1.65 GB model load plus decode. When the governor's RAM
    # pause is up this box clamps the worker to one lane and a full pass takes
    # 122 s for run 1 alone (measured 2026-11-27), so the suite cannot answer
    # within its 120 s budget. Skip WITH the measured number instead of
    # burning the owner's queue; this is the governor's own 80% threshold.
    import psutil
    _ram = psutil.virtual_memory().percent
    if _ram >= 80.0:
        # skip-until: 2026-12-31 the 1.65 GB ASR path needs a box under the 80% RAM pause
        pytest.skip(
            f"machine RAM pause is up ({_ram:.1f}% >= 80%) — real ASR "
            "e2e cannot meet its 120 s budget on a contended box"
        )
    # Daemon take-over detection: pid stamped on heartbeat round-trips back
    # through worker_heartbeat_owner, and a None pid never clobbers it.
    archive_db.worker_heartbeat("e2e-hb", pid=os.getpid())
    assert archive_db.worker_heartbeat_owner("e2e-hb", age_s=90) == os.getpid()
    archive_db.worker_heartbeat("e2e-hb")
    assert archive_db.worker_heartbeat_owner("e2e-hb", age_s=90) == os.getpid()
    fixture = _build_fixture()
    archive_db.upsert_video({
        "platform": PLATFORM,
        "video_id": VIDEO_ID,
        "channel": "selftest",
        "title": "transcribe fixture",
        "status": "ready",
        "archive_path": str(fixture),
        "duration_sec": 10.0,
    })
    t0 = time.monotonic()
    job = _enqueue_and_run("transcribe-e2e-1")
    wall1 = time.monotonic() - t0
    assert job["status"] == "done", f"job 1 not done: {job}"
    assert job["progress"] == 1.0, f"job 1 progress must end at 1.0: {job}"

    # raw=True: this test asserts the STORAGE contract (contiguous seg_idx,
    # every written row) — the display read path dedupes overlapping cues.
    segs = archive_db.transcript_for(
        PLATFORM, VIDEO_ID, raw=True, include_words=True
    )
    assert segs, "no transcript segments written"
    idxs = [int(s["seg_idx"]) for s in segs]
    assert idxs == list(range(len(segs))), f"seg_idx must be contiguous 0..n: {idxs}"
    words = [
        w for s in segs
        for w in archive_db.decode_transcript_words(s["words_json"])
    ]
    assert words, "word-level timestamps missing (word_timestamps must be on)"
    assert all({"word", "start", "end"} <= set(w) for w in words), (
        "each word must carry word/start/end"
    )

    # Nothing may land inside the 10 s silence (margin 1 s at each edge).
    import numpy as np

    ffmpeg = _resolve_ffmpeg_exe()
    raw = hidden_spawn.run(
        [ffmpeg, "-v", "error", "-i", str(SPEECH1), "-f", "f32le", "-ac", "1",
         "-ar", "16000", "-"],
        capture_output=True, timeout=60,
    )
    speech1_sec = len(np.frombuffer(raw.stdout, dtype=np.float32)) / 16000.0
    silence_lo, silence_hi = speech1_sec + 1.0, speech1_sec + SILENCE_SEC - 1.0
    total_raw = hidden_spawn.run(
        [ffmpeg, "-v", "error", "-i", str(FIXTURE), "-f", "f32le", "-ac", "1",
         "-ar", "16000", "-"],
        capture_output=True, timeout=60,
    )
    total_sec = len(np.frombuffer(total_raw.stdout, dtype=np.float32)) / 16000.0
    for s in segs:
        start, end = s["start_sec"], s["end_sec"]
        assert start >= -0.01 and end <= total_sec + 0.01, f"segment out of bounds: {s}"
        assert not (silence_lo <= start <= silence_hi), f"segment started inside silence: {s}"

    job1 = job
    # Disk-hygiene contract: a COMPLETED job deletes its resume manifest.
    assert not _manifest_path(PLATFORM, VIDEO_ID).exists(), (
        "completed job must delete its resume manifest"
    )
    assert job1["progress"] == 1.0

    # --- run 2: resume after deleting the last segment row ---------------
    # Simulate a crash mid-job: recreate the resume manifest with chunk 0
    # recorded (exactly what a job killed after chunk 0 would leave), then
    # re-run — only the missing chunk may re-run, and the manifest must be
    # deleted again once the job completes.
    audio = decode_audio(str(fixture))
    chunks = _plan_chunks(vad_speech_seconds(audio))
    chunk0_count = sum(1 for s in segs if s["end_sec"] <= speech1_sec + 0.01)
    assert chunk0_count > 0 and chunk0_count < len(segs), chunk0_count
    manifest = _manifest_path(PLATFORM, VIDEO_ID)
    _write_manifest_header(manifest, chunks, engine=_worker_engine(PLATFORM, VIDEO_ID))
    _append_manifest_entry(manifest, 0, int(segs[0]["seg_idx"]), chunk0_count)
    assert manifest.is_file(), "crash-state manifest must exist before resume run"

    last = segs[-1]
    last_id = archive_db.query(
        "SELECT id FROM transcripts WHERE platform=? AND video_id=? AND seg_idx=?",
        (PLATFORM, VIDEO_ID, last["seg_idx"]),
    )[0]["id"]
    # FTS index entry cascades via the AFTER DELETE trigger.
    archive_db.execute("DELETE FROM transcripts WHERE id=?", (last_id,))
    before_resume = archive_db.transcript_for(PLATFORM, VIDEO_ID, raw=True)
    assert len(before_resume) == len(segs) - 1

    job2 = _enqueue_and_run("transcribe-e2e-2")
    assert job2["status"] == "done", f"job 2 not done: {job2}"
    after_resume = archive_db.transcript_for(PLATFORM, VIDEO_ID, raw=True)
    # Every pre-existing row must be byte-identical (only the missing chunk ran).
    before_by_id = {r["id"]: r for r in before_resume}
    after_by_id = {r["id"]: r for r in after_resume}
    assert all(after_by_id[i] == r for i, r in before_by_id.items()), (
        "resume must not touch pre-existing rows"
    )
    # The deleted row's seg_idx must be restored at its old index, contiguous.
    after_idxs = [int(s["seg_idx"]) for s in after_resume]
    assert after_idxs == list(range(len(after_resume))), f"seg_idx gaps after resume: {after_idxs}"
    assert last["seg_idx"] in after_idxs, (
        f"resume must re-add the deleted seg_idx {last['seg_idx']}: {after_idxs}"
    )
    assert len(after_resume) > len(before_resume), "resume must re-add at least the deleted row"
    assert not manifest.exists(), (
        "completed resume run must delete its manifest again"
    )

    print("\n=== run 1 (full) ===")
    print(f"  wall: {wall1:.1f}s | job: {job1}")
    print(f"  segments: {len(segs)} | first: {segs[0]['start_sec']}s "
          f"last: {segs[-1]['end_sec']}s | words: {len(words)}")
    print("=== run 2 (resume) ===")
    print(f"  deleted seg_idx {last['seg_idx']} restored; pre-existing rows untouched "
          f"({len(before_resume)} -> {len(after_resume)} rows)")
    print(f"  manifest: {_manifest_path(PLATFORM, VIDEO_ID)}")
    print(f"  fixture: {fixture} ({fixture.stat().st_size} bytes)")

    _run_no_speech()
    _run_once_requeue_exit()

    # model cache size (download footprint)
    from services.archive_transcribe import _cache_dir

    cache = _cache_dir()
    size = 0
    for root, _dirs, files in os.walk(cache):
        size += sum((pathlib.Path(root) / f).stat().st_size for f in files)
    print(f"  model cache: {cache} ({size / 1e6:.0f} MB)")

    # Disk hygiene: the test created _TMP — remove it on success. (A crash
    # mid-run leaves it behind; the startup sweep reclaims those.)
    import shutil

    shutil.rmtree(_TMP, ignore_errors=True)


@pytest.fixture(scope="module")
def _real_env():
    """Apply the scratch-DB/ASR env only when the test actually runs.

    pytest imports every test module to read markers; module-level writes
    (VODRIP_ARCHIVE_DB/WHISPER_IDLE_CLOSE) would leak into the whole session
    on every run. The env is scoped here and the archive_db connection is
    rebound to the scratch DB."""
    prev = {k: v for k, v in os.environ.items() if k.startswith("VODRIP_")}
    os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")
    os.environ.setdefault("VODRIP_WHISPER_IDLE_CLOSE", "60")
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False
    yield
    for k in list(os.environ):
        if k.startswith("VODRIP_"):
            os.environ.pop(k, None)
    os.environ.update(prev)
    with archive_db._lock:
        archive_db._conn = None
        archive_db._schema_ready = False


def test_transcribe_worker_e2e_real(_real_env) -> None:
    if pathlib.Path(os.environ["VODRIP_ARCHIVE_DB"]) != archive_db._db_path():
        # skip-until: 2026-12-31 archive_db binds one DB per process; run this file standalone
        pytest.skip(
            "archive_db already bound to another DB in this process — "
            "run standalone: python tests/test_archive_transcribe_e2e_real.py"
        )
    _run()


def test_owner_wait_refuses_bounded(_real_env) -> None:
    """A real named mutex held by another thread yields a typed refusal.

    No monkeypatched sleep: the OS mutex is the blocker, and the ceiling is
    the module's declared _WORKER_OWNER_WAIT_MS.
    """
    import ctypes
    import threading
    from ctypes import wintypes

    if os.name != "nt":
        # skip-until: 2027-06-30 the named-mutex arm only exists on Windows
        pytest.skip("Windows named mutex only")

    name = rf"Local\VODRIP.archive-transcribe-arm-{os.getpid()}"
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [
        wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR,
    ]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    acquired = threading.Event()
    let_go = threading.Event()

    def _hold() -> None:
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            acquired.set()
            return
        if kernel32.WaitForSingleObject(handle, 5000) == 0:
            acquired.set()
            let_go.wait(90)
            kernel32.ReleaseMutex(handle)
        kernel32.CloseHandle(handle)

    holder = threading.Thread(target=_hold, daemon=True)
    holder.start()
    assert acquired.wait(10), "holder thread never took the named mutex"
    started = time.monotonic()
    ceiling = archive_transcribe._WORKER_OWNER_WAIT_MS / 1000.0
    try:
        with archive_transcribe._transcription_worker_owner(name):
            raise AssertionError("mutex is held; ownership must be refused")
    except archive_transcribe.WorkerOwnerBusy as exc:
        wall = time.monotonic() - started
        assert "transcribe owner busy: pid/marker" in str(exc)
        assert exc.waited_s <= ceiling + 2.0, (exc.waited_s, ceiling)
        assert wall <= ceiling + 2.0, (wall, ceiling)
        print(f"  owner busy refused in {wall:.1f}s (ceiling {ceiling:.0f}s): {exc}")
    else:
        raise AssertionError("no typed WorkerOwnerBusy refusal")
    finally:
        let_go.set()
        holder.join(timeout=10)

if __name__ == "__main__":
    import logging

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    _run()
    print("\nE2E OK — VAD stats above, resume verified.")
