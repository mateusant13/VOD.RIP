"""System-pressure guard: the MACHINE decides whether transcription runs.

Owner, 2026-10-22: "faz o vodrip ter um lifecycle que detecta stutter no
sistema. caso cause, ele para imediatamente os jobs de transcription." The
evidence behind it: a `python -m services.archive_transcribe --once` child was
alive ~7 h holding 7.3 GB of VRAM while the owner was using the machine, and
nothing in the app watched the system — every existing watchdog (RSS cap, stall,
job liveness) judged the JOB, so a job that was technically progressing was
never stopped no matter what it did to the box.

## Why the RED/GREEN pair (R4)

A test that cannot fail without the fix is not evidence. So the pair uses the
SAME kind of real subprocess and the SAME 5 s window:

* `test_red_*` — no guard installed: the job is still alive at 5 s. This is the
  control; it proves the kill in the GREEN test comes from the guard.
* `test_green_*` — guard with a breaching sampler: the job is dead inside 5 s,
  exactly one log line names the metric, and the guard stays `blocked`.

No GPU is required: the sampler and the sample function are injected, so a real
stutter (or a real 7.3 GB allocation) is never needed to drive the guard.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from services.system_pressure import PressureGuard, PressureReading

BACKEND_DIR = Path(__file__).resolve().parents[1]


# ── helpers ──────────────────────────────────────────────────────────────────


def _spawn_sleeper(seconds: int = 120) -> subprocess.Popen:
    """A real child process — the thing the guard has to kill."""
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class _FakeSampler:
    """Injectable stutter sampler: answers a fixed value, needs no real stall."""

    def __init__(self, stutter_ms: float = 500.0) -> None:
        self.value = stutter_ms
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def peek(self) -> float:
        return self.value


class _Recorder:
    """Logger stand-in: records (level, message) so a test can count lines."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def warning(self, msg: str, *args: object) -> None:
        self.records.append(("warning", msg % args if args else msg))

    def info(self, msg: str, *args: object) -> None:
        self.records.append(("info", msg % args if args else msg))

    def exception(self, msg: str, *args: object) -> None:
        self.records.append(("exception", msg % args if args else msg))

    def metric_lines(self) -> list[str]:
        return [m for level, m in self.records if level == "warning"]


class _LogStub:
    """`worker_server._log`-compatible sink (write + flush + no encoding drama)."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, text: str) -> None:
        self.lines.append(text)

    def flush(self) -> None:
        pass


def _guard(rec: _Recorder, **kwargs) -> PressureGuard:
    """A guard whose samples never touch nvidia-smi (deterministic, no GPU)."""
    defaults = dict(
        stutter_limit_ms=120.0,
        free_vram_floor_mb=900.0,
        clear_seconds=60.0,
        interval_s=0.05,
        breach_samples=2,
        sampler=_FakeSampler(),
        sample_fn=lambda s: PressureReading(stutter_ms=s.peek(), free_vram_mb=8000.0),
        log=rec,
    )
    defaults.update(kwargs)
    return PressureGuard(lambda metric, value: None, **defaults)


# ── R4: the RED half of the pair ─────────────────────────────────────────────


def test_red_job_survives_without_the_guard():
    """RED: with no guard, the transcription job is STILL ALIVE at 5 s.

    This is what the owner measured for 7 h. It is also the control that makes
    the GREEN test meaningful: the subprocess does not die on its own.
    """
    proc = _spawn_sleeper()
    try:
        time.sleep(5.0)
        assert proc.poll() is None, "control broken: the sleeper died on its own"
    finally:
        proc.kill()
        proc.wait(timeout=10)


# ── R4: the GREEN half of the pair ───────────────────────────────────────────


def test_green_guard_kills_the_job_within_5s():
    """GREEN: the same kind of job is dead inside 5 s, with ONE metric line."""
    rec = _Recorder()
    proc = _spawn_sleeper()
    died = threading.Event()

    def _on_breach(metric: str, value: float) -> None:
        proc.kill()
        died.set()

    guard = PressureGuard(
        _on_breach,
        stutter_limit_ms=120.0,
        free_vram_floor_mb=900.0,
        clear_seconds=60.0,
        interval_s=0.05,
        breach_samples=2,
        sampler=_FakeSampler(500.0),  # a 500 ms stall: 30 dropped frames at 60 fps
        sample_fn=lambda s: PressureReading(stutter_ms=s.peek(), free_vram_mb=8000.0),
        log=rec,
    )
    started = time.monotonic()
    guard.start()
    try:
        assert died.wait(5.0), "guard did not stop the job within 5 s"
        proc.wait(timeout=5.0)
        elapsed = time.monotonic() - started
        assert proc.poll() is not None
        assert elapsed < 5.0

        # Exactly ONE line names the metric that fired.
        metric_lines = rec.metric_lines()
        assert len(metric_lines) == 1, metric_lines
        assert "stutter_ms" in metric_lines[0]
        assert "500" in metric_lines[0]
        assert "120" in metric_lines[0]

        # And it does not resume on its own.
        assert guard.blocked is True
    finally:
        guard.stop()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


# ── the state machine the two halves rest on ─────────────────────────────────


def test_one_bad_sample_is_not_a_stutter():
    """One GC pause must never kill a job."""
    rec = _Recorder()
    fired: list[tuple[str, float]] = []
    guard = _guard(rec, breach_samples=2)
    guard._on_breach = lambda m, v: fired.append((m, v))

    guard.step(PressureReading(stutter_ms=900.0, free_vram_mb=8000.0))
    assert fired == []
    assert guard.blocked is False
    assert rec.metric_lines() == []

    guard.step(PressureReading(stutter_ms=900.0, free_vram_mb=8000.0))
    assert len(fired) == 1
    assert guard.blocked is True
    assert len(rec.metric_lines()) == 1


def test_free_vram_floor_is_a_second_independent_metric():
    """Low VRAM fires even on a perfectly smooth machine."""
    rec = _Recorder()
    fired: list[tuple[str, float]] = []
    guard = _guard(rec, breach_samples=1)
    guard._on_breach = lambda m, v: fired.append((m, v))

    guard.step(PressureReading(stutter_ms=1.0, free_vram_mb=400.0))
    assert fired == [("free_vram_mb", 400.0)]
    assert "free_vram_mb" in rec.metric_lines()[0]
    assert "stutter_ms" not in rec.metric_lines()[0]


def test_no_breach_when_vram_is_unavailable_but_the_machine_is_smooth():
    """No nvidia-smi (None) must not be read as 0 MB free — that would kill
    every job on a machine without an NVIDIA GPU."""
    rec = _Recorder()
    guard = _guard(rec, breach_samples=1)
    guard.step(PressureReading(stutter_ms=1.0, free_vram_mb=None))
    assert guard.blocked is False
    assert rec.metric_lines() == []


def test_no_resume_until_clear_for_m_seconds():
    """R2: blocked survives until every reading is good for M seconds."""
    rec = _Recorder()
    guard = _guard(rec, breach_samples=1, clear_seconds=0.4)

    guard.step(PressureReading(stutter_ms=500.0, free_vram_mb=8000.0))
    assert guard.blocked is True

    good = PressureReading(stutter_ms=1.0, free_vram_mb=8000.0)
    guard.step(good)
    time.sleep(0.15)
    guard.step(good)
    assert guard.blocked is True, "resumed before M seconds of clear samples"

    time.sleep(0.2)
    guard.step(good)
    time.sleep(0.1)
    guard.step(good)
    assert guard.blocked is False, "never resumed after M seconds of clear samples"

    # The resume is announced once, and it does not name a metric.
    assert any("may resume" in m for _, m in rec.records)


def test_a_new_stall_restarts_the_clear_clock():
    rec = _Recorder()
    guard = _guard(rec, breach_samples=1, clear_seconds=0.4)
    guard.step(PressureReading(stutter_ms=500.0, free_vram_mb=8000.0))

    good = PressureReading(stutter_ms=1.0, free_vram_mb=8000.0)
    guard.step(good)
    time.sleep(0.25)
    guard.step(PressureReading(stutter_ms=700.0, free_vram_mb=8000.0))  # new stall
    time.sleep(0.25)
    guard.step(good)
    assert guard.blocked is True, "an intervening stall was ignored by the clear clock"


# ── the production seams, exercised for real ─────────────────────────────────


def test_supervisor_holds_the_respawn_until_clear():
    """The exact gate `worker_server.main()` uses before spawning a child."""
    from worker_server import _await_pressure_clear

    rec = _Recorder()
    guard = _guard(rec, breach_samples=1, clear_seconds=0.3)
    guard.step(PressureReading(stutter_ms=500.0, free_vram_mb=8000.0))
    assert guard.blocked is True

    logf = _LogStub()
    returned_at: list[float] = []
    started = time.monotonic()

    def _wait() -> None:
        _await_pressure_clear(guard, logf, poll_s=0.02)
        returned_at.append(time.monotonic() - started)

    thread = threading.Thread(target=_wait, daemon=True)
    thread.start()
    time.sleep(0.2)
    assert thread.is_alive(), "supervisor spawned into a blocked machine"
    assert logf.lines, "the hold must be logged"

    # The machine clears; the guard needs M seconds of good samples.
    good = PressureReading(stutter_ms=1.0, free_vram_mb=8000.0)
    deadline = time.monotonic() + 5.0
    while thread.is_alive() and time.monotonic() < deadline:
        guard.step(good)
        time.sleep(0.05)
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert returned_at and returned_at[0] >= 0.3


def test_supervisor_graceful_stop_kills_a_real_child():
    """The production stop path: ask, then kill. It must actually work."""
    from worker_server import _terminate_child_gracefully

    proc = _spawn_sleeper()
    logf = _LogStub()
    try:
        started = time.monotonic()
        rc = _terminate_child_gracefully(proc, logf, grace_s=1.0)
        elapsed = time.monotonic() - started
        assert rc is not None, "the stop did not confirm the child's exit"
        assert proc.poll() is not None
        assert elapsed < 5.0
        assert any("stop" in line or "kill" in line for line in logf.lines), logf.lines
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def test_once_pass_has_a_hard_time_ceiling():
    """R1: `--once` cannot be unbounded — the ceiling is a real, read env knob."""
    from services import archive_transcribe

    assert archive_transcribe._once_max_seconds() > 0
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setenv("VODRIP_TRANSCRIBE_ONCE_MAX_SEC", "5")
        assert archive_transcribe._once_max_seconds() == 5.0
    finally:
        monkey.undo()


def test_once_cli_exits_on_an_empty_queue(tmp_path):
    """R1, end to end: the real CLI, a real empty queue, a real exit code.

    The queue is empty by construction — a scratch DB — so this is the R1
    contract itself and not a proxy for it. `os._exit(0)` in the CLI is what
    makes it survive a worker thread wedged in a native call.
    """
    env = {
        **dict(__import__("os").environ),
        "VODRIP_ARCHIVE_DB": str(tmp_path / "archive.db"),
        "VODRIP_APP_DATA": str(tmp_path / "appdata"),
        "VODRIP_COOKIE_DB": str(tmp_path / "cookies.db"),
    }
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "services.archive_transcribe", "--once", "--poll-interval", "0.2"],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    elapsed = time.monotonic() - started
    assert proc.returncode == 0, (proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:])
    assert elapsed < 180, f"--once took {elapsed:.1f}s on an empty queue"
