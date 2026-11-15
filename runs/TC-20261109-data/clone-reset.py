"""Reset the one-job clone to the SAME starting state before each measurement.

Both jobs back to 'queued' with 0 attempts; the SECOND job's next_retry_at is
pushed ``delay`` seconds into the future, so it is NOT claimable when the first
pass ends — the momentary gap a real queue produces (a row in its retry
backoff, a gate cooldown, an orphan 'running' row holding the cap).
"""
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

CLONE = sys.argv[1]
delay = float(sys.argv[2]) if len(sys.argv) > 2 else 45.0
con = sqlite3.connect(CLONE)
con.execute("DELETE FROM transcripts")
con.execute("DELETE FROM archive_events") if con.execute(
    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_events'"
).fetchone() else None
now = datetime.now(timezone.utc)
con.execute(
    "UPDATE archive_jobs SET status='queued', attempts=0, error=NULL, worker_pid=NULL,"
    " heartbeat=NULL, work_heartbeat=NULL, next_retry_at=NULL, progress=0.0"
)
con.execute(
    "UPDATE archive_jobs SET next_retry_at=? WHERE id='transcribe-twitch-2915471045'",
    ((now + timedelta(seconds=delay)).isoformat(timespec="seconds"),),
)
con.commit()
for r in con.execute("SELECT id, status, next_retry_at FROM archive_jobs"):
    print(r)
print("server now:", now.isoformat(timespec="seconds"))
