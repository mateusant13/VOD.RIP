"""The audio pull's ffmpeg child must die with its owner.

MEASURED DEFECT (2026-11-09, `Get-CimInstance Win32_Process` at 12:04 local):
5 live ``ffmpeg.exe`` while one transcribe job was running. ``pid 56288``,
parent ``31220`` GONE, had been pulling the VOD whose job failed at 10:58:29 —
66 minutes of unsupervised download sharing the link with the job the queue had
already moved on to. Two more (``6372`` and ``47328``) ran under the SAME live
child at once, because the prefetch await gave up on the first and the next job
started a second ffmpeg without killing it.

Root cause: ``_fetch_remote_audio`` spawned ffmpeg through
``hidden_spawn.run``, which is a bare ``subprocess.run`` — it never calls
``adopt()``, and ``adopt()`` is the only thing that puts a child in the
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` job. The audio pull is the one child
that routinely outlives its owner (the ``--once`` pass budget ends the child
mid-fetch), so it is the one child that must be adopted.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


import ast
import ctypes
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from services import archive_transcribe as at  # noqa: E402
from services import hidden_spawn  # noqa: E402

SLEEPER = [sys.executable, "-c", "import time; time.sleep(30)"]

win_only = pytest.mark.skipif(
    sys.platform != "win32", reason="job objects are a Windows concept"
)


def _in_our_job(proc) -> bool:
    """True when `proc` is inside this process's kill-on-close job."""
    job = hidden_spawn._job()
    assert job is not None, "no job object was created"
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.IsProcessInJob.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
    ]
    kernel32.IsProcessInJob.restype = ctypes.c_int
    res = ctypes.c_int(0)
    ok = kernel32.IsProcessInJob(
        ctypes.c_void_p(int(proc._handle)),
        ctypes.c_void_p(job._vodrip_job),
        ctypes.byref(res),
    )
    return bool(ok and res.value)


@win_only
def test_fetch_child_is_adopted_into_the_kill_on_close_job(monkeypatch):
    """RED before the fix: `hidden_spawn.run` never adopts, so this was False."""
    seen: dict = {}
    real_popen = hidden_spawn.Popen

    def spy(args, **kw):
        proc = real_popen(args, **kw)
        seen["proc"] = proc
        return proc

    monkeypatch.setattr(at.hidden_spawn, "Popen", spy)

    def _go():
        try:
            at._run_fetch_child(SLEEPER, 25.0)
        except Exception as _swallowed:  # noqa: BLE001 - killed from the test side
            logger.debug("killed-from-test fetch skipped: %s", _swallowed)
            pass

    thread = threading.Thread(target=_go, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20.0
    while "proc" not in seen and time.monotonic() < deadline:
        time.sleep(0.02)
    proc = seen.get("proc")
    assert proc is not None, "_run_fetch_child never spawned a child"
    try:
        adopted = _in_our_job(proc)
    finally:
        proc.kill()
        thread.join(10.0)
    assert adopted, (
        "the audio-pull ffmpeg is not in the kill-on-close job: killing the "
        "archive child leaves it downloading a 6-12 h VOD forever"
    )


@win_only
def test_fetch_child_is_killed_at_its_budget():
    """The helper still enforces the ceiling and reaps the child."""
    import subprocess as sp

    started = time.monotonic()
    with pytest.raises(sp.TimeoutExpired):
        at._run_fetch_child(SLEEPER, 0.5)
    elapsed = time.monotonic() - started
    assert elapsed < 10.0, f"timeout was not enforced (took {elapsed:.1f}s)"


def test_fetch_path_does_not_spawn_through_the_bare_run_wrapper():
    """Structural guard: the pull must route through `_run_fetch_child`.

    The pull's body lives in `_fetch_into_parts` (one attempt of the resumable
    pull), which `_fetch_remote_audio` wraps in the per-video lock — so both
    are walked: a `hidden_spawn.run` anywhere in either would spawn an ffmpeg
    that never enters the kill-on-close job.
    """
    tree = ast.parse(Path(at.__file__).read_text(encoding="utf-8", errors="replace"))
    targets = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef)
        and n.name in {"_fetch_remote_audio", "_fetch_into_parts"}
    ]
    assert len(targets) == 2, f"expected both pull functions, found {[t.name for t in targets]}"
    offenders = [
        n.lineno for target in targets for n in ast.walk(target)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in {"run", "call", "check_call", "check_output"}
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "hidden_spawn"
    ]
    assert not offenders, (
        "the audio pull spawns through hidden_spawn.run at line(s) "
        f"{offenders}: that wrapper never adopts, so the pull outlives its owner"
    )
    assert any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "_run_fetch_child"
        for target in targets for n in ast.walk(target)
    ), "the audio pull must run its ffmpeg through _run_fetch_child"


def test_await_budget_matches_the_child_budget(monkeypatch):
    """The prefetch await must not expire before the ffmpeg child's ceiling.

    Measured 2026-11-09: the await used the hardcoded 1 800 s floor while the
    child ran with `_fetch_timeout_s` = 2 260 s for a 23 521 s VOD, so the job
    abandoned a fetch that was still inside its budget at 27.46 %.
    """
    monkeypatch.setattr(at, "_video_duration_sec", lambda p, v: 23521.0)
    child_budget = at._fetch_timeout_s("kick", "x")
    assert child_budget > at._REMOTE_AUDIO_FETCH_TIMEOUT_S, (
        "a 23 521 s row must get a budget above the 30-min floor"
    )

    tree = ast.parse(Path(at.__file__).read_text(encoding="utf-8", errors="replace"))
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_resolve_prefetch"
    )
    deadline_assigns = [
        n for n in ast.walk(fn)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "deadline" for t in n.targets)
    ]
    assert deadline_assigns, "no deadline assignment found in _resolve_prefetch"
    assert all(
        "_fetch_timeout_s" in ast.unparse(n.value) for n in deadline_assigns
    ), "the prefetch deadline must come from _fetch_timeout_s, not a constant"


def test_the_next_rows_fetch_runs_while_the_running_rows_pull_stalls(monkeypatch, tmp_path):
    """The fetch slot is no longer owned by ONE trickling stream.

    MEASURED DEFECT (2026-11-09): `VODRIP_TRANSCRIBE_WORKERS` bounds DECODE, but
    with the job cap at 1 the worker's only fetch was the running row's, so
    1 285 rows queued behind one trickling CDN pull while the decode lane
    idled. The fix is a look-ahead pull: while row N is in its fetch/ASR phase,
    other claimable rows' audio downloads into their own stable scratch dirs.

    RED before the fix: row B's fetch never started until A's finished — the
    assertion below timed out with `started == ['lookahead-a']`.

    Driven through `_process_job` (the scheduler's job body) with a
    `_run_fetch_child` that blocks for A, so "B started while A is still
    blocked" is the observable. The CEILING is asserted too, against the
    DECLARED lane count: the drain fills `_PULL_LANES` lanes (2026-11-10: it
    was depth 1, one look-ahead, and the link sat idle through every stall
    backoff, requeue and ASR pass — measured 0.41 done rows/hour while two
    pulls held 23.7x aggregate), and the running job's own pull is the +1.
    """
    import threading
    import time
    from concurrent.futures import wait

    from services import archive_db

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # The look-ahead peeks the REAL queue, so the test needs a known one.
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM user_focus")
    rows = [
        ("lookahead-a", "twitch", 100),
        ("lookahead-b", "twitch", 90),
        ("lookahead-c", "twitch", 80),
    ]
    for vid, platform, prio in rows:
        archive_db.execute(
            "INSERT INTO archive_jobs (id, kind, platform, video_id, status,"
            " priority, created_at, updated_at) VALUES (?,?,?,?,'queued',?,?,?)",
            (f"proof-{vid}", "transcribe", platform, vid, prio, now, now),
        )

    started: list = []
    started_lock = threading.Lock()
    a_started = threading.Event()
    release_a = threading.Event()
    release_b = threading.Event()

    def fake_fetch_child(cmd, timeout_s, watch_path=None, stall_s=None, **kw):
        vid = cmd[1]
        with started_lock:
            started.append(vid)
        if vid == "lookahead-a":
            a_started.set()
            release_a.wait(30)
        elif vid == "lookahead-b":
            release_b.wait(30)
        raise at._FetchStalled(cmd, 120.0)

    try:
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(at, "_job_engine", lambda *_a, **_k: "parakeet")
        monkeypatch.setattr(at, "_governor_download_acquire", lambda *a, **k: True)
        monkeypatch.setattr(at, "_governor_download_release", lambda *a, **k: None)
        monkeypatch.setattr(
            at, "_resolve_remote_playback", lambda _p, v, _c: (f"http://fake/{v}", {})
        )
        monkeypatch.setattr(
            at, "_fetch_audio_cmd",
            lambda ffmpeg, url, headers, out_audio, start_s=0.0: [
                "fake-fetch", url.rsplit("/", 1)[-1]
            ],
        )
        monkeypatch.setattr(at, "_run_fetch_child", fake_fetch_child)

        thread = threading.Thread(
            target=at._process_job,
            args=({"id": "proof-lookahead-a", "kind": "transcribe",
                   "platform": "twitch", "video_id": "lookahead-a"},),
            daemon=True,
        )
        thread.start()
        assert a_started.wait(15.0), "row A's fetch never started"

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            with started_lock:
                if "lookahead-b" in started and "lookahead-c" in started:
                    break
            time.sleep(0.05)
        with started_lock:
            assert "lookahead-b" in started, (
                "row B's fetch did not start while row A's pull was still "
                f"blocked — the next row waits behind one stream (started={started})"
            )
            # CEILING: the drain fills its DECLARED lanes; with A excluded (it is
            # the running job, whose own pull is the +1) that is exactly the two
            # remaining claimable rows, and never more than `_PULL_LANES`.
            assert "lookahead-c" in started, (
                "the drain did not fill its declared lanes while the running "
                f"row's pull was blocked (started={started})"
            )
            time.sleep(1.0)
            with at._prefetch_lock:
                inflight = len(at._prefetch_inflight)
            assert inflight <= at._PULL_LANES, (
                f"{inflight} lanes in flight, declared cap {at._PULL_LANES} "
                f"(started={started})"
            )

        with at._prefetch_lock:
            b_future = at._prefetch_inflight.get(("twitch", "lookahead-b"))
        assert b_future is not None, "the look-ahead future was not registered"
    finally:
        release_a.set()
        release_b.set()
        try:
            thread.join(30.0)
        except Exception as _swallowed:
            logger.debug("thread join skipped: %s", _swallowed)
            pass
        if "b_future" in locals() and b_future is not None:
            wait([b_future], timeout=15.0)
        archive_db.execute("DELETE FROM archive_jobs")
