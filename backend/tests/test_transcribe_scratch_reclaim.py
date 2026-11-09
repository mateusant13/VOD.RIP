"""A FAILED Twitch/Kick audio attempt leaves no directory behind.

Measured 2026-11-09 after a stutter DM named the worker tree: `G:/Temp` held 171
`vodrip-transcribe-*` directories for 12 distinct video ids (up to 14 attempts per
VOD), each with its own partial `audio.flac` of up to 40 MB, because the `except`
in `_prefetch_twitch_kick_audio` re-raised without reclaiming the scratch it had
just made. ffmpeg cannot resume an HLS fetch, so a failed attempt's scratch has no
value at all - it is pure growth.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import services.archive_transcribe as transcribe


class _Recorder:
    """Track exactly the directories THIS test made (the harness' own temp root is shared)."""

    def __init__(self, monkeypatch):
        self.made: list[Path] = []
        real = tempfile.mkdtemp

        def _mkdtemp(*args, **kwargs):
            path = real(*args, **kwargs)
            self.made.append(Path(path))
            return path

        monkeypatch.setattr(tempfile, "mkdtemp", _mkdtemp, raising=True)


def _no_db(monkeypatch):
    monkeypatch.setattr(transcribe.archive_db, "query", lambda *a, **k: [], raising=True)
    monkeypatch.setattr(
        transcribe.archive_db, "mark_video_transcript_kind", lambda *a, **k: None, raising=True
    )
    monkeypatch.setattr(transcribe, "_mark_scratch_owner", lambda p: None, raising=True)


def test_a_failed_fetch_leaves_no_scratch_directory(monkeypatch):
    _no_db(monkeypatch)
    recorder = _Recorder(monkeypatch)

    def _boom(*args, **kwargs):
        raise RuntimeError("ffmpeg HLS audio fetch failed for twitch/123: 403")

    monkeypatch.setattr(transcribe, "_fetch_remote_audio", _boom, raising=True)

    stash: dict = {}
    try:
        transcribe._prefetch_twitch_kick_audio("twitch", "2923532804", stash)
    except RuntimeError:
        pass
    else:  # pragma: no cover - the fetch is supposed to fail here
        raise AssertionError("the failing fetch was swallowed")

    assert recorder.made, "the attempt never created its scratch directory"
    left = [str(p) for p in recorder.made if p.exists()]
    assert left == [], f"a failed attempt left scratch behind: {left}"
    assert stash == {}, "a failed attempt stashed something"


def test_a_successful_fetch_keeps_its_directory(monkeypatch):
    _no_db(monkeypatch)
    recorder = _Recorder(monkeypatch)

    def _ok(platform, video_id, channel, audio, job_id=None):
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"fLaC" + b"\0" * 64)

    monkeypatch.setattr(transcribe, "_fetch_remote_audio", _ok, raising=True)

    stash: dict = {}
    audio = transcribe._prefetch_twitch_kick_audio("twitch", "2923532804", stash)
    assert Path(audio).is_file(), "the fetched audio vanished"
    assert stash["wav"] == audio
    assert Path(stash["dir"]).is_dir(), "the successful attempt's directory was reclaimed"
    assert Path(audio).parent == Path(stash["dir"])
    assert Path(stash["dir"]) in recorder.made
