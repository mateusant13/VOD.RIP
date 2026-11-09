"""Two passes the way the PRE-FIX supervisor produced them, deterministically.

Each pass is a separate interpreter (a separate child). Between them the wrapper
waits at least `gap` seconds (the supervisor's EMPTY_PASS_PAUSE_S = 30, rounded
up) AND until a queued row is actually claimable by the child's own predicate
(status='queued' and next_retry_at NULL or past), so the second child is never
started early/late by luck — the BEFORE arm must find work waiting, exactly
like a respawn after a pass that ended with rows still open.
"""
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = sys.argv[1]
passes = int(sys.argv[2]) if len(sys.argv) > 2 else 2
gap = float(sys.argv[3]) if len(sys.argv) > 3 else 50.0


def _claimable() -> bool:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con = sqlite3.connect(DB)
    try:
        return bool(con.execute(
            "SELECT 1 FROM archive_jobs WHERE status='queued' "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) LIMIT 1",
            (now,),
        ).fetchone())
    finally:
        con.close()


for i in range(passes):
    rc = subprocess.run([sys.executable, str(HERE / "pass-once.py")]).returncode
    print(f"pass {i + 1}/{passes} rc={rc}", flush=True)
    if i + 1 == passes:
        break
    t0 = time.monotonic()
    time.sleep(gap)
    while not _claimable() and time.monotonic() - t0 < 240:
        time.sleep(2.0)
    print(f"  waited {time.monotonic() - t0:.0f}s for a claimable row", flush=True)
