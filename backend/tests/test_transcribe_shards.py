"""Bounded-RAM sharded transcription check (decode-once, shards on disk).

Builds a ~18 s synthetic fixture (4.5 s silence + TTS speech + 3 s silence +
TTS speech) whose speech straddles the 5 s shard boundaries, then runs the
SAME audio through BOTH decode paths of transcribe_video:

  * sharded (VODRIP_TRANSCRIBE_SHARD_SEC=5, VODRIP_TRANSCRIBE_SHARD_MIN_SEC=5):
    PCM spilled to 5 s disk shards, VAD per shard with overlap + cross-shard
    merge, the ASR engine fed from concatenated clip shards, events hook
    handed the shards instead of a full array;
  * non-sharded (VODRIP_TRANSCRIBE_SHARD_MIN_SEC=3600): the legacy full-array
    path.

Asserts:
  (a) bounded RAM — shard files are fixed-duration (each <= 5 s * 16k * 2 B,
      only the tail may be short) and the decode iterator yields one array
      per shard;
  (b) joined transcript TEXT is identical on both paths (ASR output must
      not depend on the decode strategy);
  (c) cleanup — no vodrip-shards-* temp dir survives the job, on the success
      AND the failure path; the events stage scores shard-fed regions with
      the same absolute rows as the full-array path.

Run standalone (recommended — isolated process):
    python tests/test_transcribe_shards.py
Under pytest (skips when archive_db is bound to another DB):
    python -m pytest tests/test_transcribe_shards.py -s
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import pytest
import sys
import tempfile

# Scope the temp namespace: _shard_dirs() scans gettempdir() by name and the
# transcribe subprocesses mkdtemp('vodrip-shards-') there too. The OS temp is
# SHARED with any live archive worker (real VOD sharding) — a foreign
# vodrip-shards-* dir made the leak-check flaky. Pointing TMP/TEMP (inherited
# by the subprocesses) + tempfile.tempdir at a private dir makes all four
# leak checks hermetic. (pytest's tmp_* land here too — harmless.)
_SCOPE = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-shardtest-scope-"))
# Tell the suite's reaper WHO owns this dir. Without the marker it is kept for
# the whole 6 h staleness floor after the session dies (measured 2026-11-08:
# 14 such dirs / 195.7 MB on G:/Temp), and a killed session never reaps itself.
(_SCOPE / ".owner").write_text(str(os.getpid()), encoding="ascii")
os.environ["TMP"] = os.environ["TEMP"] = str(_SCOPE)
tempfile.tempdir = os.environ["TMP"]
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-shardtest-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")
os.environ.setdefault("VODRIP_WHISPER_IDLE_CLOSE", "60")
# Events are default-on now; this test exercises sharding, not the PANNs
# stage (the fake-SED comparisons at the bottom pin the shard-fed path).
os.environ["VODRIP_EVENTS_ENABLED"] = "0"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services import archive_db, archive_transcribe  # noqa: E402
from services import hidden_spawn  # noqa: E402
from services.archive_transcribe import (  # noqa: E402
    SAMPLE_RATE,
    _ShardedAudio,
    _decode_to_shards,
    _resolve_ffmpeg_exe,
    _should_shard,
    transcribe_video,
)

PLATFORM = "twitch"
SHARD_SEC = 5.0
SPEECH1 = _TMP / "speech1.wav"
SPEECH2 = _TMP / "speech2.wav"
FIXTURE = _TMP / "fixture.wav"
TEXT1 = "Welcome to the VOD dot RIP archive system, this is a test."
TEXT2 = "Second speech segment spoken after ten seconds of silence."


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
    """~18 s fixture: 4.5 s silence + speech1 + 3 s silence + speech2.

    With SHARD_SEC=5 the shard boundaries land at 5/10/15 s — inside speech1
    (~4.5-9 s) and speech2 (~12-17 s) — so the cross-shard VAD merge and the
    sharded whisper feed are exercised, not just the happy path."""
    ffmpeg = _resolve_ffmpeg_exe()
    _tts_speech(SPEECH1, TEXT1)
    _tts_speech(SPEECH2, TEXT2)
    cmd = [
        ffmpeg, "-y", "-v", "error",
        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=4.5",
        "-i", str(SPEECH1),
        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=3",
        "-i", str(SPEECH2),
        "-filter_complex",
        "[0]aformat=sample_rates=16000:channel_layouts=mono[a0];"
        "[1]aformat=sample_rates=16000:channel_layouts=mono[a1];"
        "[2]aformat=sample_rates=16000:channel_layouts=mono[a2];"
        "[3]aformat=sample_rates=16000:channel_layouts=mono[a3];"
        "[a0][a1][a2][a3]concat=n=4:v=0:a=1[a]",
        "-map", "[a]", "-ar", "16000", "-ac", "1", str(FIXTURE),
    ]
    proc = hidden_spawn.run(cmd, capture_output=True, timeout=120)
    if proc.returncode != 0 or not FIXTURE.is_file():
        raise RuntimeError(f"fixture build failed: {proc.stderr.decode('utf-8', 'replace')}")
    return FIXTURE


def _shard_dirs() -> set:
    return {p for p in os.listdir(tempfile.gettempdir()) if p.startswith("vodrip-shards-")}


def _transcribe(video_id: str) -> dict:
    archive_db.upsert_video({
        "platform": PLATFORM,
        "video_id": video_id,
        "channel": "selftest",
        "title": "shards fixture",
        "status": "ready",
        "archive_path": str(FIXTURE),
        "duration_sec": 18.0,
    })
    return transcribe_video(PLATFORM, video_id)


def _run() -> dict:
    """Run both decode paths and return the measured partition facts.

    The caller states the claims (see test_transcribe_shards); this helper only
    measures, so a green arm is a property of the data and not of a print.
    """
    # Suite-order robustness: a stale probe cache (a transient nvidia-smi
    # failure earlier in this process, or a hermetic test that patched the
    # gates) must not fail the REAL routing below — re-probe fresh.
    archive_transcribe._parakeet_ok = None
    archive_transcribe._parakeet_cuda_ok = None
    fixture = _build_fixture()
    full_shard_bytes = int(SHARD_SEC * SAMPLE_RATE) * 2  # int16 on disk

    # --- (a) decode iterator + shard file contract -------------------------
    check_dir = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-shardcheck-"))
    try:
        # POPULATION, measured by the other decode path (f32le full array): the
        # shard partition below is only a claim against an independent count.
        import numpy as np

        full = archive_transcribe.decode_audio(str(fixture))
        population = int(full.size)
        shards = list(_decode_to_shards(str(fixture), shard_sec=SHARD_SEC, out_dir=str(check_dir)))
        files = sorted(check_dir.glob("shard_*.i16"))
        assert len(shards) >= 2, f"fixture must span >= 2 shards: {len(shards)}"
        assert len(files) == len(shards), "one file per yielded shard"
        for i, ((start, arr), fpath) in enumerate(zip(shards, files)):
            assert start == i * SHARD_SEC, (i, start)
            assert arr.size * 2 == fpath.stat().st_size, "file and array must agree"
            assert arr.size <= int(SHARD_SEC * SAMPLE_RATE), (
                "per-shard array must be bounded by the fixed shard duration"
            )
            assert fpath.stat().st_size <= full_shard_bytes, f"shard too long: {fpath}"
        # fixed duration: every shard but the tail is exactly one shard long
        assert all(f.stat().st_size == full_shard_bytes for f in files[:-1]), (
            "non-tail shards must be exactly fixed-duration"
        )
        assert files[-1].stat().st_size <= full_shard_bytes

        # PARTITION PROPERTY: the shards must tile the whole stream exactly
        # once — no gap (a sample never yielded) and no overlap (a sample
        # yielded twice). Each start is checked against the running sample
        # cursor, so a shard that begins early or late is named.
        starts = [start for start, _ in shards]
        assert starts == [i * SHARD_SEC for i in range(len(shards))], (
            f"shard starts are not the fixed grid: {starts}"
        )
        cursor = 0
        for i, (_, arr) in enumerate(shards):
            want = i * int(SHARD_SEC * SAMPLE_RATE)
            assert cursor == want, (
                f"shard {i} starts at sample {cursor}, expected {want}: the "
                f"previous shard {'overlapped' if cursor > want else 'left a gap in'} "
                f"the stream"
            )
            assert arr.size > 0, f"shard {i} yielded an empty array"
            cursor += int(arr.size)
        assert cursor == population, (
            f"the shard partition covers {cursor} of {population} samples "
            f"({population - cursor} unaccounted) — a decode gap is silent "
            f"audio loss"
        )
        # ...and the concatenation IS the waveform the full-array path decodes,
        # so "covers every sample" means the right samples in the right order.
        joined = np.concatenate([arr for _, arr in shards])
        assert np.array_equal(joined, full), (
            "the shard partition reorders or rewrites the stream: "
            f"max |diff| = {float(np.abs(joined - full).max())}"
        )
        partition = {
            "population": population,
            "shard_sizes": [int(arr.size) for _, arr in shards],
            "starts": starts,
            "covered": cursor,
        }
    finally:
        shutil.rmtree(check_dir, ignore_errors=True)

    before = _shard_dirs()

    # --- (b) sharded transcribe -------------------------------------------
    os.environ["VODRIP_TRANSCRIBE_SHARD_SEC"] = "5"
    os.environ["VODRIP_TRANSCRIBE_SHARD_MIN_SEC"] = "5"
    assert _should_shard(str(fixture)) is True, "17 s fixture must take the sharded path"
    from unittest.mock import patch

    # The sharded run must VAD the decode pass's own buffers: the disk re-read
    # (_vad_speech_seconds_sharded) is gone from this path.
    with patch.object(
        archive_transcribe,
        "_vad_speech_seconds_sharded",
        side_effect=AssertionError("sharded transcribe must not re-read shard files for VAD"),
    ):
        stats_a = _transcribe("__shards_a__")
    rows_a = archive_db.transcript_for(
        PLATFORM, "__shards_a__", include_words=True
    )
    text_a = " ".join(r["text"] for r in rows_a)
    assert rows_a, "sharded run must produce segments"
    assert stats_a["total_sec"] > SHARD_SEC, f"fixture duration missing: {stats_a}"
    idxs = [int(r["seg_idx"]) for r in rows_a]
    assert idxs == list(range(len(rows_a))), f"seg_idx must stay contiguous: {idxs}"
    words = [w for r in rows_a for w in archive_db.decode_transcript_words(r["words_json"])]
    assert words and all({"word", "start", "end"} <= set(w) for w in words), (
        "word timestamps must survive the sharded path"
    )
    assert _shard_dirs() == before, "sharded job must clean up its shard dir"

    # --- (c) non-sharded transcribe — same audio, same text ----------------
    os.environ["VODRIP_TRANSCRIBE_SHARD_MIN_SEC"] = "3600"
    assert _should_shard(str(fixture)) is False, "same fixture must stay on the full-array path"
    stats_b = _transcribe("__shards_b__")
    rows_b = archive_db.transcript_for(PLATFORM, "__shards_b__")
    text_b = " ".join(r["text"] for r in rows_b)
    assert text_a == text_b, (
        "sharded and non-sharded transcripts must match\n"
        f"  sharded:    {text_a!r}\n"
        f"  non-sharded: {text_b!r}"
    )
    assert _shard_dirs() == before, "no shard dir may leak"

    # --- (d) events stage: shard-fed regions == full-array rows -------------
    from services import archive_events as ev

    class _FakeSed:
        labels = ["Laughter", "Clapping"]

        def inference(self, batch):  # every window is one long Laughter run
            import numpy as np

            n_frames = batch.shape[-1] // 320  # 10 ms SED hop @ 32 kHz
            out = np.zeros((batch.shape[0], n_frames, len(self.labels)), dtype=np.float32)
            out[:, :, 0] = 0.9
            return out

    ev_dir = pathlib.Path(tempfile.mkdtemp(prefix="vodrip-shardcheck-"))
    try:
        list(_decode_to_shards(str(fixture), shard_sec=SHARD_SEC, out_dir=str(ev_dir)))
        shards_obj = _ShardedAudio(sorted(ev_dir.glob("shard_*.i16")), SHARD_SEC)
        with patch.object(ev, "_sed_model", return_value=_FakeSed()):
            audio16 = archive_transcribe.decode_audio(str(fixture))
            speech = archive_transcribe.vad_speech_seconds(audio16)
            full_events = ev.detect_events(audio16, speech, ["Laughter"])
            shard_events = ev.detect_events(None, speech, ["Laughter"], shards=shards_obj)
        assert full_events and shard_events, "fake SED must produce events"
        assert [e["event"] for e in shard_events] == [e["event"] for e in full_events], (
            "shard-fed events must carry the same labels"
        )
        for se, fe in zip(shard_events, full_events):
            assert abs(se["start_sec"] - fe["start_sec"]) <= 0.06, (se, fe)
            assert abs(se["end_sec"] - fe["end_sec"]) <= 0.06, (se, fe)
        assert all(e["start_sec"] >= speech[0][0] for e in shard_events), (
            "shard-fed events must carry absolute offsets"
        )
    finally:
        shutil.rmtree(ev_dir, ignore_errors=True)
    assert _shard_dirs() == before, "events shard decode must clean up"

    # --- (e) failure path still cleans up -----------------------------------
    os.environ["VODRIP_TRANSCRIBE_SHARD_MIN_SEC"] = "5"
    with patch.object(archive_db, "insert_transcript", side_effect=RuntimeError("boom")):
        try:
            _transcribe("__shards_fail__")
        except RuntimeError:
            pass
        else:
            raise AssertionError("failing insert must abort the sharded job")
    assert _shard_dirs() == before, "failed sharded job must clean up its shard dir"

    print("=== sharded vs non-sharded transcription ===")
    print(f"  fixture: {fixture} ({fixture.stat().st_size} bytes, {stats_a['total_sec']:.1f}s)")
    print(f"  shards: {len(files)} x {SHARD_SEC}s (<= {full_shard_bytes} B each)")
    print(f"  sharded text:   {text_a!r}")
    print(f"  non-sharded:    {text_b!r}")
    print(f"  events: full={len(full_events)} shard-fed={len(shard_events)} (abs offsets)")
    print("  cleanup: success + failure paths verified (no vodrip-shards-* left)")

    shutil.rmtree(_TMP, ignore_errors=True)
    return {
        "partition": partition,
        "shard_count": len(files),
        "sharded_text": text_a,
        "full_text": text_b,
        "events": (len(full_events), len(shard_events)),
        "total_sec": stats_a["total_sec"],
    }


@pytest.mark.real  # real whisper inference (~50-90s/core) — opt-in
def test_transcribe_shards() -> None:
    if pathlib.Path(os.environ["VODRIP_ARCHIVE_DB"]) != archive_db._db_path():
        import pytest

        # skip-until: 2026-12-15 needs a standalone pytest process (archive_db binds one DB per process)
        pytest.skip(
            "archive_db already bound to another DB in this process — "
            "run standalone: python tests/test_transcribe_shards.py"
        )
    facts = _run()

    # The arm's OWN claim, restated on the returned measurement: the shard
    # partition covers the fixture's samples exactly once and reproduces the
    # waveform the other decode path produces.
    partition = facts["partition"]
    assert facts["shard_count"] >= 2, f"fixture did not span shards: {facts}"
    assert partition["covered"] == partition["population"] > 0, partition
    assert sum(partition["shard_sizes"]) == partition["population"], partition
    assert all(size > 0 for size in partition["shard_sizes"]), partition
    # No overlap follows from the grid + exact total: a duplicated sample would
    # have to be paid for by a missing one (the sizes sum to the population)
    # and every shard starts on its own grid slot.
    limit = int(SHARD_SEC * SAMPLE_RATE)
    assert all(size <= limit for size in partition["shard_sizes"]), partition
    assert partition["starts"] == [i * SHARD_SEC for i in range(facts["shard_count"])], partition
    assert facts["sharded_text"] == facts["full_text"], (
        "the decode strategies disagree on the transcript\n"
        f"  sharded:     {facts['sharded_text']!r}\n"
        f"  non-sharded: {facts['full_text']!r}"
    )


def test_cpu_limiter_is_thread_reentrant(monkeypatch):
    """The sharded decode holds a slot for its whole life and the VAD stage
    runs inside that window on the same thread.

    A nested acquisition must not wait for a budget the caller itself is
    occupying — measured 2026-11-12: a busy box clamped the cap to 4, the
    decode held 1, VAD asked for 4 and `_load_vad` parked for 180 s."""
    import threading

    monkeypatch.setattr(archive_transcribe, "_cpu_thread_budget", lambda: 2)
    done = threading.Event()

    def _nested() -> None:
        with archive_transcribe.transcription_cpu_limiter(1):
            with archive_transcribe.transcription_cpu_limiter(2):  # 1 + 2 > 2
                done.set()

    worker = threading.Thread(target=_nested, daemon=True)
    worker.start()
    worker.join(5.0)
    assert done.is_set(), "a nested transcription_cpu_limiter deadlocked on its own slot"


def _fake_vad(audio):
    """Deterministic stand-in for Silero: 20 ms frames, amp > 0.25 = speech.

    Any difference in the WINDOW a consumer builds (its offset, length or
    contents) changes these regions, so the equality below is a real check of
    the shard-window arithmetic, not of the model."""
    import numpy as np

    frame = int(0.02 * SAMPLE_RATE)
    n = len(audio) // frame
    if n == 0:
        return []
    mag = np.abs(np.asarray(audio[: n * frame], dtype=np.float32)).reshape(n, frame).max(axis=1)
    out: list[tuple[float, float]] = []
    start = None
    for i, m in enumerate(mag):
        if m > 0.25 and start is None:
            start = i
        elif m <= 0.25 and start is not None:
            out.append((start * 0.02, i * 0.02))
            start = None
    if start is not None:
        out.append((start * 0.02, n * 0.02))
    return out


def _legacy_sharded_regions(sharded_audio):
    """The sharded VAD contract, verbatim as the pre-streaming loop ran it.

    Kept in the test as the SPEC both implementations must reproduce: zone i
    VAD'd on [i*S - overlap, (i+1)*S + overlap), regions touching the zone
    kept with ABSOLUTE offsets, merged at gap <= 0.5 s."""
    regions = []
    for i in range(len(sharded_audio.files)):
        zone_lo = i * sharded_audio.shard_sec
        zone_hi = min(sharded_audio.total_sec, (i + 1) * sharded_audio.shard_sec)
        lo = max(0.0, zone_lo - archive_transcribe._VAD_OVERLAP_SEC)
        hi = min(
            sharded_audio.total_sec,
            (i + 1) * sharded_audio.shard_sec + archive_transcribe._VAD_OVERLAP_SEC,
        )
        if hi <= lo:
            continue
        for local_s, local_e in archive_transcribe.vad_speech_seconds(sharded_audio.read(lo, hi)):
            s, e = lo + local_s, lo + local_e
            if e > zone_lo and s < zone_hi:
                regions.append((s, e))
    return archive_transcribe._merge_speech_regions(regions)


@pytest.mark.parametrize("shard_sec", [1.0, 2.0, 4.0, 5.0])
def test_shard_vad_stream_matches_disk_reads(tmp_path, monkeypatch, shard_sec):
    """_ShardVadStream (decode buffers) == _vad_speech_seconds_sharded (files).

    Regions must be identical zone for zone: same overlap warm-up, same
    zone-touching filter, same ABSOLUTE offsets, same 0.5 s merge — including
    a short trailing shard, speech straddling shard boundaries, and a
    shard_sec shorter than the 1.5 s lookahead (multi-shard lookahead)."""
    import numpy as np

    monkeypatch.setattr(archive_transcribe, "vad_speech_seconds", _fake_vad)

    total_sec = 23.7  # not a multiple of any shard_sec below -> short tail
    n = int(total_sec * SAMPLE_RATE)
    t = np.arange(n)
    pcm = np.zeros(n, dtype=np.int16)
    for start, end in [(0.3, 1.1), (1.9, 2.4), (4.6, 9.2), (11.8, 12.1),
                       (14.9, 15.4), (19.3, 21.0), (22.9, 23.6)]:
        i0, i1 = int(start * SAMPLE_RATE), int(end * SAMPLE_RATE)
        pcm[i0:i1] = (12000 * np.sin(2 * np.pi * 440 * t[i0:i1] / SAMPLE_RATE)).astype(np.int16)

    shard_samples = int(shard_sec * SAMPLE_RATE)
    n_shards = -(-n // shard_samples)
    files = []
    for i in range(n_shards):
        fs = int(i * shard_sec * SAMPLE_RATE)
        fe = int((i + 1) * shard_sec * SAMPLE_RATE)
        f = tmp_path / f"shard_{i:06d}.i16"
        f.write_bytes(pcm[fs:fe].tobytes())
        assert f.stat().st_size in (shard_samples * 2, (n - i * shard_samples) * 2)
        files.append(str(f))

    disk = archive_transcribe._vad_speech_seconds_sharded(_ShardedAudio(files, shard_sec))
    legacy = _legacy_sharded_regions(_ShardedAudio(files, shard_sec))

    stream = archive_transcribe._ShardVadStream(shard_sec)
    for i, f in enumerate(files):
        raw = pathlib.Path(f).read_bytes()
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        stream.push(i, arr)
    inline = stream.finish(n)

    assert legacy, "fixture must produce VAD regions"
    assert disk == legacy, (
        f"disk path diverged from the spec at shard_sec={shard_sec}\n"
        f"  legacy: {legacy}\n  disk:   {disk}"
    )
    assert inline == legacy, (
        f"streaming VAD diverged from the spec at shard_sec={shard_sec}\n"
        f"  legacy: {legacy}\n  inline: {inline}"
    )


def test_decode_to_shards_writes_only_with_out_dir(tmp_path, monkeypatch):
    """A bare decode (out_dir=None) touches no disk: no temp dir, no shards.

    The streaming VAD consumes the yielded arrays, so the shard files exist
    only for callers that asked for them (the ASR window reads)."""
    import numpy as np

    shard_samples = SAMPLE_RATE  # shard_sec=1.0
    raw = np.arange(shard_samples * 3 + 1234, dtype="<i2").tobytes()
    chunk_bytes = shard_samples * 2
    chunks = [raw[i * chunk_bytes:(i + 1) * chunk_bytes] for i in range(3)]
    chunks.append(raw[3 * chunk_bytes:])

    class _FakeOut:
        def __init__(self, data: bytes) -> None:
            self._data, self._pos = data, 0

        def read(self, n: int) -> bytes:
            out = self._data[self._pos:self._pos + n]
            self._pos += len(out)
            return out

        def close(self) -> None:
            pass

    class _FakeProc:
        def __init__(self, data: bytes) -> None:
            self.stdout = _FakeOut(data)
            self.stderr = _FakeOut(b"")
            self.returncode = 0
            self.kills = 0

        def kill(self) -> None:
            self.kills += 1

        def poll(self) -> int:
            return self.returncode

        def wait(self) -> int:
            return self.returncode

    monkeypatch.setattr(archive_transcribe.sp, "Popen", lambda *a, **k: _FakeProc(b"".join(chunks)))

    def _no_mkdtemp(*a, **k):
        raise AssertionError("out_dir=None must not create a scratch dir")

    monkeypatch.setattr(tempfile, "mkdtemp", _no_mkdtemp)
    tmp_root = pathlib.Path(tempfile.gettempdir())
    before = set(tmp_root.rglob("shard_*.i16"))
    got = list(_decode_to_shards("fake.wav", ffmpeg_bin="ffmpeg", shard_sec=1.0))
    assert [s for s, _ in got] == [float(i) for i in range(len(chunks))]
    assert sum(a.size for _, a in got) * 2 == len(raw), "inline decode must still cover the stream"
    assert set(tmp_root.rglob("shard_*.i16")) == before, (
        "out_dir=None must write no shard file"
    )

    monkeypatch.undo()
    monkeypatch.setattr(archive_transcribe.sp, "Popen", lambda *a, **k: _FakeProc(b"".join(chunks)))
    got = list(_decode_to_shards("fake.wav", ffmpeg_bin="ffmpeg", shard_sec=1.0, out_dir=str(tmp_path)))
    written = sorted(p.name for p in tmp_path.glob("shard_*.i16"))
    assert written == [f"shard_{i:06d}.i16" for i in range(len(got))], (
        f"out_dir must still receive one file per shard: {written}"
    )


if __name__ == "__main__":
    import logging

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    _run()
    print("\nSHARDS OK — bounded-RAM sharded path verified.")
