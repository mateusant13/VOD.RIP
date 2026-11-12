"""The audio join must be ONE at a time and bounded to one thread.

MEASURED 2026-11-11 (stutter DM dm-da03c92a): a 9 h Twitch row's
`ffmpeg -f concat ... -c:a flac` join was the box's top measured pressure
(io 25.5 MB/s in 437 ops/s of 58 KB writes) while the owner's desktop stalled,
and two rows could reach the join at once — the fetch lock is per OUTDIR and
the long-row rule only separates long from long.

The arms below run at the real call site (`_finalize_fetch_parts`) with the
child process replaced by a recorder, so they assert the two things the fix
owns: the join holds `_AUDIO_JOIN_LOCK` while the child runs, and the child
gets `-threads 1` (never 20 cores on a 20-core box).
"""

import sys
import threading
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


class _Done:
    returncode = 0
    stdout = b""
    stderr = b""


@pytest.fixture()
def join_site(tmp_path, monkeypatch):
    from services import archive_transcribe as at

    seen = {}

    def fake_run(args, **kw):
        seen["argv"] = list(args)
        seen["lock_held"] = at._AUDIO_JOIN_LOCK.locked()
        seen["threads_locked"] = threading.active_count()
        # Produce the out file so the post-join probe has something to read.
        out = Path(args[-1])
        out.write_bytes(b"fLaC")
        return _Done()

    monkeypatch.setattr(at.hidden_spawn, "run", fake_run)
    # The duration probe shells ffmpeg again; keep the arm on the join itself.
    monkeypatch.setattr(at, "_flac_seconds_probe", lambda p: (10.0, True))
    monkeypatch.setattr(at, "_scratch_bytes", lambda d: 0)

    outdir = tmp_path / "vodrip-transcribe-x"
    outdir.mkdir()
    for i in range(3):
        (outdir / f"part-{i:03d}.flac").write_bytes(b"fLaC")
    audio = tmp_path / "audio.flac"
    return at, outdir, audio, seen


def test_join_holds_the_lock_and_caps_threads(join_site):
    at, outdir, audio, seen = join_site

    at._finalize_fetch_parts(outdir, audio, expected_s=10.0)

    assert seen["lock_held"] is True, "a second join could start mid-encode"
    argv = seen["argv"]
    assert "-threads" in argv and argv[argv.index("-threads") + 1] == "1"
    assert "-compression_level" not in argv, "level 0 measured +11 % bytes, rejected"
    assert not (outdir / "parts.txt").exists(), "the concat list must not be left behind"


def test_two_joins_never_overlap(join_site, monkeypatch):
    """A second thread reaching the join waits for the first to finish."""
    at, outdir, audio, seen = join_site
    order = []
    entered = threading.Event()
    release = threading.Event()

    def slow_run(args, **kw):
        order.append(at._AUDIO_JOIN_LOCK.locked())
        entered.set()
        assert release.wait(10), "the test never released the first join"
        Path(args[-1]).write_bytes(b"fLaC")
        return _Done()

    monkeypatch.setattr(at.hidden_spawn, "run", slow_run)

    def first():
        at._finalize_fetch_parts(outdir, audio, expected_s=10.0)

    t = threading.Thread(target=first)
    t.start()
    assert entered.wait(10), "the first join never started"
    probe = threading.Thread(
        target=lambda: order.append(at._AUDIO_JOIN_LOCK.acquire(timeout=0.2))
    )
    probe.start()
    probe.join()
    release.set()
    t.join(10)

    assert order[0] is True, "the first join did not hold the lock"
    assert order[1] is False, "a second join entered while the first was encoding"
