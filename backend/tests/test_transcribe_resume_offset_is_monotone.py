"""A resume offset for ONE outdir only ever moves UP.

MEASURED DEFECT (2026-11-10, backend/logs/worker.log, row twitch/2912990723 —
the 0.36 rows/h drain): the same stable scratch dir reported 21 633.9 s
already on disk at 22:15:54 and 17 934.3 s at 23:11:36 — 3 699.6 s of
already-pulled audio went BACKWARDS, and every attempt paid that range again,
so 5 rows in 14 h. Two mechanisms are pinned here, each an arm:

(a) a FAILED length probe (spawn error / timeout) used to read as "0.0 seconds
    here", and `_fetch_resume_offset` UNLINKED every part from the first 0
    onward — one transient probe destroyed a 21 634 s prefix;
(b) a part that MEASURES SHORTER than this dir already measured (a part
    rewritten mid-pull; the size is unchanged, so the probe only sees the
    shorter timeline) used to lower the offset, which re-pulls and
    re-transcribes audio that was already on disk.

Plus the two invariants that keep a prefix from being written over: the next
part is never an EXISTING name (`ffmpeg -y` truncates it), and every attempt
leaves ONE log line carrying offset_in / offset_now / parts.

No network: real FLAC files built with ffmpeg.
"""
from __future__ import annotations

import logging
import os
import subprocess as sp
from pathlib import Path

import pytest

from services import archive_transcribe as at

FLAC_ARGS = ["-ac", "1", "-ar", "16000", "-sample_fmt", "s16", "-c:a", "flac", "-f", "flac"]


def _make_flac(path: Path, seconds: float) -> Path:
    sp.run(
        [at._resolve_ffmpeg_exe(), "-y", "-v", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:sample_rate=16000", "-t", str(seconds),
         *FLAC_ARGS, str(path)],
        check=True, capture_output=True,
    )
    return path


def _fail_the_decode(monkeypatch, calls: list) -> None:
    """Make the length probe fail the way a spawn can: OSError, no answer."""
    real_run = at.hidden_spawn.run

    def _run(argv, *args, **kwargs):
        if "-f" in argv and "null" in argv:      # the length probe's argv
            calls.append(argv[-1])
            raise OSError(11, "the probe could not run")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(at.hidden_spawn, "run", _run)


def _a_part(outdir: Path, name: str, seconds: float = 5.0) -> Path:
    outdir.mkdir(parents=True, exist_ok=True)
    return _make_flac(outdir / name, seconds)


def _fake_playback(monkeypatch, total_sec: float = 0.0) -> None:
    monkeypatch.setattr(
        at, "_resolve_remote_playback", lambda *a, **k: ("http://fake/x.m3u8", {})
    )
    monkeypatch.setattr(at, "_video_duration_sec", lambda *a, **k: total_sec)
    monkeypatch.setattr(at, "_fetch_timeout_s", lambda *a, **k: 120.0)


# ---------------------------------------------------------------------------
# (a) A failed probe keeps every byte and never lowers the offset
# ---------------------------------------------------------------------------

def test_a_failed_probe_keeps_the_prefix_and_never_lowers_the_offset(tmp_path, monkeypatch):
    outdir = tmp_path / "scratch"
    part = _a_part(outdir, "part-0001.flac", 6.0)

    first, index = at._fetch_resume_offset(outdir)
    assert first == pytest.approx(6.0, abs=0.3), first
    assert index == 2

    # The sidecar is gone, so the next attempt MUST re-probe (a real failure,
    # not a cache hit).
    at._flac_seconds_sidecar(part).unlink()

    calls: list = []
    with monkeypatch.context() as broken:
        _fail_the_decode(broken, calls)
        with pytest.raises(at._FetchPrefixUnmeasurable) as excinfo:
            at._fetch_resume_offset(outdir)
    assert "kept on disk" in str(excinfo.value), str(excinfo.value)
    assert len(calls) == at._FLAC_PROBE_ATTEMPTS, (
        f"the probe answered 'could not measure' after {len(calls)} attempt(s): a "
        "single transient spawn must be retried, not turned into an empty prefix"
    )

    # RED on the old code: this returned (0.0, 1) and had already unlinked the
    # part, so the pull restarted at media second 0.
    assert part.is_file() and part.stat().st_size > 0, "the prefix was deleted"
    assert at._fetch_offset_read(outdir) == pytest.approx(first, abs=0.05), (
        "one failed probe lowered the dir's high-water mark"
    )

    # The probe answers again: the offset resumes exactly where it was, never
    # below it, and the next part index does not reuse a name.
    again, index2 = at._fetch_resume_offset(outdir)
    assert again == pytest.approx(first, abs=0.05), (first, again)
    assert index2 == 2
    assert not (outdir / "part-0002.flac").exists()


def test_a_failed_probe_keeps_the_finished_audio(tmp_path, monkeypatch):
    """The sibling on the same surface: a finished pull is 460 MB of audio."""
    outdir = tmp_path / "scratch"
    final = _a_part(outdir, at._FETCH_FINAL_NAME, 5.0)
    at._flac_seconds_sidecar(final).unlink(missing_ok=True)   # force a real re-probe
    _fake_playback(monkeypatch, total_sec=5.0)

    with monkeypatch.context() as broken:
        _fail_the_decode(broken, [])
        with pytest.raises(at._FetchPrefixUnmeasurable):
            at._fetch_into_parts("twitch", "v", "c", final, outdir, None)

    assert final.is_file() and final.stat().st_size > 0, (
        "a transient probe deleted the finished audio and forced a full re-pull"
    )


# ---------------------------------------------------------------------------
# (b) A smaller re-measure cannot move the offset down
# ---------------------------------------------------------------------------

def test_a_smaller_remeasure_does_not_lower_the_offset(tmp_path, caplog):
    outdir = tmp_path / "scratch"
    part = _a_part(outdir, "part-0001.flac", 10.0)

    high, _index = at._fetch_resume_offset(outdir)
    assert high == pytest.approx(10.0, abs=0.3), high

    # What a part rewritten mid-pull looks like: the tail frames never made it,
    # and the file was padded back to its old size, so only a DECODE sees the
    # shorter timeline (measured on this box: 10.0 s -> 5.4 s at 66 351 B).
    data = part.read_bytes()
    keep = int(len(data) * 0.6)
    part.write_bytes(data[:keep] + b"\0" * (len(data) - keep))

    smaller = at._flac_seconds(part)
    assert smaller < high - 1.0, (
        f"the fixture does not reproduce the regression: the shortened part "
        f"still measures {smaller:.1f}s of the {high:.1f}s"
    )

    with caplog.at_level(logging.WARNING):
        offset, index = at._fetch_resume_offset(outdir)

    # RED on the old code: it returned `smaller` here and re-pulled the range.
    assert offset == pytest.approx(high, abs=0.05), (
        f"the resume offset went backwards ({high:.1f}s -> {offset:.1f}s): the "
        "already-pulled prefix would be paid a second time"
    )
    assert index == 2
    assert "BACKWARDS" in caplog.text, "the regression must be one grep away in the log"


# ---------------------------------------------------------------------------
# The part ffmpeg opens is always a NEW index (never -y onto existing bytes)
# ---------------------------------------------------------------------------

def test_the_next_part_index_is_never_taken(tmp_path):
    outdir = tmp_path / "scratch"
    _a_part(outdir, "part-0001.flac", 4.0)
    _a_part(outdir, "part-0003.flac", 2.0)

    offset, index = at._fetch_resume_offset(outdir)
    assert offset == pytest.approx(6.0, abs=0.5), offset
    assert index == 4, (
        f"next part index is {index}: count+1 picks 3, which already exists, and "
        "`ffmpeg -y` would truncate it"
    )
    assert not (outdir / "part-0004.flac").exists()


def test_the_pull_refuses_to_open_an_existing_part(tmp_path, monkeypatch):
    outdir = tmp_path / "scratch"
    _a_part(outdir, "part-0001.flac", 4.0)
    existing = _a_part(outdir, "part-0002.flac", 1.0)
    before = existing.read_bytes()
    _fake_playback(monkeypatch, total_sec=600.0)
    # The name appears between the glob and the spawn — the race the belt owns.
    monkeypatch.setattr(at, "_next_part_index", lambda _parts: 2)

    with pytest.raises(RuntimeError, match="existing part"):
        at._fetch_into_parts("twitch", "v", "c", outdir / at._FETCH_FINAL_NAME, outdir, None)

    assert existing.read_bytes() == before, "the existing part's bytes were opened"


# ---------------------------------------------------------------------------
# A stale fetch lock is reclaimed even when its pid was RECYCLED
# ---------------------------------------------------------------------------

def test_a_reused_pid_does_not_keep_a_stale_fetch_lock(tmp_path, monkeypatch):
    """A dead attempt's lock must not block the row forever.

    MEASURED 2026-11-10: pids are recycled on this box — the pid inside a dead
    scratch dir's `.owner` marker was, hours later, a live BrandOps tray
    process. `_pid_alive(pid)` alone then answers "the owner is alive" for a
    lock nobody holds.
    """
    outdir = tmp_path / "scratch"
    outdir.mkdir()
    lock = outdir / at._FETCH_LOCK_NAME
    lock.write_text("38084", encoding="ascii")
    monkeypatch.setattr(at, "_pid_alive", lambda _pid: True)
    # The process now wearing that pid started an hour AFTER the lock was written.
    monkeypatch.setattr(
        at, "_pid_started_at", lambda _pid: lock.stat().st_mtime + 3600.0
    )

    assert at._acquire_fetch_lock(outdir) is True, (
        "a lock whose pid was recycled by an unrelated process blocked the pull"
    )
    assert int(lock.read_text(encoding="ascii").strip()) == os.getpid()


def test_a_real_live_owner_keeps_the_fetch_lock(tmp_path, monkeypatch):
    """The belt still holds: a puller that DID start before the lock owns it."""
    outdir = tmp_path / "scratch"
    outdir.mkdir()
    lock = outdir / at._FETCH_LOCK_NAME
    lock.write_text("4242", encoding="ascii")
    monkeypatch.setattr(at, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(
        at, "_pid_started_at", lambda _pid: lock.stat().st_mtime - 3600.0
    )

    assert at._acquire_fetch_lock(outdir) is False, (
        "a live puller's lock was stolen: two ffmpeg would interleave one part"
    )
    assert lock.read_text(encoding="ascii").strip() == "4242"


# ---------------------------------------------------------------------------
# One log line per attempt, with the move
# ---------------------------------------------------------------------------

def test_the_attempt_leaves_one_line_with_the_offset_move(tmp_path, monkeypatch, caplog):
    outdir = tmp_path / "scratch"
    _a_part(outdir, "part-0001.flac", 4.0)
    at._fetch_resume_offset(outdir)              # what the previous attempt left
    _fake_playback(monkeypatch, total_sec=0.0)

    ffmpeg = at._resolve_ffmpeg_exe()

    def _cmd(_ffmpeg, _url, _headers, out_audio, start_s=0.0):
        # A real 3 s FLAC where the pull would write its part.
        return [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
                "-i", "sine=frequency=440:sample_rate=16000", "-t", "3",
                *FLAC_ARGS, str(out_audio)]

    monkeypatch.setattr(at, "_fetch_audio_cmd", _cmd)
    caplog.set_level(logging.INFO, logger=at.logger.name)

    at._fetch_into_parts("twitch", "vid", "chan", outdir / at._FETCH_FINAL_NAME, outdir, None)

    lines = [r.getMessage() for r in caplog.records if "audio fetch attempt" in r.getMessage()]
    assert len(lines) == 1, lines
    assert "offset_in=4.000s" in lines[0], lines[0]
    assert "offset_now=4.000s" in lines[0], lines[0]
    assert "parts=1" in lines[0] and "next_part=2" in lines[0], lines[0]

    final = outdir / at._FETCH_FINAL_NAME
    assert final.is_file()
    assert at._flac_seconds(final) == pytest.approx(7.0, abs=0.7), (
        "the attempt did not append its 3 s to the 4 s prefix"
    )
