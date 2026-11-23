"""The chat-backfill ceiling: ONE chat replay in flight per child pass.

WHY this exists (measured 2026-11-10): the child
`python -m services.archive_transcribe --once --poll-interval 2` (pid 50052)
read 148.5 MB/s with H:\\VOD.RIP-data\\archive.db (12.24 GB) open, and `py-spy
record` during a >20 MB/s burst put the hot thread in `_process_chat_job`
(~line 7337) inside yt-dlp `download_content`/`_parse_json`. The refill loop
claims while `len(pending) < budget` and `budget` is the LANE count (2..4 on
this host), so one pass ran that many chat replays at once — bulk network +
INSERT work competing for the disk the owner's interactive session needs.

The test observes BEHAVIOUR, not source text: it drives the REAL
`_run_worker` claim/dispatch loop against a scratch archive DB seeded with
several claimable chat rows, replaces only the executor (submissions
recorded) and `_process_job` (blocks until released), and asserts that no
second chat job is submitted while the first is still running.

``VODRIP_CHAT_BACKFILL_CONCURRENCY=8`` reproduces the pre-fix behaviour
exactly (the pre-fix kind selection always included 'chat', i.e. it is the
`allow_chat=True` path any ceiling >= the lane budget takes); run this file
with that env var to see the RED arm print its counts.
"""
from __future__ import annotations

import os
import pathlib
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="chat-backfill-ceiling-"))
os.environ["VODRIP_ARCHIVE_DB"] = str(_TMP / "archive.db")

import pytest  # noqa: E402
from services import archive_db  # noqa: E402
from services import archive_transcribe as at  # noqa: E402

N_JOBS = 4
LANES = 4  # the refill budget: pre-fix, up to this many chat jobs ran at once
POLL_S = 0.05
SETTLE_S = 4.0  # generous: the loop polls every POLL_S
DWELL_S = 0.6  # far longer than one refill pass needs to submit every claimable row


@pytest.fixture
def scratch_db(monkeypatch, tmp_path):
    """Fresh archive DB per test; module connection rebound to the tmp path."""
    monkeypatch.setenv("VODRIP_ARCHIVE_DB", str(tmp_path / "archive.db"))
    archive_db._conn = None
    archive_db._schema_ready = False
    yield
    archive_db._conn = None
    archive_db._schema_ready = False


class _RecordingPool(ThreadPoolExecutor):
    """The real executor with every job submission recorded by kind."""

    def __init__(self, budget: int, sink: Sink) -> None:
        super().__init__(max_workers=budget, thread_name_prefix="test-chat-lane")
        self._sink = sink

    def submit(self, fn, /, *args, **kwargs):
        job = args[0] if args else kwargs.get("job")
        if isinstance(job, dict):
            self._sink.note_submitted(job.get("kind"))
        return super().submit(fn, *args, **kwargs)


class Sink:
    """Submission/start log + the gate that holds the first job 'running'."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.submitted: list[str | None] = []
        self.started: list[str | None] = []
        self.release = threading.Event()

    def note_submitted(self, kind) -> None:
        with self.lock:
            self.submitted.append(kind)

    def chats_submitted(self) -> int:
        with self.lock:
            return sum(1 for kind in self.submitted if kind == "chat")

    def snapshot(self) -> str:
        with self.lock:
            return f"submitted={self.submitted!r} started={self.started!r}"


def _wait_until(predicate, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _seed_chat_jobs() -> None:
    for i in range(N_JOBS):
        archive_db.enqueue_job(f"chat-twitch-ceil{i}", "chat", "twitch", f"ceil{i}")


def _install_worker(monkeypatch, sink: Sink) -> None:
    """Patch everything the loop touches EXCEPT the claim/refill mechanism."""

    def blocking_process_job(job, *, multi=False):
        # No DB write: the claim already flipped the row to 'running', and this
        # fake only has to occupy a lane long enough to be observed.
        with sink.lock:
            sink.started.append(job.get("kind"))
        sink.release.wait(30.0)
        return {"job_id": job.get("id"), "chat": "replay"}

    mp = monkeypatch
    mp.setattr(at, "_process_job", blocking_process_job)
    # The executor is the ONLY thing replaced for observation purposes.
    mp.setattr(at, "_make_pool", lambda plan, budget: _RecordingPool(budget, sink))
    mp.setattr(at, "_pool_plan", lambda max_workers: [("cpu", "int8")] * LANES)
    # Startup/teardown that must not load models or walk the live data dir.
    mp.setattr(at, "_parakeet_cuda_available", lambda: False)
    mp.setattr(at, "_reap_stale_shard_dirs", lambda *a, **k: None)
    mp.setattr(at, "_maybe_close_idle_model", lambda: None)
    mp.setattr(at, "close_model", lambda: None)
    mp.setattr(at, "_rss_cap_bytes", lambda: 0)
    mp.setattr(at, "_GOVERNOR_AVAILABLE", False)


def _run_once(monkeypatch, sink: Sink):
    """Start the real worker loop in a thread; returns (thread, stop)."""
    _install_worker(monkeypatch, sink)
    at._WORKER_STOP.clear()
    thread = threading.Thread(
        target=at._run_worker,
        kwargs={"once": False, "poll_interval": POLL_S, "max_workers": LANES},
        name="chat-ceiling-worker",
        daemon=True,
    )
    thread.start()

    def stop() -> None:
        sink.release.set()
        at._WORKER_STOP.set()
        thread.join(timeout=15.0)
        at._WORKER_STOP.clear()
        assert not thread.is_alive(), "the worker loop did not stop"

    return thread, stop


def test_one_chat_backfill_job_in_flight_per_pass(scratch_db, monkeypatch):
    """At most ONE chat job submitted before the first one completes."""
    _seed_chat_jobs()
    sink = Sink()
    _thread, stop = _run_once(monkeypatch, sink)
    try:
        _wait_until(
            lambda: sink.chats_submitted() >= 1, SETTLE_S,
            "the worker to claim its first chat job",
        )
        # Every claimable chat row would be submitted inside this window on the
        # pre-fix code: the refill loop never paused between claims.
        time.sleep(DWELL_S)
        before_first_completion = sink.chats_submitted()
        # getattr: on the PRE-FIX module the knob does not exist at all, and the
        # RED arm must still print its counts instead of an AttributeError.
        knob = getattr(
            at, "_CHAT_BACKFILL_CONCURRENCY_ENV", "VODRIP_CHAT_BACKFILL_CONCURRENCY",
        )
        ceiling = getattr(
            at, "_chat_backfill_concurrency", lambda: "absent (pre-fix)",
        )()
        assert before_first_completion == 1, (
            "chat-backfill ceiling breached: "
            f"{before_first_completion} chat job(s) submitted while the first "
            f"was still running (expected 1; knob {knob}={ceiling!r}). "
            f"{sink.snapshot()}"
        )

        # The ceiling must be a CONCURRENCY bound, not a halt: once the first
        # job finishes, the remaining chat rows keep draining — one at a time.
        sink.release.set()
        _wait_until(
            lambda: sink.chats_submitted() == N_JOBS, SETTLE_S,
            f"all {N_JOBS} chat jobs to be submitted after the first completed",
        )
        assert len(sink.started) == N_JOBS, (
            f"expected all {N_JOBS} chat jobs to run; {sink.snapshot()}"
        )
    finally:
        stop()


def test_chat_backfill_knob_clamps_and_defaults_to_one(monkeypatch):
    """The knob: absent/garbage/0 -> 1, values above 8 -> 8."""
    cases = {
        None: 1,   # unset
        "": 1,     # empty
        "junk": 1,
        "0": 1,
        "-3": 1,
        "1": 1,
        "2": 2,
        "8": 8,
        "99": 8,
    }
    for raw, expected in cases.items():
        if raw is None:
            monkeypatch.delenv(at._CHAT_BACKFILL_CONCURRENCY_ENV, raising=False)
        else:
            monkeypatch.setenv(at._CHAT_BACKFILL_CONCURRENCY_ENV, raw)
        assert at._chat_backfill_concurrency() == expected, (
            f"{at._CHAT_BACKFILL_CONCURRENCY_ENV}={raw!r} -> "
            f"{at._chat_backfill_concurrency()}, expected {expected}"
        )


def test_chat_is_not_starved_by_a_single_transcribe_lane(scratch_db, monkeypatch):
    """A running TRANSCRIBE must not freeze the chat queue.

    MEASURED 2026-11-23: `_worker_plan()` yields ONE cuda lane on this box, the
    refill gate was `while len(pending) < budget`, and the worker (pid 39956,
    alive 23 min at 1.6 % CPU) held `transcribe-twitch-2927709842` for its whole
    run. 3 460 archive_jobs sat queued and the owner's `chat-twitch-2935500902`
    had been waiting since 2026-11-21T02:07, so the preview panel answered
    `backfill: "running"` at 0.0 forever and the heatmap said "no chat
    recorded". `_claim_next_job`'s own docstring already promised the opposite
    ("Chat/events are NOT capped … one 13-hour VOD starve every chat backfill").

    RED ARM: restore `while len(pending) < budget` with a single-lane plan —
    this test then times out waiting for a chat submission while the transcribe
    holds the only slot."""
    # One ASR lane: the exact plan the live worker reported.
    # Priority DESC is the FIRST ordering key, so the transcribe must win the
    # only ASR lane deterministically instead of racing the chat rows.
    archive_db.enqueue_job(
        "transcribe-twitch-lane0", "transcribe", "twitch", "lane0", priority=50,
    )
    for i in range(2):
        archive_db.enqueue_job(f"chat-twitch-lane{i}", "chat", "twitch", f"lane{i}")

    sink = Sink()
    _install_worker(monkeypatch, sink)
    # ONE lane only: the defect is that this one lane was the whole loop.
    monkeypatch.setattr(at, "_pool_plan", lambda max_workers: [("cpu", "int8")])

    at._WORKER_STOP.clear()
    thread = threading.Thread(
        target=at._run_worker,
        kwargs={"once": False, "poll_interval": POLL_S, "max_workers": 1},
        name="chat-starvation-worker",
        daemon=True,
    )
    thread.start()

    def stop() -> None:
        sink.release.set()
        at._WORKER_STOP.set()
        thread.join(timeout=15.0)
        at._WORKER_STOP.clear()
        assert not thread.is_alive(), "the worker loop did not stop"

    try:
        _wait_until(
            lambda: "transcribe" in sink.started, SETTLE_S,
            "the single ASR lane to start its transcribe",
        )
        # The transcribe is HELD (blocking_process_job waits on release). The
        # chat queue must drain anyway, on the reserved slots.
        _wait_until(
            lambda: sink.chats_submitted() >= 1, SETTLE_S,
            "a chat job to be claimed while the only ASR lane was busy",
        )
        assert sink.chats_submitted() >= 1, (
            "one transcribe starved the whole chat queue: "
            f"{sink.snapshot()}"
        )
    finally:
        stop()


def test_a_busy_box_clamp_does_not_freeze_chat(scratch_db, monkeypatch):
    """A CPU/RAM clamp must cap ASR lanes, not the reserved network slots.

    MEASURED 2026-11-23: after the refill split, the NEW worker (pid 35484) still
    claimed only a transcribe — because the governor's CPU/RAM clamp did a hard
    `break` once ONE transcribe was pending. On this box CPU sits above 0.65 for
    hours (other projects + the transcribe's own ffmpeg), so the chat slot was
    never reached and the two-day chat backlog stayed frozen behind ASR.

    The clamp is a CAPACITY guard on the ASR lanes; chat replay is HTTP + SQLite
    and holds no lane. RED ARM: restore the `break` in the clamp branches — this
    test then times out waiting for a chat submission while the transcribe holds
    the sole lane under a hot-box governor."""
    archive_db.enqueue_job(
        "transcribe-twitch-busy0", "transcribe", "twitch", "busy0", priority=50,
    )
    for i in range(2):
        archive_db.enqueue_job(f"chat-twitch-busy{i}", "chat", "twitch", f"busy{i}")

    sink = Sink()
    _install_worker(monkeypatch, sink)
    monkeypatch.setattr(at, "_pool_plan", lambda max_workers: [("cpu", "int8")])

    class _State:
        cpu_raw = 0.90  # hotter than the 0.65/0.80 clamp thresholds

    class _Gov:
        def ram_pause(self) -> bool:
            return True

        state = _State()

    monkeypatch.setattr(at, "_GOVERNOR_AVAILABLE", True)
    monkeypatch.setattr(at, "get_governor", lambda: _Gov())
    monkeypatch.setattr(at, "_note_ram_pause", lambda: None)

    at._WORKER_STOP.clear()
    thread = threading.Thread(
        target=at._run_worker,
        kwargs={"once": False, "poll_interval": POLL_S, "max_workers": 1},
        name="chat-busybox-worker",
        daemon=True,
    )
    thread.start()

    def stop() -> None:
        sink.release.set()
        at._WORKER_STOP.set()
        thread.join(timeout=15.0)
        at._WORKER_STOP.clear()
        assert not thread.is_alive(), "the worker loop did not stop"

    try:
        _wait_until(
            lambda: "transcribe" in sink.started, SETTLE_S,
            "the single ASR lane to start its transcribe under the hot box",
        )
        _wait_until(
            lambda: sink.chats_submitted() >= 1, SETTLE_S,
            "a chat job to be claimed despite the CPU/RAM clamp",
        )
        assert sink.chats_submitted() >= 1, (
            "the hot-box clamp froze the chat queue: " f"{sink.snapshot()}"
        )
    finally:
        stop()
