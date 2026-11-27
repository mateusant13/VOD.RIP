"""The audio pull must RESUME, and must die only when it stops arriving.

MEASURED DEFECT (2026-11-09): job ``transcribe-kick-b188ee68-8`` spent
1 097 s on attempt 1 and 1 799 s on attempt 2 of one 6 686 s window, killed
each time at ``_fetch_timeout_s`` = ``duration / 12 + 300`` while ffmpeg was
still delivering — ``-readrate 12`` delivers 5.53x on this box, not 12x, so
the budget was ~1.9x too small BY CONSTRUCTION. Every attempt also started
from media second 0, so 580 queued transcribe rows (duration above 3 080 s,
the length at which the predicted budget is smaller than the pull's real wall
time) could never finish at ANY attempt count.

Four properties, one test each:

(a) a second attempt starts from the DECODED length already on disk — not from
    a counter, and not from the container header (which a killed ffmpeg leaves
    at 0);
(b) a pull that keeps arriving is not killed, however long it runs;
(c) a pull that stops arriving IS killed inside the stall window;
(d) the resume writes into the SAME per-video directory, not a new one.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)
import ast
import os
import subprocess as sp
from services.hidden_spawn import no_window_kwargs
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import archive_transcribe as at  # noqa: E402

FLAC_ARGS = ["-ac", "1", "-ar", "16000", "-sample_fmt", "s16", "-c:a", "flac", "-f", "flac"]


def _make_flac(path: Path, seconds: float) -> Path:
    ffmpeg = at._resolve_ffmpeg_exe()
    sp.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:sample_rate=16000", "-t", str(seconds),
         *FLAC_ARGS, str(path)],
        check=True, capture_output=True, timeout=120,
        **no_window_kwargs(),)
    return path


def _cut_tail(src: Path, dst: Path, keep: float) -> Path:
    """A file in the exact shape a killed ffmpeg leaves: frames, no clean close."""
    data = src.read_bytes()
    dst.write_bytes(data[: int(len(data) * keep)])
    return dst


def test_resume_offset_measures_the_decoded_part_not_its_header(tmp_path):
    """(a) The offset comes from the audio on disk, measured by decoding it.

    RED before the fix: nothing measured the parts — every attempt started at
    0 — and the two cheap answers are both wrong here. `_probe_duration_sec`
    reads FLAC's STREAMINFO, which a killed muxer left at 0 (None), and a
    packet scan stops at the corrupt tail and under-reports.
    """
    full = _make_flac(tmp_path / "full.flac", 20.0)
    killed = _cut_tail(full, tmp_path / "part-0001.flac", 0.6)

    seconds = at._flac_seconds(killed)
    assert seconds > 5.0, (
        f"a part holding real frames measured {seconds}s: the resume would "
        "restart from zero"
    )
    assert seconds < 20.0, f"a truncated part cannot measure its full length ({seconds}s)"
    header = at._probe_duration_sec(str(killed))
    assert header is not None and header > seconds + 1.0, (
        "the container header must not be usable as a resume offset: on this "
        f"killed part it reports {header}s while only {seconds:.1f}s of audio "
        "is on disk — resuming from it would skip audio that was never pulled"
    )

    offset, next_index = at._fetch_resume_offset(tmp_path)
    assert offset == pytest.approx(seconds, abs=0.1)
    assert next_index == 2, "the next attempt must write a NEW part, not overwrite"


def test_resume_seeks_past_the_bytes_already_on_disk(tmp_path, monkeypatch):
    """(a)+(d) Second attempt: same directory, same prefix, `-ss` past it."""
    # The real temp dir is the worker's namespace and the suite's reaper skips
    # `vodrip-transcribe-*` outright: a test-created dir there is never
    # reclaimed (measured 2026-11-09 14:09: `G:\Temp\vodrip-transcribe-
    # twitch-123456` from this very test). Pin it to the test's own root.
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    outdir = at._fetch_scratch_dir("twitch", "123456")
    assert outdir == at._fetch_scratch_dir("twitch", "123456"), (
        "the scratch dir must be STABLE per video — a new dir per attempt is "
        "what made the pull unresumable"
    )
    _make_flac(outdir / "part-0001.flac", 8.0)
    offset, _index = at._fetch_resume_offset(outdir)
    assert offset > 7.0

    cmd = at._fetch_audio_cmd(
        "ffmpeg", "https://example/master.m3u8", {}, outdir / "part-0002.flac",
        start_s=offset,
    )
    assert "-ss" in cmd, "a resumed attempt must seek, not re-pull from zero"
    seek = cmd[cmd.index("-ss") + 1]
    assert float(seek) == pytest.approx(offset, abs=0.01)
    assert cmd.index("-ss") < cmd.index("-i"), (
        "-ss must be an INPUT option: after -i it decodes and discards the "
        "whole prefix instead of seeking the playlist"
    )
    at._release_fetch_lock(outdir)

    tree = ast.parse(Path(at.__file__).read_text(encoding="utf-8", errors="replace"))
    offenders = [
        n.lineno for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "mkdtemp"
        # The Twitch/Kick pull's own prefix. YouTube's `vodrip-transcribe-
        # youtube-*` dir is a different cache (yt-dlp resumes its `.part` by
        # itself) and is out of this property's scope.
        and "vodrip-transcribe-{platform}" in ast.unparse(n)
    ]
    assert not offenders, (
        f"a per-attempt scratch dir is created at line(s) {offenders}: every "
        "attempt would start from zero again"
    )


def test_progressing_pull_is_not_killed_at_the_old_predicted_budget():
    """(b) A pull that keeps arriving survives past any predicted budget.

    The writer's interval is 0.25 s and the stall window 2.5 s — 10x apart, so
    the interpreter's own start (0.3-1 s on a 40 %-capped box) cannot be
    mistaken for a stall. Measured flake: with a 0.6 s window the same test
    failed inside `suite-gate --cpu 40` while passing on an idle box.

    The RATE is above the declared floor on purpose: 16 KB per 0.25 s is
    64 KB/s, 3.3x `_FETCH_STALL_FLOOR_BPS` (19 608 B/s, one media-second per
    second). A writer below the floor IS a stall now — that is the point of
    `test_a_trickling_pull_is_killed_by_the_stall_floor`.

    The window is 12 s, not 2.5 s. A 2.5 s window measured the BOX's
    scheduling as much as the predicate: on 2026-11-09 the machine sat at 97.7 %
    (pressure guard closed, other lanes) and this arm went RED inside
    `suite-gate --cpu 20` because the writer's own interpreter had not been
    scheduled inside 2.5 s — the stall verdict was correct about a starved
    child and wrong about the code under test. 12 s covers a starved start
    with room; the CONTRAST arm below still proves the old semantics die.
    """
    tmp = Path(tempfile.mkdtemp(prefix="vodrip-fetch-progress-"))
    watched = tmp / "part-0001.flac"
    watched.write_bytes(b"")
    writer = [
        sys.executable, "-c",
        "import sys,time\n"
        f"p={str(watched)!r}\n"
        "f=open(p,'ab')\n"
        "for _ in range(60):\n"
        "    f.write(b'x'*16384); f.flush(); time.sleep(0.25)\n",
    ]
    # 15 s of steady arrival against a 12 s stall window: the pull must live.
    started = time.monotonic()
    rc, _err = at._run_fetch_child(writer, 120.0, watch_path=watched, stall_s=12.0)
    elapsed = time.monotonic() - started
    assert rc == 0, "a progressing pull was reported as failed"
    assert elapsed > 5.0, f"the writer finished in {elapsed:.1f}s — nothing was proven"

    # The CONTRAST (the old semantics): one clock, no progress signal, and a
    # pull that is still arriving dies at that clock.
    with pytest.raises(sp.TimeoutExpired):
        at._run_fetch_child(writer, 1.0)


def test_stalled_pull_is_killed_within_the_stall_window():
    """(c) No new byte for the stall window -> killed, well before the ceiling."""
    tmp = Path(tempfile.mkdtemp(prefix="vodrip-fetch-stall-"))
    watched = tmp / "part-0001.flac"
    watched.write_bytes(b"x" * 1024)   # some audio, then the socket goes silent
    started = time.monotonic()
    with pytest.raises(at._FetchStalled) as excinfo:
        at._run_fetch_child(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            600.0, watch_path=watched, stall_s=0.6,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 15.0, f"a stalled pull lived {elapsed:.1f}s"
    assert isinstance(excinfo.value, sp.TimeoutExpired), (
        "every `except TimeoutExpired` (the job retry guard) must still catch it"
    )


def test_finalize_joins_parts_into_one_valid_flac(tmp_path):
    """(d) The joined file is ONE stream with ONE timeline, and the parts go.

    RED before the fix: `-f concat -c copy` produced a 62 431 161 B file that
    ffmpeg refuses to decode (`invalid residual`, then `non monotonically
    increasing dts`) and whose `format=duration` is `N/A` — every part after
    the first had its timestamps restarted at 0.
    """
    outdir = tmp_path / "scratch"
    outdir.mkdir()
    _make_flac(outdir / "part-0001.flac", 3.0)
    _make_flac(outdir / "part-0002.flac", 2.0)

    final = outdir / at._FETCH_FINAL_NAME
    at._finalize_fetch_parts(outdir, final)

    assert final.is_file()
    assert at._flac_seconds(final) == pytest.approx(5.0, abs=0.5), (
        "the joined file does not hold both parts' audio"
    )
    assert at._probe_duration_sec(str(final)) == pytest.approx(5.0, abs=0.5), (
        "the joined file's container header is unusable"
    )
    assert not list(outdir.glob(at._FETCH_PART_GLOB)), "the parts outlived the join"
    assert not (outdir / at._FETCH_CONCAT_LIST).exists()

    # A part that vanished underneath the pull must never be handed on as
    # audio: measured 2026-11-09, an unrelated temp sweeper deleted a 1 667 s
    # part and the join was happy to produce a 1 559 s file for 3 226 s.
    gone = tmp_path / "gone"
    gone.mkdir()
    _make_flac(gone / "part-0001.flac", 3.0)
    with pytest.raises(RuntimeError, match="were pulled"):
        at._finalize_fetch_parts(gone, gone / at._FETCH_FINAL_NAME, expected_s=9.0)
    assert (gone / "part-0001.flac").is_file(), "the surviving audio was dropped"


def test_the_kill_verdict_is_transient_and_names_what_was_kept(monkeypatch, tmp_path):
    """(a)+(c) The attempt's death is a TRANSIENT verdict that says how much
    audio survived it.

    MEASURED 2026-11-09 (the first real run of this change): the handler read
    `exc.seconds`, which `subprocess.TimeoutExpired` does not have — it is
    `exc.timeout` — so a killed pull raised AttributeError instead of
    `_YtDownloadTimedOut`, i.e. the job's retry guard classified a FETCH kill as
    an engine crash. This pins the class AND the number.
    """
    outdir = tmp_path / "scratch"
    outdir.mkdir()
    _make_flac(outdir / "part-0001.flac", 6.0)

    monkeypatch.setattr(at, "_resolve_remote_playback", lambda *a, **k: ("https://cdn/x.m3u8", {}))
    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 600.0)
    monkeypatch.setattr(at, "_fetch_audio_cmd", lambda *a, **k: ["ffmpeg"])
    monkeypatch.setattr(
        at, "_run_fetch_child",
        lambda *a, **k: (_ for _ in ()).throw(at._FetchStalled(["ffmpeg"], 120.0)),
    )

    from services.archive_ytdlp import _YtDownloadTimedOut

    with pytest.raises(_YtDownloadTimedOut) as excinfo:
        at._fetch_remote_audio("twitch", "42", "chan", outdir / at._FETCH_FINAL_NAME)

    message = str(excinfo.value)
    assert "stalled" in message and "120s" in message, message
    assert "audio kept on disk" in message, (
        f"the verdict must say the audio survived the kill: {message}"
    )
    assert (outdir / "part-0001.flac").is_file(), "the kept audio was deleted"


def test_a_trickling_pull_is_killed_by_the_stall_floor():
    """(c) A pull that GROWS by a few bytes is still a STALL.

    RED before the fix: the watchdog only compared sizes, so ANY growth
    refreshed its window and a CDN answering every request with a trickle held
    the only fetch slot until the whole-attempt ceiling. MEASURED 2026-11-09:
    the live ffmpeg wrote 0.16 MB/s while the row sat 'running' for 30 h and
    1 285 rows queued behind it.

    The trickle here writes 1 byte every 0.1 s (10 B/s) against a 1.2 s window
    and a 256 B/s floor: it can never reach the floor, and the window is 4x
    the poll tick so the interpreter's own start cannot be mistaken for the
    stall.
    """
    tmp = Path(tempfile.mkdtemp(prefix="vodrip-fetch-trickle-"))
    watched = tmp / "part-0001.flac"
    trickle = [
        sys.executable, "-c",
        "import sys,time\n"
        f"f=open({str(watched)!r},'ab')\n"
        "for _ in range(60):\n"
        "    f.write(b'x'); f.flush(); time.sleep(0.1)\n",
    ]
    started = time.monotonic()
    with pytest.raises(at._FetchStalled) as excinfo:
        at._run_fetch_child(trickle, 600.0, watch_path=watched, stall_s=1.2)
    elapsed = time.monotonic() - started
    assert elapsed < 10.0, (
        f"a trickling pull held the fetch slot for {elapsed:.1f}s — the stall "
        "floor did not fire"
    )
    assert isinstance(excinfo.value, sp.TimeoutExpired), (
        "every `except TimeoutExpired` (the job retry guard) must still catch it"
    )
    assert watched.stat().st_size > 0, "the partial must survive the kill"


def test_a_wedged_pull_does_not_stamp_a_work_mark(monkeypatch, tmp_path):
    """The fetch watchdog's touch must be a WORK mark only when a byte moved.

    MEASURED DEFECT (2026-11-09 21:12Z, live): `update_job(job_id,
    progress=<the same number>)` still advances `work_heartbeat`, so a pull
    that had delivered nothing for 130 s (0 KB/s) certified itself as working
    every 300 s, and the transcribe cap counted it for the full 45-minute
    heartbeat window. The only lane on the box was held by it.

    Driven through `_fetch_into_parts` (the real attempt body) with a child that
    writes NOTHING: the heartbeat column must advance (the coarse reclaim must
    not fire on a live executor) while the work mark must NOT.
    """
    from services import archive_db

    job_id = "proof-wedged-heartbeat"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    archive_db.execute("DELETE FROM archive_jobs WHERE id=?", (job_id,))
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " max_attempts, created_at, updated_at, heartbeat, work_heartbeat, worker_pid)"
        " VALUES (?,?,?,?,'running',0,3,?,?,?,?,?)",
        (job_id, "transcribe", "twitch", "wedged", now, now, now, now, os.getpid()),
    )
    before = dict(archive_db.query("SELECT * FROM archive_jobs WHERE id=?", (job_id,))[0])
    try:
        monkeypatch.setattr(at, "_FETCH_HEARTBEAT_INTERVAL_S", 0.2)
        monkeypatch.setattr(at, "_FETCH_POLL_S", 0.05)
        monkeypatch.setattr(at, "_FETCH_STALL_WINDOW_S", 60.0)
        # 600 s, not 10 s: the ceiling must not be the thing that ends this
        # attempt. Measured 2026-11-09 on this box at 97.7 % with the pressure
        # guard closed: booting the child's interpreter alone took longer than
        # 10 s, the fetch ceiling fired instead of the watchdog's touch, and the
        # arm went RED asserting the work mark of a row whose attempt had been
        # ended by the ceiling — a verdict about the box, not about the code.
        monkeypatch.setattr(at, "_fetch_timeout_s", lambda *_a, **_k: 600.0)
        monkeypatch.setattr(at, "_video_duration_sec", lambda *_a, **_k: 600.0)
        monkeypatch.setattr(at, "_resolve_remote_playback",
                            lambda *_a, **_k: ("http://fake/x.m3u8", {}))
        monkeypatch.setattr(
            at, "_fetch_audio_cmd",
            lambda ffmpeg, url, headers, out_audio, start_s=0.0: [
                # 6 s, not 1.2 s: at least one 0.2 s tick must land even if this
                # box starves the parent thread for a second — the arm asserts
                # that the tick TOUCHED the heartbeat, so the tick has to exist.
                sys.executable, "-c", "import time; time.sleep(6.0)"
            ],
        )
        outdir = tmp_path / "vodrip-transcribe-twitch-wedged"
        outdir.mkdir(parents=True, exist_ok=True)

        # The child writes NOTHING; the attempt ends however it ends (the pull
        # produced no audio, so the finalize refuses it). What matters is what
        # the ROW recorded while the watchdog was ticking.
        try:
            at._fetch_into_parts("twitch", "wedged", None, tmp_path / "audio.flac",
                                 outdir, job_id)
        except Exception as _swallowed:  # noqa: BLE001 - the assertion is about the row
            log.debug("fetch raised as expected: %s", _swallowed)

        after = dict(archive_db.query("SELECT * FROM archive_jobs WHERE id=?", (job_id,))[0])
        assert after["heartbeat"] > before["heartbeat"], (
            "the watchdog never touched the row: the coarse reclaim would fire "
            "mid-fetch")
        assert after["work_heartbeat"] == before["work_heartbeat"], (
            "a pull that delivered NOTHING advanced the work mark: the cap will "
            "count a wedged row as a working one (work_heartbeat %r -> %r)"
            % (before["work_heartbeat"], after["work_heartbeat"]))
    finally:
        archive_db.execute("DELETE FROM archive_jobs WHERE id=?", (job_id,))


def test_a_stall_aborts_the_attempt_and_the_row_keeps_its_partial(monkeypatch, tmp_path):
    """(c) The STALL WINDOW, asserted on the row: aborted, partial kept,
    attempts+1, next_retry_at set.

    RED before the fix: the same trickle survived to the whole-attempt ceiling,
    so the row's error said "hit its 8s ceiling" (or nothing at all) instead of
    a stall verdict — the trickle owned the only fetch slot.

    Driven through `_process_job` (the scheduler's job body), not by reading
    source: the observable is the archive_jobs row and the audio already on
    disk. The part on disk is a REAL FLAC (a previous attempt's prefix), which
    is what the resume path measures — the trickling attempt appends its own
    part, and the stall must leave the prefix in place.
    """
    from services import archive_db

    job_id = "proof-stall-row"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    archive_db.execute("DELETE FROM archive_jobs WHERE id=?", (job_id,))
    archive_db.execute(
        "INSERT INTO archive_jobs (id, kind, platform, video_id, status, attempts,"
        " max_attempts, created_at, updated_at, heartbeat, work_heartbeat, worker_pid)"
        " VALUES (?,?,?,?,'running',0,3,?,?,?,?,?)",
        (job_id, "transcribe", "twitch", "stallvid", now, now, now, now, os.getpid()),
    )
    try:
        # Hermetic seams: no network, no ASR lane, no look-ahead for other
        # rows the shared test DB may still hold.
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(at, "_job_engine", lambda *_a, **_k: "parakeet")
        monkeypatch.setattr(at, "_prefetch_next_row", lambda *_a, **_k: None, raising=False)
        monkeypatch.setattr(
            at, "_resolve_remote_playback", lambda *_a, **_k: ("http://fake/x.m3u8", {})
        )
        monkeypatch.setattr(at, "_video_duration_sec", lambda *_a, **_k: 0.0)
        # The window is what must fire, so the WHOLE-ATTEMPT ceiling is moved out
        # of the race. Measured 2026-11-09 on this box at 97.7 %: with an 8 s
        # ceiling the child's interpreter could still be booting when the ceiling
        # fired, and the row's error said "hit its 8s ceiling" — the arm then
        # failed on the box's scheduling while the stall predicate was fine.
        monkeypatch.setattr(at, "_FETCH_STALL_WINDOW_S", 20.0, raising=False)
        monkeypatch.setattr(at, "_fetch_timeout_s", lambda *_a, **_k: 600.0)
        trickle = (
            "import sys,time\n"
            "f=open(sys.argv[1],'ab')\n"
            "for _ in range(3600):\n"
            "    f.write(b'x'); f.flush(); time.sleep(0.1)\n"
        )
        monkeypatch.setattr(
            at, "_fetch_audio_cmd",
            lambda ffmpeg, url, headers, out_audio, start_s=0.0: [
                sys.executable, "-c", trickle, str(out_audio)
            ],
        )

        # The prefix a previous attempt already pulled: 6 s of real audio.
        outdir = tmp_path / "vodrip-transcribe-twitch-stallvid"
        outdir.mkdir(parents=True, exist_ok=True)
        prefix = _make_flac(outdir / "part-0001.flac", 6.0)

        at._process_job(
            {"id": job_id, "kind": "transcribe", "platform": "twitch",
             "video_id": "stallvid"}
        )

        row = archive_db.query(
            "SELECT * FROM archive_jobs WHERE id=?", (job_id,)
        )[0]
        assert "stalled" in (row["error"] or ""), dict(row)
        assert int(row["attempts"]) == 1, f"the stall did not charge an attempt: {dict(row)}"
        assert row["next_retry_at"], f"the stall set no backoff: {dict(row)}"
        stalls = row["stall_count"] if "stall_count" in row.keys() else 0
        assert int(stalls or 0) == 1, dict(row)
        assert row["status"] == "queued", dict(row)

        assert prefix.is_file(), (
            "the partial audio was deleted — the next attempt would restart "
            "from zero"
        )
        kept = at._flac_seconds(prefix)
        assert kept > 5.0, f"the kept prefix is not usable audio ({kept:.1f}s)"
    finally:
        archive_db.execute("DELETE FROM archive_jobs WHERE id=?", (job_id,))


def test_flac_length_is_measured_once_per_file(tmp_path, monkeypatch):
    """The stutter of 2026-11-09 was a FULL DECODE of the audio parts.

    Measured on this box (stutter DMs dm-55255b12d28d264f5849 and
    dm-387edd8dd4e0c3d74d0f, ``io 24.4`` and ``32.4 MB/s`` over the
    worker_server tree): ``ffmpeg -f null -`` reading
    ``part-0001.flac`` at 38-52 MB/s for seconds at a time, repeatedly,
    because ``_flac_seconds`` runs once per part in ``_fetch_resume_offset``
    AND once per part again in ``_finalize_fetch_parts``, on every attempt.
    On a 262.9 MB part the decode took 7 515 ms; the cached answer took
    0.50 ms for the identical length.

    The cache is keyed on (size, mtime_ns) of the file, so it may only ever
    ADD a hit for an unchanged file. The second half of this test proves the
    entitlement is spent when the file changes.
    """
    part = tmp_path / "part-0001.flac"
    _make_flac(part, 4.0)

    calls = {"n": 0}
    real_run = at.hidden_spawn.run

    def _counting_run(argv, **kwargs):
        if "-f" in argv and "null" in argv:
            calls["n"] += 1
        return real_run(argv, **kwargs)

    monkeypatch.setattr(at.hidden_spawn, "run", _counting_run)

    first = at._flac_seconds(part)
    assert first == pytest.approx(4.0, abs=0.3), first
    assert calls["n"] == 1, "the first measurement must come from the decode"
    assert part.with_name(part.name + ".secs").is_file(), "no sidecar was written"

    second = at._flac_seconds(part)
    assert second == first, "the cached answer changed the measured length"
    assert calls["n"] == 1, "an unchanged file was decoded again"

    # A changed file must NOT inherit the old length.
    part.write_bytes(part.read_bytes()[: part.stat().st_size // 2])
    third = at._flac_seconds(part)
    assert calls["n"] == 2, "a changed file must be re-measured"
    assert third < first, f"a truncated part still measured {third:.2f}s"


def test_a_part_frozen_while_another_grows_is_not_a_stall():
    """(c') The watchdog judges the PART SET the heartbeat stamps from.

    MEASURED DEFECT (live archive, 2026-11-09): ``transcribe-kick-b188ee68``
    kept ``part-0001.flac`` frozen at 365 953 024 B from 22:11 while
    ``part-0002.flac`` grew beside it. The heartbeat summed `part-*.flac`, so
    ``progress`` advanced 0.7642 -> 0.7938 at 22:14:25; the watchdog read ONE
    file and saw 0 B, and at 22:15:53 it returned 82.6 % of the row's audio
    (19 435 s, still on disk) to the queue, charged an attempt and a 15 min
    backoff. A frozen part beside a growing one is progress — nothing in the
    SET grew is what a stall means.

    Real files, a real child, the real `_run_fetch_child`: `part-0001.flac` is
    never written and `part-0002.flac` is written at 64 KB/s against a 1.5 s
    window and the 16 928 B/s floor, so only the aggregate can keep the pull
    alive. RED before the fix: the single-file probe killed it at ~1.9 s.
    """
    tmp = Path(tempfile.mkdtemp(prefix="vodrip-fetch-two-parts-"))
    frozen = tmp / "part-0001.flac"
    frozen.write_bytes(b"x" * 4096)          # the prefix this attempt resumes beside
    growing = tmp / "part-0002.flac"
    growing.write_bytes(b"")
    writer = [
        sys.executable, "-c",
        "import sys,time\n"
        f"p={str(growing)!r}\n"
        "f=open(p,'ab')\n"
        "for _ in range(20):\n"
        "    f.write(b'x'*16384); f.flush(); time.sleep(0.25)\n",
    ]
    started = time.monotonic()
    rc, _err = at._run_fetch_child(writer, 120.0, watch_path=frozen, stall_s=1.5)
    elapsed = time.monotonic() - started
    assert rc == 0, "a pull writing part-0002 was killed because part-0001 was frozen"
    assert elapsed > 3.0, (
        f"the pull ended in {elapsed:.1f}s — it never outlived the 1.5 s window, "
        "so nothing about the aggregate was proven"
    )
    assert frozen.stat().st_size == 4096, "the frozen part was written by the pull"
    assert growing.stat().st_size >= 64 * 1024, "the writer delivered nothing"

    # The other half of the law: the SAME aggregate that grew nothing IS dead.
    silent = Path(tempfile.mkdtemp(prefix="vodrip-fetch-dead-set-"))
    dead_a = silent / "part-0001.flac"
    dead_a.write_bytes(b"x" * 4096)
    (silent / "part-0002.flac").write_bytes(b"x" * 4096)
    started = time.monotonic()
    with pytest.raises(at._FetchStalled):
        at._run_fetch_child(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            600.0, watch_path=dead_a, stall_s=0.6,
        )
    assert time.monotonic() - started < 15.0, "a dead part set lived past its window"


def test_a_cleanly_closed_part_answers_from_its_header_without_decoding(tmp_path, monkeypatch):
    """The part ffmpeg JUST closed is measured from its header, never decoded.

    MEASURED before (2026-11-10, the biggest part on this box,
    `part-0006.flac` = 476.9 MB): `_flac_seconds_probe` decoded it — 11.45 s
    wall, 475.9 MB read, 14 527 ops at 32.8 KB/op = 41.6 MB/s. That is the
    same burst class the stutter DMs name (`watcher dm-10ccd2aac...`: 27.4 MB/s
    on this tree), and it was paid on EVERY cleanly finished attempt for bytes
    the pull itself had just written. After: `ffprobe format=duration` reads
    STREAMINFO — measured 0.06 s, 0 MB read, 0 ops.
    """
    part = _make_flac(tmp_path / "part-0001.flac", 20.0)

    def _no_decode(*_a, **_k):
        raise AssertionError(
            "a cleanly closed part was decoded: the header already answers"
        )

    monkeypatch.setattr(at, "_flac_seconds_probe", _no_decode)
    seconds, answered = at._clean_part_seconds(part, max_seconds=0.0)
    assert answered is True
    assert 19.0 <= seconds <= 21.0, f"header answered {seconds}s for a 20 s part"
    assert at._flac_seconds_cached(part) is not None, (
        "the header value must land in the probe's own sidecar, so the next "
        "read of an unchanged part is free too"
    )


def test_a_killed_part_has_no_header_and_still_decodes(tmp_path, monkeypatch):
    """The PRODUCTION killed shape: ffmpeg SIGKILLed mid-write leaves no header.

    Measured before writing this arm (2026-11-10, this box): a `part-0001.flac`
    whose ffmpeg was killed at 1 835 008 B answers `_probe_duration_sec` =
    None — the FLAC muxer writes `STREAMINFO total_samples=0` at open and seeks
    back only on a clean close — so the header path cannot be taken and the
    decode decides (313.49 s, answered True on that file). That is why the
    header is trustworthy for a part ffmpeg exited 0 on and useless for every
    other one; the caller places this probe after `returncode != 0 -> raise`.

    A file truncated AFTER a clean close is a different shape and keeps its
    header, and NO header bound can refuse it: the header equals what ffmpeg
    wrote, which is <= the row's own length by construction. That shape is
    refused by the CALLER's precondition (a clean 0 on this very part), not by
    `max_seconds`; `max_seconds` only rejects a header longer than the whole
    row (`test_a_header_longer_than_the_row_cannot_describe_the_part`).
    """
    out = tmp_path / "part-0001.flac"
    ffmpeg = at._resolve_ffmpeg_exe()
    proc = sp.Popen(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:sample_rate=16000", "-ac", "1", "-ar", "16000",
         "-sample_fmt", "s16", "-c:a", "flac", "-f", "flac", str(out)],
        stdout=sp.DEVNULL, stderr=sp.DEVNULL,
     **no_window_kwargs(),)
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and (
            not out.exists() or out.stat().st_size < 400_000
        ):
            time.sleep(0.05)
    finally:
        proc.kill()
        proc.wait(timeout=30)
    assert out.exists() and out.stat().st_size > 0, "the killed pull wrote nothing"
    assert at._probe_duration_sec(str(out)) in (None, 0.0), (
        "a killed ffmpeg must leave STREAMINFO at 0/N/A — if it ever closes the "
        "header on kill, this probe must go back behind a clean-exit check"
    )

    calls = []

    def _decode(path):
        calls.append(path)
        return 7.5, True

    monkeypatch.setattr(at, "_flac_seconds_probe", _decode)
    seconds, answered = at._clean_part_seconds(out, max_seconds=0.0)
    assert calls == [out], "a part with no usable header must reach the decode"
    assert (seconds, answered) == (7.5, True)


def test_a_header_longer_than_the_row_cannot_describe_the_part(tmp_path, monkeypatch):
    """The bound: a header above the VOD's own length falls back to the decode."""
    part = _make_flac(tmp_path / "part-0001.flac", 20.0)
    calls = []

    def _decode(path):
        calls.append(path)
        return 18.0, True

    monkeypatch.setattr(at, "_flac_seconds_probe", _decode)
    seconds, answered = at._clean_part_seconds(part, max_seconds=6.0)
    assert calls == [part], "a 20 s header for a 6 s row must not be trusted"
    assert (seconds, answered) == (18.0, True)


def test_a_header_probe_that_raises_falls_through_to_the_decode(tmp_path, monkeypatch):
    """An unmeasurable header is a FALLBACK, not a failed fetch.

    `_probe_duration_sec` wraps ffmpeg in `hidden_spawn.run(..., timeout=60)` (a
    plain `subprocess.run`, so `TimeoutExpired` is not an OSError) and
    `_resolve_ffmpeg_exe` can raise RuntimeError; neither is caught by the
    helper. Before this guard the exception escaped `_clean_part_seconds` and
    failed the whole attempt on a part the pre-patch path decoded fine.
    """
    part = tmp_path / "part-0001.flac"
    part.write_bytes(b"fLaC" + b"\0" * 8192)

    def _boom(_path):
        raise sp.TimeoutExpired(cmd="ffprobe", timeout=60.0)

    monkeypatch.setattr(at, "_probe_duration_sec", _boom)
    measured = []
    monkeypatch.setattr(
        at, "_flac_seconds_probe", lambda p: (measured.append(p) or (12.5, True))
    )
    assert at._clean_part_seconds(part, max_seconds=600.0) == (12.5, True)
    assert measured == [part], "the decode must be the fallback"


# --- the resume log itself: a retry must not truncate what is done ----------

def test_manifest_header_rewrite_keeps_completed_entries(tmp_path, monkeypatch):
    """A RETRY MUST RESUME, NOT RESTART.

    MEASURED 2026-11-13 (STUTTER DM dm-aea81b1d8c98a221138f): every job run
    calls `_write_manifest_header`, and it opened the manifest with "w". Live
    on row `transcribe-twitch-2923366615` at attempts=2 / progress 0.9 the
    manifest held ONE line — the header, zero entries — so `_resume_plan`
    answered `range(len(chunks))` and the 618 MB `audio.flac` was decoded from
    byte 0 again, then every ASR chunk redone. The full-file decode IS the
    40 MB/s the watcher measured on this tree.

    RED ARM: restore `open(path, "w")` without replaying `kept` and this fails
    on `entries == {0, 1}`.
    """
    import services.archive_transcribe as at

    monkeypatch.setattr(at, "_asr_model_name", lambda: "m1")
    path = tmp_path / "m.jsonl"
    chunks = [(0.0, 10.0), (10.0, 20.0), (20.0, 30.0)]

    at._write_manifest_header(path, chunks, engine="parakeet")
    at._append_manifest_entry(path, 0, 0, 5)
    at._append_manifest_entry(path, 1, 5, 5)

    # The retry's unconditional header write.
    at._write_manifest_header(path, chunks, engine="parakeet")

    header, entries = at._read_manifest(path)
    assert header is not None
    assert [tuple(c) for c in header["chunks"]] == chunks
    assert sorted(entries) == [0, 1], f"resume entries were truncated: {entries}"

    # Rows exist for the finished prefix, so only the last chunk is missing.
    missing, _ = at._resume_plan(chunks, header, entries, set(range(10)), engine="parakeet")
    assert missing == [2], f"a resumed run must redo only the unfinished chunk: {missing}"


def test_manifest_header_rewrite_drops_entries_when_the_plan_changed(tmp_path, monkeypatch):
    """A changed plan invalidates the entries — redo rather than splice.

    The negative control for the fix above: keeping entries whose chunk
    indices now describe different audio would write rows for the wrong
    seconds, so the writer must drop them.
    """
    import services.archive_transcribe as at

    monkeypatch.setattr(at, "_asr_model_name", lambda: "m1")
    path = tmp_path / "m.jsonl"
    at._write_manifest_header(path, [(0.0, 10.0), (10.0, 20.0)], engine="parakeet")
    at._append_manifest_entry(path, 0, 0, 5)

    at._write_manifest_header(path, [(0.0, 10.0), (10.0, 40.0)], engine="parakeet")
    _header, entries = at._read_manifest(path)
    assert entries == {}, f"a changed plan must drop stale entries: {entries}"


# --- the decode itself: a resume must not read the prefix it already has ---

def test_resume_decodes_only_the_missing_span(tmp_path, monkeypatch):
    """A resumed attempt must DECODE FROM THE FIRST MISSING CHUNK, not byte 0.

    MEASURED 2026-11-13 (dm-aea81b1d8c98a221138f): row
    `transcribe-twitch-2923366615` at attempts=2 / progress 0.9 re-decoded its
    617 967 049 B `audio.flac` from the start (43 % of one core, ~40 MB/s).

    The plan is taken from the manifest header, so this test asserts the two
    things that make the saving real: `_decode_to_shards` is called with a
    non-zero `start_sec`, and the VAD pass does not run at all.
    """
    import services.archive_transcribe as at

    # The header must record the SAME model/engine the run will compute, or
    # `_resume_plan` (correctly) rejects it as a different plan.
    monkeypatch.setattr(at, "_asr_model_name", lambda: "m1")
    monkeypatch.setattr(at, "_job_engine", lambda language: "parakeet")

    chunks = [(0.0, 10.0), (10.0, 20.0), (20.0, 30.0)]
    manifest = tmp_path / "m.jsonl"
    at._write_manifest_header(manifest, chunks, engine="parakeet")
    at._append_manifest_entry(manifest, 0, 0, 5)
    at._append_manifest_entry(manifest, 1, 5, 5)

    calls = {"start_sec": [], "vad": 0, "sharded_audio": None}

    def _fake_decode(path, ffmpeg_bin=None, shard_sec=None, out_dir=None, start_sec=0.0):
        calls["start_sec"].append(start_sec)
        # One shard of silence from the requested offset, written the way the
        # real decoder names its files (absolute shard number).
        idx = int(start_sec // shard_sec)
        raw = b"\0\0" * int(shard_sec * at.SAMPLE_RATE)
        (tmp_path / f"shard_{idx:06d}.i16").write_bytes(raw)
        yield (idx * shard_sec, __import__("numpy").zeros(int(shard_sec * at.SAMPLE_RATE), dtype="float32"))

    class _NoVad:
        def __init__(self, *a, **k):
            calls["vad"] += 1

        def push(self, *a, **k):
            raise AssertionError("the VAD pass must not run when the plan is known")

        def finish(self, *a, **k):
            raise AssertionError("the VAD pass must not run when the plan is known")

    monkeypatch.setattr(at, "_manifest_path", lambda p, v: manifest)
    monkeypatch.setattr(at, "archive_db", type("X", (), {
        "transcript_for": staticmethod(lambda p, v, raw=False: [{"seg_idx": i} for i in range(10)]),
    }))
    monkeypatch.setattr(at, "_decode_to_shards", _fake_decode)
    monkeypatch.setattr(at, "_ShardVadStream", _NoVad)
    monkeypatch.setattr(at, "_shard_seconds", lambda: 10.0)
    # Stop right after the plan/decode decision: the ASR engine is not under
    # test here and must not load a model.
    def _stop(*a, **k):
        raise _StopAfterDecode()

    monkeypatch.setattr(at, "_parakeet_model", _stop)

    with __import__("pytest").raises(_StopAfterDecode):
        at._transcribe_audio_source(
            "twitch", "999", str(tmp_path / "audio.flac"), None,
            None, None, 0.0, sharded=True, shard_dir=tmp_path,
        )

    assert calls["start_sec"] == [20.0], (
        f"a resumed decode must start at the first MISSING chunk (20 s), got "
        f"{calls['start_sec']}"
    )
    assert calls["vad"] == 0, "the plan came from the manifest; VAD must not re-plan"


class _StopAfterDecode(Exception):
    """Sentinel: the decode decision is what this test asserts."""


def test_suffix_decoded_shards_answer_absolute_windows_exactly(tmp_path):
    """A suffix decode must not shift or truncate a single sample.

    The resume path decodes from the first missing chunk, so shard 0 of the
    file list is NOT media shard 0. `_ShardedAudio` keeps the absolute index
    through `first_shard_index`; a window outside the decoded span answers
    SILENCE OF THE RIGHT LENGTH (an empty array would shift every later
    sample and silently mistime the transcript), and a window that straddles
    two shards is exact.
    """
    import numpy as np

    import services.archive_transcribe as at

    shard_sec = 2.0
    sps = int(shard_sec * at.SAMPLE_RATE)
    # Media shards 3 and 4 only — as if the decode started at 6.0 s.
    for name, val in ((3, 1000), (4, 2000)):
        np.full(sps, val, dtype=np.int16).tofile(tmp_path / f"shard_{name:06d}.i16")
    files = sorted(tmp_path.glob("shard_*.i16"))
    audio = at._ShardedAudio(
        files, shard_sec, first_shard_index=3, total_samples=10 * sps
    )

    def n(sec):
        return int(sec * at.SAMPLE_RATE)

    before = audio.read(0.0, 2.0)          # media shard 0: never decoded
    assert before.size == n(2.0), "an undecoded window must be padded, not dropped"
    assert float(np.abs(before).max()) == 0.0

    inside = audio.read(6.5, 8.0)          # inside media shard 3
    assert inside.size == n(1.5)
    assert abs(float(inside[0]) - 1000 / 32768) < 1e-6

    later = audio.read(9.0, 10.0)          # media shard 4
    assert later.size == n(1.0)
    assert abs(float(later[0]) - 2000 / 32768) < 1e-6

    straddle = audio.read(7.5, 8.5)        # shard 3 -> shard 4 boundary
    assert straddle.size == n(1.0)
    assert abs(float(straddle[0]) - 1000 / 32768) < 1e-6, "first half is shard 3"
    assert abs(float(straddle[-1]) - 2000 / 32768) < 1e-6, "last sample is shard 4"




def test_the_join_stores_its_length_under_its_OWN_name(tmp_path, monkeypatch):
    """A finished pull is measured ONCE, and never re-decoded on later attempts.

    MEASURED 2026-11-15 on this box, the 1 618.9 MB join of the 8-part
    171 341 s row: the full decode cost 76.46 s to answer 96 255.216 s, and
    the (size, mtime_ns) sidecar answers the SAME number in 0.16 s (476.7x).
    `_finalize_fetch_parts` runs once per completed pull; the reuse branch runs
    on EVERY later attempt that finds it — 13 rows in `archive_jobs` were
    sitting exactly there, queued, when this was measured.

    RED before the fix: the single-part path renamed `part-0001.flac` to
    `audio.flac`, and the sidecar — keyed on the NAME — stayed behind, so the
    next attempt decoded the renamed file from zero.
    """
    # Captured ONCE, before any iteration patches it: re-reading it inside the
    # loop wraps the wrapper and recurses.
    real_run = at.hidden_spawn.run
    for label, parts, expect in (("multi", (3.0, 2.0), 5.0), ("single", (4.0,), 4.0)):
        outdir = tmp_path / label
        outdir.mkdir()
        for n, secs in enumerate(parts, start=1):
            _make_flac(outdir / f"part-{n:04d}.flac", secs)
        final = outdir / at._FETCH_FINAL_NAME
        at._finalize_fetch_parts(outdir, final)

        decodes = {"n": 0}

        def _counting_run(argv, **kwargs):
            if "-f" in argv and "null" in argv:
                decodes["n"] += 1
            return real_run(argv, **kwargs)

        monkeypatch.setattr(at.hidden_spawn, "run", _counting_run)

        seconds, answered = at._flac_seconds_probe(final)

        assert answered is True
        assert seconds == pytest.approx(expect, abs=0.5), (
            f"{label}: the cache must hold the join's real length"
        )
        assert decodes["n"] == 0, (
            f"{label}: the reuse path decoded the finished pull again — that is "
            "the repeat work this change removes"
        )


def test_a_truncated_finished_pull_is_not_trusted_as_complete(tmp_path):
    """Quality guard on the same branch: a chopped `audio.flac` is not reused.

    A file truncated AFTER a clean close keeps its full `STREAMINFO`, so the
    length must come from what is really on disk. The sidecar is keyed on
    (size, mtime_ns), so the truncation MISSES the cache and forces a decode
    that reports the real, shorter length — which is what stops a truncated
    transcript reaching the ASR.
    """
    outdir = tmp_path / "chopped"
    outdir.mkdir()
    _make_flac(outdir / "part-0001.flac", 12.0)
    final = outdir / at._FETCH_FINAL_NAME
    at._finalize_fetch_parts(outdir, final)
    good, _ = at._flac_seconds_probe(final)
    assert good == pytest.approx(12.0, abs=0.3)

    data = final.read_bytes()
    final.write_bytes(data[: int(len(data) * 0.5)])

    after, answered = at._flac_seconds_probe(final)
    assert answered is True
    assert after < good - 1.0, (
        "a chopped finished pull must measure SHORTER — reading its header "
        "would call it complete and lose the missing half of the transcript"
    )
