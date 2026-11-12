"""The empty pass NAMES its gate — "cap/gate/stale" was a menu, not an answer.

MEASURED 2026-11-09, `backend/logs/worker.log`: 14 empty passes in 30 minutes,
each printing

    worker exited rc=0 with open rows — nothing was claimable this pass (cap/gate/stale)

while 643 transcribe rows stood ready. Read from the DB, the state was HEALTHY:

    transcribe queued 645 · ready-now 643 · running 1
    running row's heartbeat 2026-11-09T23:58:49Z (one minute old)

That single live row holds the configured cap of 1, so every transcribe row is
correctly left alone. The defect is the sentence: it lists three possibilities and
names none, so the owner (or the next lane) has to open a DB session to learn the
queue is fine — twice today.

These arms pin the four states `claim_gate_reason()` must tell apart. The
cap-held arm is the live one; the others keep the function from being a constant.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Own scratch DB before archive_db is imported — same pattern as
# test_stale_transcribe_reclaim_cap_gate.py (a leftover 'running' row from another
# module makes the cap read as saturated and the result depends on run order).
_TMP = Path(tempfile.mkdtemp(prefix="claim-reason-"))
_DB = _TMP / "archive.db"
sqlite3.connect(str(_DB)).close()
os.environ["VODRIP_ARCHIVE_DB"] = str(_DB)

import pytest  # noqa: E402

from services import archive_db  # noqa: E402
from services import archive_transcribe as at  # noqa: E402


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
    at._detect_device.cache_clear()
    monkeypatch.setattr(at, "youtube_gate_active", lambda: False)
    monkeypatch.setattr(at.queue_policy, "active_focus", lambda: None)
    at._RAM_PAUSE_SEEN[0] = 0.0
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM worker_heartbeats")
    yield
    archive_db.execute("DELETE FROM archive_jobs")
    archive_db.execute("DELETE FROM worker_heartbeats")
    at._detect_device.cache_clear()


def _queued(job_id: str, vid: str, kind: str = "transcribe") -> None:
    archive_db.enqueue_job(job_id, kind, "twitch", vid)
    archive_db.update_job(job_id, status="queued")


def _heartbeat_now(job_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    archive_db.execute(
        "UPDATE archive_jobs SET heartbeat=?, updated_at=?, work_heartbeat=? WHERE id=?",
        (now, now, now, job_id))


def test_one_live_row_under_the_cap_is_named_as_the_cap_not_as_a_mystery(monkeypatch):
    """THE LIVE STATE: cap 1, one heartbeating transcribe row, 643 rows ready.

    The sentence must name the cap and the holding job — and must NOT claim a
    claim defect, because none happened.
    """
    monkeypatch.setattr(at.queue_policy, "transcribe_job_concurrency", lambda: 1)
    at._transcribe_cap[0] = 1
    archive_db.enqueue_job("transcribe-twitch-live", "transcribe", "twitch", "live")
    archive_db.update_job("transcribe-twitch-live", status="running", progress=0.4)
    _heartbeat_now("transcribe-twitch-live")
    for i in range(3):
        _queued(f"transcribe-twitch-q{i}", f"q{i}")

    why = at.claim_gate_reason()

    assert "cap=1" in why, why
    assert "transcribe-twitch-live" in why, why
    assert "CLAIM DEFECT" not in why, why


def test_no_running_row_and_ready_work_is_a_claim_defect(monkeypatch):
    """Nothing holds the cap and a row is due: the next reader must be told this
    is NOT a gate — a silent gate story is how the 2026-11-08 orphan held 943
    rows for a day."""
    monkeypatch.setattr(at.queue_policy, "transcribe_job_concurrency", lambda: 1)
    at._transcribe_cap[0] = 1
    _queued("transcribe-twitch-pending", "pending")

    why = at.claim_gate_reason()

    assert "CLAIM DEFECT" in why, why
    assert "1 row(s) are due" in why, why


def test_a_retry_backoff_is_named_as_the_backoff(monkeypatch):
    """Every open row inside its own retry window is a legitimate empty pass, and
    the sentence says so instead of blaming a cap that is open."""
    monkeypatch.setattr(at.queue_policy, "transcribe_job_concurrency", lambda: 1)
    at._transcribe_cap[0] = 1
    _queued("transcribe-twitch-backoff", "backoff")
    future = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(timespec="seconds")
    archive_db.execute("UPDATE archive_jobs SET next_retry_at=? WHERE id=?",
                       (future, "transcribe-twitch-backoff"))

    why = at.claim_gate_reason()

    assert "retry backoff" in why, why
    assert "CLAIM DEFECT" not in why, why


def test_the_user_focus_is_named_when_the_cap_is_open(monkeypatch):
    monkeypatch.setattr(at.queue_policy, "transcribe_job_concurrency", lambda: 0)
    at._transcribe_cap[0] = 0
    monkeypatch.setattr(at.queue_policy, "active_focus", lambda: ("youtube", "abc123"))
    _queued("transcribe-youtube-abc123", "abc123")

    why = at.claim_gate_reason()

    assert "user focus on youtube abc123" in why, why


def test_a_governor_ram_pause_is_named_instead_of_the_word_defect(monkeypatch):
    """The pause that actually starved this queue (measured 2026-11-10).

    `ram_pause()` is a machine-wide predicate (physical RAM >= 80 %) that stays
    up for hours on this box because of other projects' processes, and the refill
    used to `break` on it before the first claim: 732 rows due, every pass empty,
    and this function could only say CLAIM DEFECT. When the pause was up and the
    claim returned nothing, the sentence must name it.
    """
    import time as _time

    monkeypatch.setattr(at.queue_policy, "transcribe_job_concurrency", lambda: 1)
    at._transcribe_cap[0] = 1
    _queued("transcribe-twitch-starved", "starved")
    at._RAM_PAUSE_SEEN[0] = _time.monotonic()

    why = at.claim_gate_reason()

    assert "RAM pause" in why, why
    assert "CLAIM DEFECT" not in why, why
    assert "1 row(s) are due" in why, why


def test_a_stale_ram_pause_note_does_not_mask_a_real_claim_defect(monkeypatch):
    """The note expires: a pause seen minutes ago must not exonerate a defect now."""
    monkeypatch.setattr(at.queue_policy, "transcribe_job_concurrency", lambda: 1)
    at._transcribe_cap[0] = 1
    _queued("transcribe-twitch-late", "late")
    at._RAM_PAUSE_SEEN[0] = 1.0  # monotonic 1.0 s: ancient

    why = at.claim_gate_reason()

    assert "CLAIM DEFECT" in why, why
