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
