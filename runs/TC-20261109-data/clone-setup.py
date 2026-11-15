"""Build a one-job clone of the live archive queue for the read measurement.

The live archive (H:\\VOD.RIP-data\\archive.db) is 12 GB and a live app process
(pid 38356, `run.py`) owns its worker mutex and its 'transcribe' heartbeat, so a
`--once` child cannot legitimately run against it (run_worker's own guard says
so and exits rc=0). This script copies the SCHEMA (archive_db's own) plus the
ONE real job row and its real `videos` row, so the child claims a real job
against a real 16 kHz fetch and the real model -- while the owner's archive is
untouched.
"""
import os, sqlite3, sys
from pathlib import Path

CLONE = Path(sys.argv[1]).resolve()
REAL = Path(sys.argv[2] if len(sys.argv) > 2 else r"H:\VOD.RIP-data\archive.db")
JOB = sys.argv[3] if len(sys.argv) > 3 else "transcribe-twitch-2921255846"

CLONE.parent.mkdir(parents=True, exist_ok=True)
if CLONE.exists():
    CLONE.unlink()
os.environ["VODRIP_ARCHIVE_DB"] = str(CLONE)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from services import archive_db  # noqa: E402

archive_db._ensure_schema_ready()
con = sqlite3.connect(str(CLONE))
con.execute("ATTACH DATABASE ? AS real", (str(REAL),))
for table, where in (
    ("videos", "WHERE platform='twitch' AND video_id='2921255846'"),
    ("archive_jobs", f"WHERE id='{JOB}'"),
):
    cols = [r[1] for r in con.execute(f"PRAGMA real.table_info({table})")]
    dst = [r[1] for r in con.execute(f"PRAGMA main.table_info({table})")]
    use = [c for c in cols if c in dst]
    collist = ",".join(f'"{c}"' for c in use)
    con.execute(f"INSERT INTO main.{table} ({collist}) SELECT {collist} FROM real.{table} {where}")
    print(table, con.execute(f"select count(*) from main.{table}").fetchone()[0], "row(s)")
con.execute("UPDATE archive_jobs SET status='queued', attempts=0, error=NULL, "
            "worker_pid=NULL, heartbeat=NULL, work_heartbeat=NULL, next_retry_at=NULL")
con.commit()
con.execute("DETACH DATABASE real")
print("clone:", CLONE, CLONE.stat().st_size, "bytes")
for r in con.execute("select id,status,kind,platform,video_id from archive_jobs"):
    print(" job", r)
con.close()
