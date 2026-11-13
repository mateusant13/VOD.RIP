"""An interrupted pass hands its rows back WITHOUT spending an attempt.

WHY (measured 2026-11-12, `backend/logs/worker.log` + `archive_jobs`): every
distinct "released N 'running' row(s) whose owning process is gone" line lands
~60 min apart — 04:05, 10:38, 11:39, 12:40 — and 60 min is exactly
`_once_max_seconds()`. The `--once` budget break ends the pass with futures
still in flight; the `finally` abandons the pool (`wait=False`) and the CLI
`os._exit`s, so the row is left 'running' against a pid that is about to die.
The next claim's `requeue_dead_owner_jobs` sees a dead owner and CHARGES an
attempt, so a VOD longer than one pass could never finish: after three passes
it was parked. 13 transcribe rows are parked that way, 8 in the last 24 h, five
at progress 0.75-0.90 — the work was nearly done when the budget killed it.

The arm below is the contract that ends the class:
  * a row this process is RUNNING  -> 'queued', attempts UNCHANGED, progress
    kept, work_heartbeat cleared (so the cap stops counting a lane that is
    being abandoned);
  * a row another pid owns         -> untouched (the compare-and-set), because
    handing back someone else's row would run it twice.
"""
import os

from services import archive_db
from services import archive_transcribe as at

JOB_A = "transcribe-twitch-interrupt-1"
JOB_B = "transcribe-twitch-interrupt-2"


def _row(job_id: str) -> dict:
    return archive_db.query(
        "SELECT status, attempts, progress, worker_pid, work_heartbeat, error "
        "FROM archive_jobs WHERE id = ?",
        (job_id,),
    )[0]


def _claim(job_id: str, pid: int) -> None:
    archive_db.enqueue_job(job_id, "transcribe", "twitch", "interrupt-1")
    archive_db.execute(
        "UPDATE archive_jobs SET status = 'running', worker_pid = ?, attempts = 2, "
        "progress = 0.75, work_heartbeat = ?, heartbeat = ? WHERE id = ?",
        (pid, archive_db._now_iso(), archive_db._now_iso(), job_id),
    )


def test_interrupted_claim_is_requeued_without_spending_an_attempt():
    _claim(JOB_A, os.getpid())

    moved = at._release_interrupted_claims([JOB_A], "--once budget")

    assert moved == 1
    row = _row(JOB_A)
    assert row["status"] == "queued", "the row must leave 'running' before the pass dies"
    assert row["attempts"] == 2, "an interrupted pass spent no attempt"
    assert row["progress"] == 0.75, "progress is kept so the next pass continues"
    assert row["worker_pid"] == os.getpid(), (
        "the release keeps worker_pid as the executor-alive marker: a pool "
        "thread can still be inside a native call, and the claim refuses a "
        "queued row whose recorded pid is alive until it is really gone"
    )
    assert row["work_heartbeat"] is None, "a released row must stop counting as a lane"
    assert "attempt not spent" in (row["error"] or "")


def test_a_row_another_pid_owns_is_never_taken():
    _claim(JOB_B, os.getpid() + 1)

    moved = at._release_interrupted_claims([JOB_B], "--once budget")

    assert moved == 0
    row = _row(JOB_B)
    assert row["status"] == "running"
    assert row["attempts"] == 2
    assert int(row["worker_pid"]) == os.getpid() + 1


def test_the_budget_break_hands_the_running_row_back(monkeypatch):
    """The loop-level arm: a pass that runs out of budget releases its row.

    Drives the REAL `_run_worker` with a job that never finishes, under a 1.5 s
    `--once` budget. Nothing is mocked on the DB side, so the assertion is about
    what the next claim would find: a `queued` row with the attempt still
    unspent, instead of a `running` ghost against a dead pid.
    """
    import threading
    import time

    job = "transcribe-twitch-interrupt-budget"
    archive_db.enqueue_job(job, "transcribe", "twitch", "interrupt-budget")
    archive_db.execute(
        "UPDATE archive_jobs SET status = 'running', worker_pid = ?, attempts = 1, "
        "progress = 0.5, work_heartbeat = ?, heartbeat = ? WHERE id = ?",
        (os.getpid(), archive_db._now_iso(), archive_db._now_iso(), job),
    )
    claimed = {
        "id": job, "kind": "transcribe", "platform": "twitch",
        "video_id": "interrupt-budget",
    }
    script = [claimed]

    monkeypatch.setenv(at.ONCE_MAX_ENV, "1.5")
    monkeypatch.setenv(at.ONCE_GRACE_ENV, "0")
    monkeypatch.setattr(at, "_claim_next_job", lambda **k: script.pop(0) if script else None)
    monkeypatch.setattr(at, "_has_any_job_row", lambda: True)
    monkeypatch.setattr(at, "_pool_plan", lambda max_workers=None: [("cpu", "int8")])
    monkeypatch.setattr(at, "_reap_stale_shard_dirs", lambda *a, **k: None)
    monkeypatch.setattr(at, "_reap_stale_transcribe_dirs", lambda *a, **k: None)
    monkeypatch.setattr(at, "_maybe_close_idle_model", lambda: None)
    monkeypatch.setattr(at, "_parakeet_provider", lambda: "cpu")
    monkeypatch.setattr(at, "_last_reap_at", time.monotonic())
    monkeypatch.setattr(at.archive_db, "reap_orphaned_running_jobs", lambda **k: 0)
    monkeypatch.setattr(at.archive_db, "requeue_dead_owner_jobs", lambda: 0)
    monkeypatch.setattr(at.archive_db, "worker_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(at, "_load_parakeet", lambda provider="cpu": object())
    monkeypatch.setattr(at, "_parakeet_global", None)
    monkeypatch.setattr(at, "_shared_models", {})
    monkeypatch.setattr(at, "_WORKER_STOP", threading.Event())

    def never_finishes(job_row, *, multi=False):
        time.sleep(30.0)  # the pass's budget expires while this is in flight
        return {"job_id": job_row["id"]}

    monkeypatch.setattr(at, "_process_job", never_finishes)

    at._run_worker(once=True, poll_interval=0.1, max_workers=1)

    row = _row(job)
    assert row["status"] == "queued", (
        "the budget break left the row 'running' against a dying pid — the next "
        "claim would charge an attempt for work this pass already did"
    )
    assert row["attempts"] == 1, "the budget break must not spend an attempt"
    assert row["progress"] == 0.5
    # DISCRIMINATES THE CALL SITE, not just the helper: the `finally` also
    # releases the same `pending` rows, with the same CAS and the same
    # attempt/progress outcome, so every assertion above holds even with the
    # budget-break release deleted. `error` is the only column that names WHO
    # released it.
    assert "budget" in (row["error"] or ""), (
        "the budget break itself must be the releaser, not the stop-path "
        f"finale (error was {row['error']!r})"
    )
    # The pid is KEPT as the executor-alive marker (a mid-flight pool thread can
    # still be inside a native call), so the claim can refuse this row until the
    # process is really gone. Clearing it here is what allowed two executors of
    # one VOD.
    assert row["worker_pid"] is not None, (
        "the release cleared worker_pid, so a still-live executor's row is "
        "immediately claimable — the double-run this marker prevents"
    )


def test_the_stop_signal_releases_every_row_this_pid_owns():
    """The handler's form: no id list, so every row owned by THIS pid goes back.

    The stop-signal handler runs before the loop can hand back its `pending`
    map, and `worker_server` kills the tree 3 s later; without this form the
    rows are left 'running' against a pid that is already dead.
    """
    job = "transcribe-twitch-interrupt-signal"
    # The release form here takes NO id list, so it sweeps every 'running' row
    # owned by THIS pid. Another file's test can leave such a row in the shared
    # DB (measured: 'assert 2 == 1' only when run with the wider slice), so the
    # arm pins the population it measures instead of assuming it.
    archive_db.execute(
        "UPDATE archive_jobs SET status = 'queued', worker_pid = NULL "
        "WHERE status = 'running' AND worker_pid = ? AND id != ?",
        (os.getpid(), job),
    )
    archive_db.enqueue_job(job, "transcribe", "twitch", "interrupt-signal")
    archive_db.execute(
        "UPDATE archive_jobs SET status = 'running', worker_pid = ?, attempts = 2, "
        "progress = 0.4, work_heartbeat = ?, heartbeat = ? WHERE id = ?",
        (os.getpid(), archive_db._now_iso(), archive_db._now_iso(), job),
    )
    # A neighbour owned by another pid must survive the sweep.
    other = "transcribe-twitch-interrupt-neighbour"
    archive_db.enqueue_job(other, "transcribe", "twitch", "interrupt-neighbour")
    archive_db.execute(
        "UPDATE archive_jobs SET status = 'running', worker_pid = ?, attempts = 2 "
        "WHERE id = ?",
        (os.getpid() + 1, other),
    )

    moved = at._release_interrupted_claims(None, "worker stop")

    assert moved == 1
    row = _row(job)
    assert row["status"] == "queued" and row["attempts"] == 2 and row["progress"] == 0.4
    assert _row(other)["status"] == "running", "another pid's row must never be released"


def _drain_claims(limit: int = 25) -> list:
    """Claim until nothing is left (or *limit*), returning the ids claimed.

    The transcribe lane cap is 1 by default and the rows are ordered by
    priority/duration, so an arm that inspects ONE `_claim_next_job()` result is
    measuring the claim ORDER, not the guard. Draining makes the arm assert
    "this row appeared / did not appear", which is the question it means to ask.
    """
    seen = []
    for _ in range(limit):
        got = at._claim_next_job()
        if got is None:
            break
        seen.append(got.get("id"))
    return seen


def test_a_row_released_while_this_process_still_runs_it_is_not_reclaimable():
    """THE SAME-PROCESS DOUBLE-RUN (reviewer finding 1, verified 2026-11-12).

    `_release_interrupted_claims` fires while the pool threads it releases are
    still inside native ffmpeg/ASR calls: `--once` abandons them with
    `pool.shutdown(wait=False)` + `os._exit`, and a supervisor stop/start cycle
    leaves the loop alive. Clearing `worker_pid` made that row claimable in that
    exact window, so the same process could start a SECOND executor of the VOD
    it was still transcribing: two HLS pulls into the same `part-*.flac`, a
    corrupt FLAC and a transcript written from garbage.

    A live pid alone cannot answer this (it is this process), which is why the
    `pid != os.getpid()` exemption was a hole. `_INFLIGHT_JOBS` is the answer.

    THE ARM PROVES BOTH HALVES IN ONE TEST, and that is not cosmetic: asserting
    only "the claim did not return this row" passes VACUOUSLY whenever some other
    row holds the transcribe lane cap and every claim returns None. Measured
    exactly that way — a reviewer's revert of `_still_executing` to always-False
    left this arm GREEN, because a neighbour test's `running` row spent the only
    lane. So the same test also asserts that the claim DOES return the row once
    the in-flight mark clears: a cap that blocks everything now fails the second
    half instead of silently satisfying the first.
    """
    job = "transcribe-twitch-interrupt-live-owner"
    # Spend no lane on rows this arm does not measure: the cap is 1 by default,
    # so any other 'running' transcribe row makes every claim return None.
    archive_db.execute(
        "UPDATE archive_jobs SET status = 'queued', worker_pid = NULL, "
        "work_heartbeat = NULL WHERE status = 'running' AND id != ?",
        (job,),
    )
    _claim(job, os.getpid())
    at._release_interrupted_claims([job], "--once budget")

    row = _row(job)
    assert row["status"] == "queued"
    assert row["worker_pid"] == os.getpid()

    # The executor is STILL inside the job (what `_process_job` records).
    # DRAIN, do not take "the first claim": the transcribe lane cap is 1 by
    # default, so the claim order decides which row a single call returns and
    # a neighbour test's row can sit in front of ours.
    at._inflight_mark(job)
    try:
        during = _drain_claims()
    finally:
        at._inflight_clear(job)
    assert job not in during, (
        "the claim took a row this process is still executing - two executors "
        f"of one VOD would interleave two pulls into the same part-*.flac "
        f"(claimed: {during})"
    )

    # The control half: with the mark cleared, the SAME row must be claimable.
    # Without this, a lane cap that refuses everything makes the assertion
    # above pass for the wrong reason - which is exactly how a reviewer's
    # revert of `_still_executing` to always-False left this arm GREEN.
    after = _drain_claims()
    assert job in after, (
        "the row must be claimable once this process finished it - otherwise the "
        f"half above proved nothing (claimed: {after})"
    )


def test_the_same_row_is_claimable_once_this_process_finishes_it():
    """The other half of the same-process arm: the guard must not stick.

    Once `_process_job`'s `finally` clears the in-flight mark the process is
    DONE with the row, and refusing it on the recorded pid alone would strand
    every row a long-lived worker ever released.
    """
    job = "transcribe-twitch-interrupt-finished"
    _claim(job, os.getpid())
    at._release_interrupted_claims([job], "--once budget")

    assert not at._inflight_has(job), "the release itself must not mark it in flight"
    seen: list[str] = []
    for _ in range(20):
        got = at._claim_next_job()
        if got is None:
            break
        seen.append(str(got.get("id")))
        if got.get("id") == job:
            break
    assert job in seen, (
        "a row this process already finished must be claimable again, or every "
        f"released row strands (claimed: {seen})"
    )


def test_another_live_process_still_executing_the_row_blocks_the_claim():
    """The CROSS-PROCESS arm: a sibling worker, or the old tree still dying."""
    job = "transcribe-twitch-interrupt-other-pid"
    _claim(job, os.getpid())
    at._release_interrupted_claims([job], "--once budget")
    # A live pid that is NOT this process (the parent is alive by construction),
    # with a fresh release stamp.
    other = os.getppid()
    archive_db.execute(
        "UPDATE archive_jobs SET worker_pid = ?, updated_at = ? WHERE id = ?",
        (other, archive_db._now_iso(), job),
    )
    claimed = at._claim_next_job()
    assert claimed is None or claimed.get("id") != job, (
        "the claim took a row another LIVE process may still be transcribing"
    )


def test_a_released_row_becomes_claimable_once_the_hold_expires():
    """The bound: a recycled pid must not park a row forever."""
    job = "transcribe-twitch-interrupt-stale-hold"
    _claim(job, os.getpid())
    at._release_interrupted_claims([job], "--once budget")
    # Age the release past the hold, the way real time would.
    archive_db.execute(
        "UPDATE archive_jobs SET updated_at = ?, heartbeat = ? WHERE id = ?",
        (
            archive_db._now_iso_plus(-(at._RELEASED_OWNER_HOLD_S + 60.0)),
            archive_db._now_iso_plus(-(at._RELEASED_OWNER_HOLD_S + 60.0)),
            job,
        ),
    )
    # Drain: the module-scoped DB may hold other tests' claimable rows, so this
    # asserts the row APPEARS in the claim order, not that it comes first.
    seen: list[str] = []
    for _ in range(20):
        got = at._claim_next_job()
        if got is None:
            break
        seen.append(str(got.get("id")))
        if got.get("id") == job:
            break
    assert job in seen, (
        "a released row past the hold must be claimable again - Windows recycles "
        f"pids, so a live pid alone cannot hold a row forever (claimed: {seen})"
    )
