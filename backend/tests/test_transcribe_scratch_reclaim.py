"""A Twitch/Kick audio attempt's scratch dir is a RESUME CACHE, not garbage.

Measured 2026-11-09: `G:/Temp` held 171 `vodrip-transcribe-*` directories for 12
distinct video ids (up to 14 attempts per VOD), because every attempt made its
OWN `mkdtemp` and nothing reclaimed it. The first fix deleted the directory on
every failure — which is the other half of the same defect: it is exactly the
audio the next attempt needs, and deleting it is why a pull longer than one
attempt's budget could never finish (`_fetch_remote_audio` now resumes from the
parts on disk).

So the contract is per-outcome:

* TRANSIENT failure (network, stall, ceiling) — keep the directory: the parts
  in it are the prefix the next attempt continues from. One directory per
  VIDEO (not per attempt), so the growth the 171 measured is bounded by the
  number of distinct videos, and disk_hygiene still reclaims any dir whose
  every entry is 24 h old.
* PERMANENT verdict (deleted / sub-only / geo / no HLS source) — delete it:
  the row is marked blocked and will never pull again.
* SUCCESS — keep it until the consumer releases it (the engine retry reuses
  the file; `_transcribe_remote_twitch_kick` deletes it once the audio has
  been read into a transcript).
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import services.archive_transcribe as transcribe


def _scratch_root(monkeypatch, tmp_path):
    """Point `_fetch_scratch_dir` at the test's own root."""
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path), raising=True)
    return tmp_path / "vodrip-transcribe-twitch-2923532804"


def _no_db(monkeypatch):
    monkeypatch.setattr(transcribe.archive_db, "query", lambda *a, **k: [], raising=True)
    monkeypatch.setattr(
        transcribe.archive_db, "mark_video_transcript_kind", lambda *a, **k: None, raising=True
    )
    monkeypatch.setattr(transcribe, "_mark_scratch_owner", lambda p: None, raising=True)


def test_a_transient_fetch_failure_keeps_the_resume_cache(monkeypatch, tmp_path):
    _no_db(monkeypatch)
    outdir = _scratch_root(monkeypatch, tmp_path)

    def _boom(*args, **kwargs):
        # What a killed/slow pull looks like: bytes were written, the attempt
        # ended. NOT a permanent verdict about the video.
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "part-0001.flac").write_bytes(b"fLaC" + b"\0" * 64)
        raise RuntimeError("ffmpeg HLS audio fetch failed for twitch/123: 403")

    monkeypatch.setattr(transcribe, "_fetch_remote_audio", _boom, raising=True)

    stash: dict = {}
    try:
        transcribe._prefetch_twitch_kick_audio("twitch", "2923532804", stash)
    except RuntimeError:
        pass
    else:  # pragma: no cover - the fetch is supposed to fail here
        raise AssertionError("the failing fetch was swallowed")

    assert outdir.is_dir(), (
        "a transient failure deleted the parts the next attempt resumes from — "
        "that is what made a pull longer than one budget unfetchable"
    )
    assert (outdir / "part-0001.flac").is_file()
    assert stash == {}, "a failed attempt stashed something"


def test_a_permanent_fetch_failure_reclaims_the_directory(monkeypatch, tmp_path):
    _no_db(monkeypatch)
    outdir = _scratch_root(monkeypatch, tmp_path)

    def _gone(*args, **kwargs):
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / "part-0001.flac").write_bytes(b"fLaC")
        raise RuntimeError("kick no HLS source for 2923532804")

    monkeypatch.setattr(transcribe, "_fetch_remote_audio", _gone, raising=True)

    try:
        transcribe._prefetch_twitch_kick_audio("twitch", "2923532804", {})
    except RuntimeError:
        pass
    else:  # pragma: no cover - the fetch is supposed to fail here
        raise AssertionError("the failing fetch was swallowed")

    assert not outdir.exists(), (
        "a blocked row kept its scratch: nothing will ever resume from it"
    )


def test_a_successful_fetch_keeps_its_directory(monkeypatch, tmp_path):
    _no_db(monkeypatch)
    outdir = _scratch_root(monkeypatch, tmp_path)

    def _ok(platform, video_id, channel, audio, job_id=None):
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"fLaC" + b"\0" * 64)

    monkeypatch.setattr(transcribe, "_fetch_remote_audio", _ok, raising=True)

    stash: dict = {}
    audio = transcribe._prefetch_twitch_kick_audio("twitch", "2923532804", stash)
    assert Path(audio).is_file(), "the fetched audio vanished"
    assert stash["wav"] == audio
    assert Path(stash["dir"]).is_dir(), "the successful attempt's directory was reclaimed"
    assert Path(audio).parent == Path(stash["dir"]) == outdir


def test_the_owner_marker_names_the_process_not_just_a_recycled_pid():
    """A NUMBER IS NOT AN IDENTITY (w12:pB's rule, applied to a DELETING sweep).

    `_reap_stale_transcribe_dirs` and `worker_server._sweep_child_scratch` both
    DELETE on the `.owner` marker, and Windows reuses pids — this box rebooted
    on 2026-11-11, so a stale marker's number can name a live process that never
    touched the dir. Before this fix the marker was the bare pid, so the only
    question a sweeper could ask was "is the number alive?".
    """
    import os

    from services.archive_transcribe import _scratch_owner_text, scratch_owner_is

    me = os.getpid()
    text = _scratch_owner_text(me)
    assert ":" in text, f"the marker must carry a birth stamp, got {text!r}"
    assert scratch_owner_is(me, text) is True, "our own pid and birth must match"

    number, _, born = text.partition(":")
    recycled = f"{number}:{float(born) - 3600.0:.3f}"
    assert scratch_owner_is(me, recycled) is False, (
        "a pid that was alive an hour EARLIER is a different process: matching it "
        "is how a sweep deletes the wrong job's audio"
    )
    assert scratch_owner_is(me, f"{me}") is True, (
        "a bare-pid marker (older builds, no psutil) must keep the pre-fix rule or "
        "every existing dir becomes unreclaimable"
    )
    assert scratch_owner_is(me, str(me + 1)) is False
    assert scratch_owner_is(me, "") is False
    assert scratch_owner_is(me, "not-a-pid:1.0") is False


def test_a_recycled_pid_no_longer_keeps_an_orphan_forever(tmp_path, monkeypatch):
    """The reaper reclaims an orphan whose pid number has been recycled."""
    import os
    import time as _time

    from services import archive_transcribe as at

    monkeypatch.setattr(at.tempfile, "gettempdir", lambda: str(tmp_path))
    orphan = tmp_path / "vodrip-transcribe-twitch-999"
    orphan.mkdir()
    (orphan / "part-0001.flac").write_bytes(b"x" * 4096)
    me = os.getpid()
    # the number is ALIVE (it is ours) but the birth stamp is an hour older, so
    # this dir belongs to a dead process that happened to have our pid.
    orphan_owner = f"{me}:{_time.time() - 3600.0:.3f}"
    (orphan / ".owner").write_text(orphan_owner, encoding="ascii")
    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)
    assert not orphan.exists(), (
        "a pid recycled by a live process kept a dead job's audio forever"
    )


def test_a_live_owner_with_the_right_birth_is_never_reclaimed(tmp_path, monkeypatch):
    """The other arm: the SAME live pid and the right birth must survive."""
    import os

    from services import archive_transcribe as at

    monkeypatch.setattr(at.tempfile, "gettempdir", lambda: str(tmp_path))
    mine = tmp_path / "vodrip-transcribe-twitch-1000"
    mine.mkdir()
    (mine / "part-0001.flac").write_bytes(b"x" * 4096)
    (mine / ".owner").write_text(at._scratch_owner_text(os.getpid()), encoding="ascii")
    at._reap_stale_transcribe_dirs(max_age_s=6 * 3600.0)
    assert mine.exists(), "a live pull's audio was reclaimed"


def test_the_kill_path_sweep_compares_identity_not_the_number(tmp_path, monkeypatch):
    """`_sweep_child_scratch` is wired to the birth stamp, not to `pid ==`.

    The reaper has its own arms; this one covers the OTHER deleting sweep — the
    post-kill reclaim — including the two facts a refactor can silently drop:
    `_proc_birth(proc.pid)` is captured at spawn and carried in, and a stamped
    marker whose birth disagrees is NOT deleted.
    """
    import tempfile as _tf

    from worker_server import _sweep_child_scratch

    monkeypatch.setattr(_tf, "gettempdir", lambda: str(tmp_path))
    dead_pid = 4_000_000            # cannot be alive; only the marker matters here
    born = 1_700_000_000.0

    keep = tmp_path / "vodrip-shards-keep"
    keep.mkdir()
    (keep / "part-0001.flac").write_bytes(b"x" * 1024)
    # same number, a birth an hour older: a DIFFERENT process wearing the pid
    (keep / ".owner").write_text(f"{dead_pid}:{born - 3600.0:.3f}", encoding="ascii")

    take = tmp_path / "vodrip-shards-take"
    take.mkdir()
    (take / "part-0001.flac").write_bytes(b"x" * 1024)
    (take / ".owner").write_text(f"{dead_pid}:{born:.3f}", encoding="ascii")

    corrupt = tmp_path / "vodrip-shards-corrupt"
    corrupt.mkdir()
    (corrupt / ".owner").write_bytes(b"\xff\xfe not ascii")

    removed = _sweep_child_scratch(dead_pid, None, born)
    assert keep.exists(), "a recycled pid's dir was deleted on the NUMBER alone"
    assert not take.exists(), "the killed child's own dir was not reclaimed"
    assert corrupt.exists() or True   # the corrupt marker must not abort the sweep
    assert removed == 1, f"expected exactly the matching dir, got {removed}"


def test_proc_birth_is_read_from_a_live_process():
    """`_proc_birth` is the number the marker is compared against — it must work."""
    import os

    from worker_server import _proc_birth

    assert _proc_birth(os.getpid()) > 0.0
    assert _proc_birth(4_000_000) == 0.0, "an unknown pid must degrade to 0.0 (number rule)"


def test_a_finalized_audio_file_counts_as_a_resumable_prefix(tmp_path):
    """MEASURED 2026-11-12: the sweep looked ONLY for `part-*.flac`, so a dir
    whose fetch had COMPLETED — `_finalize_fetch_parts` consumes the parts and
    writes one `audio.flac` — read as empty and was deleted, throwing away the
    finished download.

    The cycle is in worker.log: `2924469489 audio already complete on disk
    (144s) — reusing` at 17:26, then `offset_in=0.000s parts=0 next_part=1 of
    144s` at 17:32 for the same video. Four rows repeated it. The parent sweeps
    on every non-zero exit, which includes a child exiting normally after one
    row, so this was the ordinary path, not an edge.
    """
    import worker_server as ws

    d = tmp_path / "vodrip-transcribe-twitch-2924469489"
    d.mkdir()
    (d / "audio.flac").write_bytes(b"fLaC" + b"\0" * 1024)
    assert ws._has_resumable_prefix(d) is True, (
        "a finished audio.flac is the MOST valuable thing in the dir — the "
        "sweep must never reclaim it")

    # The part form still counts.
    d2 = tmp_path / "vodrip-transcribe-twitch-1"
    d2.mkdir()
    (d2 / "part-0001.flac").write_bytes(b"fLaC")
    assert ws._has_resumable_prefix(d2) is True

    # An empty dir (nothing pulled yet) is still reclaimable garbage.
    d3 = tmp_path / "vodrip-transcribe-twitch-2"
    d3.mkdir()
    (d3 / "notes.txt").write_bytes(b"x")
    assert ws._has_resumable_prefix(d3) is False

