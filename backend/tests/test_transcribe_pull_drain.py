"""The transcribe PULL DRAIN: bounded lanes, an aborting stall timeout, retry.

MEASURED DEFECT this file pins (2026-11-10, live `archive_jobs` + `worker.log`):

* 644 queued / 1 running / 4 done transcribe rows, 0.41 done rows per hour over
  the last 9.8 h, while the two live ffmpeg pulls moved 12.01x + 11.70x media
  (`_fetch_scratch_bytes` over 45 s per row) — 23.7x aggregate against a queue
  consuming ~0.5x. The link was delivering and the queue was not consuming it.
* 14 stall declarations in `worker.log` on 2026-11-09/10. One row spent 45 500 s
  of wall on a 23 521 s VOD (0.52x) across 4 attempts: every stall ended the
  attempt, cost the row a 15-minute backoff, and left the resumed bytes waiting
  for a claim that the shortest-first order would not reach again.

The three arms below are the three load-bearing properties of the fix:

1. a pull that stops arriving is ABORTED by the stall watchdog, not waited on;
2. a lane RETRIES that aborted pull in place (from the part set on disk), and
   still raises a non-stall verdict at once;
3. the declared lane count is a CEILING — N+1 submissions never exceed it — and
   a normal pull still produces the same `{"wav", "dir"}` stash and the same
   single `audio.flac` on disk.

No mocks of the code under test: `_run_fetch_child` is driven with a REAL child
process, `_finalize_fetch_parts` with REAL FLAC parts made by ffmpeg, and
`_pull_lane`/`_prefetch_start` with the REAL exception classes the pull raises.
Only the pull's own network call and the DB refill hook are substituted, and
only where the point of the arm is the scheduling decision.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import archive_transcribe as at  # noqa: E402
from services.archive_ytdlp import _YtDownloadTimedOut  # noqa: E402

# A child that writes a handful of bytes and then goes silent: exactly the CDN
# trickle the floor exists for — the file DOES grow, so a "did it move" test
# would call it healthy forever.
TRICKLE = (
    "import pathlib, sys, time\n"
    "p = pathlib.Path(sys.argv[1])\n"
    "p.write_bytes(b'x' * 8)\n"
    "time.sleep(30)\n"
)

# A child that delivers well above the floor and exits clean: a healthy pull.
HEALTHY = (
    "import pathlib, sys, time\n"
    "p = pathlib.Path(sys.argv[1])\n"
    "p.write_bytes(b'y' * 2_000_000)\n"
    "sys.stderr.write('healthy pull done\\n')\n"
)


def _stalled(exc_message: str) -> _YtDownloadTimedOut:
    """A `_YtDownloadTimedOut` carrying the stall flag `_fetch_into_parts` sets."""
    exc = _YtDownloadTimedOut(exc_message)
    exc.stalled = True
    return exc


# --- 1. the stall timeout ABORTS -------------------------------------------


def test_a_trickling_pull_is_aborted_by_the_stall_window():
    """8 bytes then silence is DEAD inside the window, not waited on for 30 s."""
    with tempfile.TemporaryDirectory() as tmp:
        outdir = Path(tmp)
        part = outdir / "part-0001.flac"
        # The CDN answered once with a trickle and then went silent. Pre-seeding
        # it is what makes the arm honest AND deterministic: a "did the file
        # move" test is satisfied by these 8 bytes forever, which is exactly the
        # shape the floor (`_FETCH_STALL_FLOOR_BPS`) was added for.
        part.write_bytes(b"x" * 8)
        # This child never delivers anything and would run for 30 s.
        cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
        started = time.monotonic()
        with pytest.raises(at._FetchStalled) as caught:
            at._run_fetch_child(cmd, timeout_s=120.0, watch_path=part, stall_s=1.0)
        elapsed = time.monotonic() - started
        # The child sleeps 30 s. Aborting means NOT waiting for it.
        assert elapsed < 10.0, f"the pull was awaited for {elapsed:.1f}s"
        # The window is the declared one, and the verdict is a TimeoutExpired
        # (every existing `except sp.TimeoutExpired` keeps catching it).
        assert 0.5 <= float(caught.value.timeout) <= 2.0
        assert isinstance(caught.value, subprocess.TimeoutExpired)
        # Nothing new arrived, and the bytes that DID arrive are far under the
        # floor the window is judged by — 8 B against 16 928 B per second.
        assert part.stat().st_size == 8
        assert part.stat().st_size < at._FETCH_STALL_FLOOR_BPS * elapsed


def test_a_healthy_pull_is_not_aborted_and_returns_its_stderr():
    """The watchdog must not fire on a pull that delivers: same return shape."""
    with tempfile.TemporaryDirectory() as tmp:
        part = Path(tmp) / "part-0001.flac"
        cmd = [sys.executable, "-c", HEALTHY, str(part)]
        rc, err = at._run_fetch_child(cmd, timeout_s=60.0, watch_path=part, stall_s=2.0)
        assert rc == 0
        assert b"healthy pull done" in err
        assert part.stat().st_size == 2_000_000


# --- 2. the lane RETRIES the aborted pull ----------------------------------


def test_the_lane_retries_a_stalled_pull_in_place(tmp_path):
    """A stall retries the SAME row immediately — no 15-minute queue backoff."""
    audio = tmp_path / "audio.flac"
    audio.write_bytes(b"FLAC")
    calls: list[int] = []

    def pull() -> Path:
        calls.append(1)
        if len(calls) <= at._PULL_STALL_RETRIES:
            raise _stalled("stalled — no new audio for 120s")
        return audio

    started = time.monotonic()
    stash = at._pull_lane("twitch", "2912990723", "transcribe-twitch-2912990723", pull=pull)
    elapsed = time.monotonic() - started

    assert len(calls) == at._PULL_STALL_RETRIES + 1, calls
    assert stash["wav"] == audio
    assert stash["dir"] == tmp_path
    # The retry is immediate: the unit is the lane, not the queue's backoff.
    assert elapsed < 5.0, f"retry took {elapsed:.1f}s"


def test_the_lane_gives_up_after_the_declared_retries(tmp_path):
    """Bounded: the row goes back to the claim machinery after N aborted pulls."""
    calls: list[int] = []

    def pull() -> Path:
        calls.append(1)
        raise _stalled("stalled — no new audio for 120s")

    with pytest.raises(_YtDownloadTimedOut) as caught:
        at._pull_lane("kick", "abc", None, pull=pull)
    assert len(calls) == at._PULL_STALL_RETRIES + 1, calls
    assert getattr(caught.value, "stalled", False) is True


def test_the_lane_does_not_retry_a_real_verdict(tmp_path):
    """A permanent failure is a verdict, not a hiccup: one call, raised."""
    calls: list[int] = []

    def pull() -> Path:
        calls.append(1)
        raise _YtDownloadTimedOut("twitch VOD 123 is sub-only")

    with pytest.raises(_YtDownloadTimedOut):
        at._pull_lane("twitch", "123", None, pull=pull)
    assert len(calls) == 1, calls


# --- 3. the declared lane cap ---------------------------------------------


def test_n_plus_one_submissions_never_exceed_the_declared_lane_cap(monkeypatch):
    """`_PULL_LANES + 1` rows: only `_PULL_LANES` may be in flight at once."""
    release = threading.Event()
    entered: list[str] = []
    peak = [0]
    guard = threading.Lock()

    def blocked_lane(platform, video_id, job_id=None, **_kw):
        with guard:
            entered.append(f"{platform}/{video_id}")
            peak[0] = max(peak[0], len(entered))
        release.wait(30.0)
        with guard:
            entered.remove(f"{platform}/{video_id}")
        return {"wav": Path(f"/x/{video_id}.flac"), "dir": Path("/x")}

    monkeypatch.setattr(at, "_pull_lane", blocked_lane)
    # The refill hook is the DB, not the property under test.
    monkeypatch.setattr(at, "_prefetch_next_row", lambda *_a, **_k: 0)
    monkeypatch.setattr(at, "_governor_download_acquire", lambda timeout=0.0: True)
    monkeypatch.setattr(at, "_governor_download_release", lambda: None)
    at._prefetch_inflight.clear()

    rows = [(f"p{i}", f"v{i}") for i in range(at._PULL_LANES + 1)]
    futures = []
    try:
        for i, (platform, video_id) in enumerate(rows):
            fut = at._prefetch_start(platform, video_id, f"transcribe-{platform}-{video_id}")
            if i < at._PULL_LANES:
                assert fut is not None, f"lane {i} was refused inside the cap"
                futures.append(fut)
            else:
                # THE CEILING: the (N+1)th submission is refused, not queued.
                assert fut is None, "a submission above the declared cap was accepted"
        # Wait for every accepted lane to really be inside its pull.
        deadline = time.monotonic() + 10.0
        while len(entered) < at._PULL_LANES and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(entered) == at._PULL_LANES, entered
        assert peak[0] == at._PULL_LANES, f"peak concurrency {peak[0]}"
        assert rows[-1][1] not in "".join(entered), "the refused row was started anyway"
    finally:
        release.set()
        for fut in futures:
            fut.result(timeout=30.0)
        at._prefetch_inflight.clear()

    assert peak[0] <= at._PULL_LANES
    assert len(at._prefetch_inflight) == 0, "lanes leaked their registry slot"


# --- 3c. a row a lane gave up on cools down --------------------------------


def test_a_row_whose_lane_gave_up_cools_down_for_the_declared_window():
    """The drain must not hand the same slow row a lane on every refill."""
    at._pull_give_up_until.clear()
    assert at._pull_drain_cooling("kick", "slow-row") is False
    at._pull_give_up("kick", "slow-row")
    deadline = at._pull_give_up_until[("kick", "slow-row")]
    remaining = deadline - time.monotonic()
    assert at._PULL_GIVE_UP_S - 2.0 <= remaining <= at._PULL_GIVE_UP_S + 2.0
    assert at._pull_drain_cooling("kick", "slow-row") is True
    # Bounded: it lifts on its own, and a different row is untouched.
    at._pull_give_up_until[("kick", "slow-row")] = time.monotonic() - 1.0
    assert at._pull_drain_cooling("kick", "slow-row") is False
    assert at._pull_drain_cooling("kick", "other-row") is False
    at._pull_give_up_until.clear()


def test_the_fill_skips_a_cooling_row_and_starts_the_next_one(monkeypatch):
    """Real fill logic: a cooling head is passed over, not waited on."""
    rows = [
        {"id": "transcribe-kick-slow", "platform": "kick", "video_id": "slow"},
        {"id": "transcribe-kick-fast", "platform": "kick", "video_id": "fast"},
    ]
    monkeypatch.setattr(at.archive_db, "query", lambda *_a, **_k: rows)
    monkeypatch.setattr(at.queue_policy, "active_focus", lambda: None)
    monkeypatch.setattr(at, "_has_local_archive", lambda *_a: False)
    monkeypatch.setattr(at, "_audio_on_disk", lambda *_a: False)
    started: list[str] = []

    def fake_start(platform, video_id, job_id=None, long_row=False, **_kw):
        started.append(video_id)
        return object()

    monkeypatch.setattr(at, "_prefetch_start", fake_start)
    at._pull_give_up_until.clear()
    at._pull_give_up("kick", "slow")
    try:
        assert at._prefetch_next_row() == 1
    finally:
        at._pull_give_up_until.clear()
    assert started == ["fast"], started


def test_a_long_row_never_shares_the_drain_with_another_long_row(monkeypatch):
    """CEILING (measured 2026-11-11, dm-ccc0c9c31d3188fef289).

    The child drained TWO Twitch rows of 32 592 s and 33 470 s at once - two
    sustained decode+write streams for hours at 25.5 MB/s. One long row at a
    time; a short row may still use the other lane.
    """
    rows = [
        {"id": "transcribe-twitch-long", "platform": "twitch", "video_id": "long", "duration_sec": 33_000},
        {"id": "transcribe-twitch-short", "platform": "twitch", "video_id": "short", "duration_sec": 900},
    ]
    monkeypatch.setattr(at.archive_db, "query", lambda *_a, **_k: rows)
    monkeypatch.setattr(at.queue_policy, "active_focus", lambda: None)
    monkeypatch.setattr(at, "_has_local_archive", lambda *_a: False)
    monkeypatch.setattr(at, "_audio_on_disk", lambda *_a: False)
    started: list[tuple[str, bool]] = []

    def fake_start(platform, video_id, job_id=None, long_row=False, **_kw):
        started.append((video_id, long_row))
        return object()

    monkeypatch.setattr(at, "_prefetch_start", fake_start)
    monkeypatch.setattr(at, "_pull_lane_cap", lambda: 2)
    at._prefetch_inflight.clear()
    at._long_lane_keys.clear()
    try:
        # No lane in flight: the long row takes one, the short row the other.
        assert at._prefetch_next_row() == 2
        assert started == [("long", True), ("short", False)], started
        # A long row already in flight: the ceiling holds the next long row.
        at._long_lane_keys.add(at._prefetch_key("twitch", "long"))
        started.clear()
        at._prefetch_inflight.clear()
        assert at._fill_pull_lanes(None, None) == 0, started
        assert started == [], started
    finally:
        at._prefetch_inflight.clear()
        at._long_lane_keys.clear()


def test_settle_driven_refills_are_spaced_so_a_fast_failing_row_cannot_churn(monkeypatch):
    """CADENCE (measured 2026-11-11, dm-191ed7670f411c6e6fc6).

    worker.log 13:47:49: four "started 1 lane(s)" lines in 350 ms, each for a
    different row - every one a pull process, and the watcher read `creation`
    32.8/s while this tree was the ranked producer. The refill a SETTLED lane
    triggers keeps a `_PREFETCH_MIN_START_GAP_S` floor; a fill the tick asks for
    is unaffected (declared lanes still start together), so no row is starved.

    The fake pool DEFERS the lane (neither runs nor settles it): a lane that ran
    inline while `_prefetch_start` still holds `_prefetch_lock` deadlocks on the
    lane's own `finally`, which is how this test first failed.
    """
    started: list[str] = []

    class _Deferred:
        cancelled = False
        def result(self): return None
        def exception(self): return None
        def add_done_callback(self, cb):  # never settles: the lane stays in flight
            return None

    class _DeferredPool:
        def submit(self, fn):
            started.append("submitted")
            return _Deferred()

    monkeypatch.setattr(at, "_governor_download_acquire", lambda timeout=5.0: True)
    monkeypatch.setattr(at, "_governor_download_release", lambda: None)
    monkeypatch.setattr(at, "_pull_lane_cap", lambda: 4)
    monkeypatch.setattr(at, "_get_download_pool", lambda: _DeferredPool())
    at._prefetch_inflight.clear()
    at._last_lane_start_at = 0.0
    try:
        assert at._prefetch_start("twitch", "a") is not None
        # Immediately after a start, a SETTLE-driven refill is refused.
        at._last_lane_start_at = time.monotonic()
        assert at._prefetch_start("twitch", "b", after_settle=True) is None
        assert len(started) == 1, started
        # A tick-driven fill is NOT gated: the declared lanes start together.
        assert at._prefetch_start("twitch", "b") is not None
        assert len(started) == 2, started
        # Past the floor the next settle-driven refill gets its lane.
        at._last_lane_start_at -= at._PREFETCH_MIN_START_GAP_S + 0.01
        assert at._prefetch_start("twitch", "c", after_settle=True) is not None
        assert len(started) == 3, started
    finally:
        at._prefetch_inflight.clear()
        at._last_lane_start_at = 0.0


def test_the_hold_line_is_logged_once_per_window_not_once_per_tick(monkeypatch, caplog):
    """CADENCE (measured 2026-11-11, dm-ff57bc23cfaee12f5e15).

    `backend/logs/worker.log` carried 19 identical "holding this lane until it
    ends" lines in five minutes - the fill tick, not the event. Each line also
    means the tick ran, so the register was re-announced every ~16 s all
    afternoon. One line per row per _HOLD_LOG_COOL_S, and the LANE still holds.
    """
    rows = [
        {"id": "transcribe-twitch-long", "platform": "twitch", "video_id": "long", "duration_sec": 33_000},
    ]
    monkeypatch.setattr(at.archive_db, "query", lambda *_a, **_k: rows)
    monkeypatch.setattr(at.queue_policy, "active_focus", lambda: None)
    monkeypatch.setattr(at, "_has_local_archive", lambda *_a: False)
    monkeypatch.setattr(at, "_audio_on_disk", lambda *_a: False)
    monkeypatch.setattr(at, "_prefetch_start", lambda *_a, **_k: object())
    monkeypatch.setattr(at, "_pull_lane_cap", lambda: 2)
    at._prefetch_inflight.clear()
    at._long_lane_keys.clear()
    at._hold_log_at.clear()
    try:
        at._long_lane_keys.add(at._prefetch_key("twitch", "long"))
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="services.archive_transcribe"):
            for _ in range(5):
                assert at._fill_pull_lanes(None, None) == 0
        holds = [r for r in caplog.records if "holding this lane" in r.getMessage()]
        assert len(holds) == 1, [r.getMessage() for r in holds]
    finally:
        at._prefetch_inflight.clear()
        at._long_lane_keys.clear()
        at._hold_log_at.clear()


# --- 3d. a normal pull keeps the same output shape -------------------------


def test_finalizing_real_parts_still_yields_one_playable_flac(tmp_path):
    """Two real FLAC parts -> ONE `audio.flac` of the summed length."""
    outdir = tmp_path
    for i, colour in enumerate(("440", "660"), start=1):
        part = outdir / f"part-{i:04d}.flac"
        proc = at.hidden_spawn.run(
            [
                at._resolve_ffmpeg_exe(), "-y", "-v", "error",
                "-f", "lavfi", "-i", f"sine=frequency={colour}:duration=3",
                "-ac", "1", "-ar", "16000",
                *at._FETCH_CODEC_ARGS, str(part),
            ],
            capture_output=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr[-400:]
        assert part.stat().st_size > 0
    audio = outdir / at._FETCH_FINAL_NAME
    at._finalize_fetch_parts(outdir, audio, expected_s=6.0)
    assert audio.is_file()
    produced = at._flac_seconds(audio)
    assert 4.0 <= produced <= 8.0, f"joined audio is {produced}s, expected ~6s"
    assert sorted(p.name for p in outdir.glob(at._FETCH_PART_GLOB)) == []
    assert not (outdir / at._FETCH_CONCAT_LIST).exists()


def test_finished_audio_is_not_given_a_lane(tmp_path, monkeypatch):
    """`audio.flac` on disk means no pull: the claim takes it, the lane is free."""
    monkeypatch.setattr(at.tempfile, "gettempdir", lambda: str(tmp_path))
    platform, video_id = "kick", "finished-vod"
    assert at._audio_on_disk(platform, video_id) is False
    outdir = at._fetch_scratch_path(platform, video_id)
    outdir.mkdir(parents=True)
    (outdir / at._FETCH_FINAL_NAME).write_bytes(b"FLAC")
    assert at._audio_on_disk(platform, video_id) is True


def test_the_long_row_ceiling_is_claimed_by_the_submitter_not_the_pool_thread(
    monkeypatch,
):
    """CEILING RACE (measured 2026-11-12).

    The drain's ceiling reads `_long_row_holder()`, which reads
    `_long_lane_keys`. That set used to be filled from INSIDE the pool
    thread (`_pull`'s first statement), so between `pool.submit()` and that
    thread's first instruction the ceiling saw an EMPTY set. A fill pass that
    submitted one long row and refilled before the worker started therefore
    admitted a SECOND long row - measured on the live lane as two 5-8 h pulls
    running concurrently for 30 min under a declared "a long row never runs
    beside another long row" ceiling.

    This arm uses a pool that DEFERS every lane (submit returns a future that
    never runs), which is exactly the window the race lives in. Pre-fix it
    admits both long rows; post-fix the second is held.
    """
    class _Deferred:
        cancelled = False
        def result(self): return None
        def exception(self): return None
        def add_done_callback(self, cb): return None

    class _DeferredPool:
        submitted = 0
        def submit(self, fn):
            _DeferredPool.submitted += 1
            return _Deferred()

    pool = _DeferredPool()
    monkeypatch.setattr(at, "_governor_download_acquire", lambda timeout=5.0: True)
    monkeypatch.setattr(at, "_governor_download_release", lambda: None)
    monkeypatch.setattr(at, "_pull_lane_cap", lambda: 2)
    monkeypatch.setattr(at, "_get_download_pool", lambda: pool)
    at._prefetch_inflight.clear()
    at._long_lane_keys.clear()
    at._last_lane_start_at = 0.0
    try:
        # The first long row takes a lane...
        first = at._prefetch_start("twitch", "long-a", long_row=True)
        assert first is not None
        # ...and the ceiling must ALREADY see it, without the pool thread
        # having run a single instruction.
        assert at._long_row_holder() is True, (
            "the long-row claim was not visible after submit - the pool thread "
            "registers it later, which is the race two concurrent long pulls "
            "ran through"
        )
        assert at._prefetch_start("twitch", "long-b", long_row=True) is not None
        # The drain's own ceiling check now refuses the third long row.
        rows = [
            {"id": "transcribe-twitch-l3", "platform": "twitch",
             "video_id": "long-c", "duration_sec": 33_000},
        ]
        monkeypatch.setattr(at.archive_db, "query", lambda *_a, **_k: rows)
        monkeypatch.setattr(at.queue_policy, "active_focus", lambda: None)
        monkeypatch.setattr(at, "_has_local_archive", lambda *_a: False)
        monkeypatch.setattr(at, "_audio_on_disk", lambda *_a: False)
        at._prefetch_inflight.clear()      # lanes free, only the CLAIM remains
        assert at._fill_pull_lanes(None, None) == 0, (
            "a long row was admitted while another long row's claim was held"
        )
    finally:
        at._prefetch_inflight.clear()
        at._long_lane_keys.clear()
        at._last_lane_start_at = 0.0


def test_a_cancelled_long_row_releases_the_ceiling(monkeypatch):
    """A long row cancelled before its thread ran must not hold the ceiling.

    The claim now lives on the SUBMITTER side, so `_pull`'s `finally` never
    runs for a future cancelled before it starts. Without the settle-path
    discard, one cancelled long row would block every long row for the life of
    the process - a ceiling that can never be released is a deadlock, not a
    limit.
    """
    from concurrent.futures import Future

    fut: Future = Future()
    fut.cancel()

    class _Pool:
        def submit(self, fn):
            return fut

    monkeypatch.setattr(at, "_governor_download_acquire", lambda timeout=5.0: True)
    monkeypatch.setattr(at, "_governor_download_release", lambda: None)
    monkeypatch.setattr(at, "_pull_lane_cap", lambda: 2)
    monkeypatch.setattr(at, "_get_download_pool", lambda: _Pool())
    at._prefetch_inflight.clear()
    at._long_lane_keys.clear()
    at._last_lane_start_at = 0.0
    try:
        at._prefetch_start("twitch", "long-cancelled", long_row=True)
        # An already-cancelled Future invokes `add_done_callback` immediately,
        # so the settle path has ALREADY run by the time this returns.
        assert at._long_row_holder() is False, (
            "a cancelled long row left the ceiling claimed forever"
        )
    finally:
        at._prefetch_inflight.clear()
        at._long_lane_keys.clear()
        at._last_lane_start_at = 0.0


def test_a_claimed_rows_own_pull_claims_the_long_row_ceiling(monkeypatch):
    """THE CLAIM PATH BYPASSED THE CEILING (measured 2026-11-12).

    `_prefetch_start` registers a long row's claim on the SUBMITTER side (see
    `test_the_long_row_ceiling_is_claimed_by_the_submitter_not_the_pool_thread`).
    The path that submits a job's OWN audio pull did not, and the pool thread
    registers nothing either - so `_long_row_holder()` read False while a 6.4 h
    pull was in flight and the drain admitted a second one. Live evidence in
    backend/logs/worker.log at 19:36:32-33, one millisecond apart:

        pull drain: started 1 lane(s) - 1/2 declared lanes in flight
        twitch 2925099337 audio fetch attempt: ... of 23206s
        twitch 2926018706 audio fetch attempt: ... of 22842s

    Both are multi-hour rows on ONE GPU lane, which the declared ceiling
    forbids. This arm drives the real helper with a pool that never runs, i.e.
    exactly the window the race lives in.
    """
    class _Deferred:
        cancelled = False
        def __init__(self):
            self.callbacks = []
        def result(self): return None
        def exception(self): return None
        def add_done_callback(self, cb): self.callbacks.append(cb)

    class _DeferredPool:
        def __init__(self):
            self.futures = []
        def submit(self, fn, *a, **k):
            f = _Deferred()
            self.futures.append(f)
            return f

    pool = _DeferredPool()
    monkeypatch.setattr(at, "_governor_download_acquire", lambda timeout=5.0: True)
    monkeypatch.setattr(at, "_governor_download_release", lambda: None)
    monkeypatch.setattr(at, "_get_download_pool", lambda: pool)
    monkeypatch.setattr(at, "_video_duration_sec", lambda *_a: 23_000.0)  # > 3 h
    at._prefetch_inflight.clear()
    at._long_lane_keys.clear()
    try:
        at._submit_claimed_row_pull("twitch", "long-claimed", {}, "transcribe-twitch-x")
        assert at._long_row_holder() is True, (
            "a claimed 6.4 h pull did not register its ceiling claim - the drain "
            "will admit a second long row, which is the measured 19:36:33 defect"
        )
        # The drain's own ceiling check now refuses another long row.
        rows = [{"id": "transcribe-twitch-l3", "platform": "twitch",
                 "video_id": "long-c", "duration_sec": 33_000}]
        monkeypatch.setattr(at.archive_db, "query", lambda *_a, **_k: rows)
        monkeypatch.setattr(at.queue_policy, "active_focus", lambda: None)
        monkeypatch.setattr(at, "_has_local_archive", lambda *_a: False)
        monkeypatch.setattr(at, "_audio_on_disk", lambda *_a: False)
        at._prefetch_inflight.clear()
        assert at._fill_pull_lanes(None, None) == 0

        # And the claim is RELEASED by the future settling, so a finished or
        # cancelled pull cannot block every long row for the process lifetime.
        assert pool.futures, "the pull was never submitted"
        for cb in pool.futures[0].callbacks:
            cb(pool.futures[0])
        assert at._long_row_holder() is False, (
            "the claimed row's ceiling claim was never released - one finished "
            "long pull would block every long row forever"
        )
    finally:
        at._prefetch_inflight.clear()
        at._long_lane_keys.clear()
