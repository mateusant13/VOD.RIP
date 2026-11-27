"""A transcribe LANE must be held by proven work, never by a heartbeat alone.

MEASURED DEFECT (live archive, 2026-11-09 21:12:09Z -> 21:15:03Z, 130 s
sample with `G:/Temp/probe-ffmpeg.py`):

    transcribe-kick-72e564c1  status=running  worker_pid=43960  alive=False
    heartbeat=2026-11-10T00:12:09Z (frozen)   ffmpeg children: 0
    FLAC write 0.0 KB/s   network 0.0 KB/s   cpu 0.0 %
    dues: 645 rows, shortest 10 s, `claim_gate_reason()` =
      "cap=1 held by ... — one VOD at a time is the configured policy, not a
       stall"

The row was a GHOST the `--once` pass had claimed and then walked away from,
and the cap counted it for the whole 45-minute heartbeat window because the
fetch watchdog stamps `work_heartbeat` every 5 min whether or not a byte moved.
So the only lane on this box was held by a pid that no longer existed, and the
diagnostic certified it as healthy.

THE FIX (two halves, both here):
  * `_live_transcribe_lanes` — a 'running' transcribe row holds a lane only
    while (a) its WORK mark moved inside `_TRANSCRIBE_WORK_WINDOW_S` and (b) its
    recorded owner pid is alive. The cap and `claim_gate_reason()` read the SAME
    predicate, so the sentence and the gate cannot disagree.
  * the claim's stale-reclaim cutoff is the SAME window, so the row the gate
    stops counting is also the row the claim RECOVERS in that same pass — the
    escape cannot lag the gate.

RED ARMS: `test_a_dead_owner_does_not_hold_the_lane` and
`test_a_stale_work_mark_does_not_hold_the_lane` both failed before the fix
(claim -> None: the ghost shut the queue). The last three tests pin what must
NOT change: a live executor still enforces one VOD at a time, the window
boundary belongs to the live side, and chat keeps draining.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess as sp
from services.hidden_spawn import no_window_kwargs
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Pin this module to its OWN scratch DB before archive_db is imported — same
# pattern as test_stale_transcribe_reclaim_cap_gate.py (a leftover 'running'
# row from another module makes the concurrency cap read as saturated and the
# result depends on run order).
_TMP = Path(tempfile.mkdtemp(prefix="cap-work-window-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

import pytest  # noqa: E402

from services import archive_db  # noqa: E402
from services import archive_transcribe as at  # noqa: E402
from services.archive_transcribe import (  # noqa: E402
    _TRANSCRIBE_WORK_WINDOW_S,
    _claim_next_job,
    _release_unrun_claim,
)

WINDOW_S = _TRANSCRIBE_WORK_WINDOW_S


@pytest.fixture(scope="module", autouse=True)
def _module_scratch_db():
    prev_env = os.environ.get("VODRIP_ARCHIVE_DB")
    os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)
    with archive_db._lock:
        prev_conn, prev_ready = archive_db._conn, archive_db._schema_ready
        archive_db._conn = None
        archive_db._schema_ready = False
    archive_db.get_conn()
    yield
    with archive_db._lock:
        archive_db._conn, archive_db._schema_ready = prev_conn, prev_ready
    if prev_env is None:
        os.environ.pop("VODRIP_ARCHIVE_DB", None)
    else:
        os.environ["VODRIP_ARCHIVE_DB"] = prev_env


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM worker_heartbeats")
    at._transcribe_cap[0] = 1
    monkeypatch.setattr(at, "youtube_gate_active", lambda: False, raising=False)
    monkeypatch.setattr(at.queue_policy, "active_focus", lambda: None, raising=False)
    yield
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM worker_heartbeats")
    at._transcribe_cap[0] = 0


def _iso(seconds_ago: float = 0.0) -> str:
    return (
        datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    ).isoformat(timespec="seconds")


def _running(job_id: str, vid: str, *, pid, work_age_s: float, heartbeat_age_s: float = 0.0):
    """A 'running' transcribe row with an explicitly chosen pid and work age."""
    archive_db.enqueue_job(job_id, "transcribe", "twitch", vid)
    archive_db.update_job(job_id, status="running", progress=0.4)
    archive_db.execute(
        "UPDATE archive_jobs SET worker_pid=?, heartbeat=?, updated_at=?,"
        " work_heartbeat=? WHERE id=?",
        (pid, _iso(heartbeat_age_s), _iso(heartbeat_age_s), _iso(work_age_s), job_id),
    )
    return job_id


def _queued(job_id: str, vid: str, *, next_retry_at=None) -> None:
    archive_db.enqueue_job(job_id, "transcribe", "twitch", vid)
    archive_db.update_job(job_id, status="queued")
    if next_retry_at:
        archive_db.execute(
            "UPDATE archive_jobs SET next_retry_at=? WHERE id=?", (next_retry_at, job_id))


def _row(job_id: str) -> dict:
    r = archive_db.query("SELECT * FROM archive_jobs WHERE id=?", (job_id,))
    return dict(r[0]) if r else {}


def _dead_pid() -> int:
    """A pid that HAS existed and is now gone — the live ghost's shape."""
    proc = sp.Popen([sys.executable, "-c", "pass"], **no_window_kwargs())
    proc.wait(timeout=30)
    return proc.pid


# ------------------------------------------------------------ the RED arms
def test_a_dead_owner_does_not_hold_the_lane():
    """THE ARM. Fresh heartbeat, FRESH work mark, owner process gone.

    This is the live row at 21:12Z exactly: the fetch watchdog had just stamped
    the work mark (so the work-window clause alone would still count it), and
    the pid was already dead. Before the fix the claim returned None and all 645
    rows waited; after it, the queue flows.
    """
    dead = _dead_pid()
    _running("transcribe-twitch-ghost", "ghost", pid=dead, work_age_s=0.0)
    _queued("transcribe-twitch-next", "next")

    claimed = _claim_next_job()
    assert claimed is not None, (
        "a 'running' row owned by a DEAD pid still holds the only lane: the "
        "queue cannot move while a ghost counts toward the cap")
    assert claimed["id"] == "transcribe-twitch-next", claimed["id"]


def test_a_stale_work_mark_does_not_hold_the_lane():
    """Fresh heartbeat, work mark older than the window, owner pid unknown.

    The lane must be FREE: either the wedged row is recovered by the claim (the
    designed escape — see the next test) or the queued row starts. What must not
    happen is the ghost counting as a working lane.
    """
    _running(
        "transcribe-twitch-wedged", "wedged", pid=None,
        work_age_s=WINDOW_S + 120.0, heartbeat_age_s=0.0,
    )
    _queued("transcribe-twitch-next2", "next2")

    lanes, rejected = at._live_transcribe_lanes()
    assert lanes == 0, ("a row whose WORK mark has not moved for longer than the "
                        "window still counts as a lane")
    assert rejected, "the rejection was not reported"

    claimed = _claim_next_job()
    assert claimed is not None, (
        "nothing was claimable while a wedged row held the only lane")
    assert claimed["id"] in ("transcribe-twitch-wedged", "transcribe-twitch-next2")


def test_the_gate_diagnostic_names_the_rejection():
    """The sentence a reader gets must be the fact, not "configured policy"."""
    _running("transcribe-twitch-ghost2", "ghost2", pid=_dead_pid(), work_age_s=0.0)
    at._transcribe_cap[0] = 1
    _queued("transcribe-twitch-q9", "q9")

    lanes, rejected = at._live_transcribe_lanes()
    assert lanes == 0, lanes
    assert rejected and "gone" in rejected[0][1], rejected
    reason = at.claim_gate_reason()
    assert "gone" in reason, reason
    assert "configured policy" not in reason, reason


def test_the_same_window_is_the_reclaim_escape():
    """A row past the work window must be RECOVERED by the claim, not merely
    uncounted — two windows is what let the gate and the escape disagree."""
    _running(
        "transcribe-twitch-wedge", "wedge", pid=os.getpid(),
        work_age_s=WINDOW_S + 120.0, heartbeat_age_s=0.0,
    )
    _queued("transcribe-twitch-fresh", "fresh")

    claimed = _claim_next_job()
    assert claimed is not None, "nothing was claimable at all"
    assert claimed["id"] == "transcribe-twitch-wedge", (
        "the claim started a SECOND row beside a wedged one instead of "
        "reclaiming it: %s" % claimed["id"])
    assert int(_row("transcribe-twitch-wedge")["attempts"] or 0) == 1


# ---------------------------------------------------- what must NOT change
def test_a_live_executor_still_enforces_one_vod_at_a_time():
    _running("transcribe-twitch-live", "live", pid=os.getpid(), work_age_s=0.0)
    _queued("transcribe-twitch-blocked", "blocked")

    assert _claim_next_job() is None, (
        "a live, working VOD must still hold the only lane")
    assert int(_row("transcribe-twitch-live")["attempts"] or 0) == 0


def test_the_window_boundary_belongs_to_the_live_side():
    _running(
        "transcribe-twitch-onslow", "onslow", pid=os.getpid(),
        work_age_s=WINDOW_S - 60.0,
    )
    _queued("transcribe-twitch-behind", "behind")

    assert _claim_next_job() is None, (
        "a row that stamped work 60 s inside the window is live work")


def test_chat_is_never_blocked_by_a_ghost():
    _running("transcribe-twitch-ghost3", "ghost3", pid=_dead_pid(), work_age_s=0.0)
    _queued("chat-twitch-c1", "c1")
    archive_db.execute(
        "UPDATE archive_jobs SET kind='chat' WHERE id='chat-twitch-c1'")

    claimed = _claim_next_job()
    assert claimed is not None, "nothing claimable behind a ghost"
    assert claimed["kind"] == "chat", claimed["kind"]


# ------------------------------------------------ the claimed-but-unrun ghost
def test_a_claim_can_be_excluded_so_it_is_never_moved():
    """`--once` must not claim a row it has already run in this pass."""
    _queued("transcribe-twitch-seen", "seen")
    _queued("transcribe-twitch-other", "other")

    claimed = _claim_next_job(exclude_ids=["transcribe-twitch-seen"])
    assert claimed is not None
    assert claimed["id"] == "transcribe-twitch-other", claimed["id"]
    assert _row("transcribe-twitch-seen")["status"] == "queued", (
        "an excluded row must not be touched by the claim")

    assert _claim_next_job(
        exclude_ids=["transcribe-twitch-seen", "transcribe-twitch-other"]
    ) is None


def test_an_unrun_claim_is_handed_back_without_spending_an_attempt():
    """The ghost factory: claim, decide not to run, walk away.

    Before the fix there was no way back and the row stayed 'running' under a
    pid that then exited (the live 21:12Z row).
    """
    _queued("transcribe-twitch-abandon", "abandon")
    claimed = _claim_next_job()
    assert claimed is not None and claimed["id"] == "transcribe-twitch-abandon"
    before = _row("transcribe-twitch-abandon")
    assert before["status"] == "running" and before["worker_pid"] == os.getpid()

    assert _release_unrun_claim("transcribe-twitch-abandon") is True

    after = _row("transcribe-twitch-abandon")
    assert after["status"] == "queued", after
    assert after["worker_pid"] is None, after
    assert int(after["attempts"] or 0) == int(before["attempts"] or 0), (
        "an unrun claim spent an attempt: %r -> %r" % (before["attempts"], after["attempts"]))
    assert after["next_retry_at"] is None, after
    # ... and it is immediately claimable again.
    again = _claim_next_job()
    assert again is not None and again["id"] == "transcribe-twitch-abandon"


def test_release_never_steals_a_row_another_executor_took():
    _queued("transcribe-twitch-taken", "taken")
    assert _claim_next_job() is not None
    archive_db.execute(
        "UPDATE archive_jobs SET worker_pid=? WHERE id='transcribe-twitch-taken'",
        (os.getpid() + 1,),
    )
    assert _release_unrun_claim("transcribe-twitch-taken") is False
    assert _row("transcribe-twitch-taken")["status"] == "running"


def test_claim_stamps_work_and_the_row_counts():
    """Sanity: a claim is itself a work mark, so a freshly claimed row holds the
    lane (this is what the `--once` pass relied on and never got)."""
    _queued("transcribe-twitch-freshclaim", "freshclaim")
    assert _claim_next_job() is not None
    row = _row("transcribe-twitch-freshclaim")
    assert row["work_heartbeat"], row
    lanes, rejected = at._live_transcribe_lanes()
    assert lanes == 1 and not rejected, (lanes, rejected)
