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

import ast
import ctypes
import sys
import threading
import time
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
        except Exception:  # noqa: BLE001 - killed from the test side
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
