"""Cost of `create_warm_session` (the disk lane's GET) in-process, no server.

    pythonw.exe runs/TC-20261109-data/time-warm-session.py <video_id> [reps]

Prints one line per call. Before the `disk_only` fix the SAME session id cost a
constant 2 021 ms per call (the finalizer's upstream playlist warm).
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from services.preview.session import create_warm_session  # noqa: E402

vid = sys.argv[1] if len(sys.argv) > 1 else "1tap3CLaqr8"
reps = int(sys.argv[2]) if len(sys.argv) > 2 else 3
url = f"https://www.youtube.com/watch?v={vid}"

for i in range(reps):
    t = time.perf_counter()
    s = create_warm_session(url, 480)
    ms = (time.perf_counter() - t) * 1000
    print(f"{i} {ms:.0f}ms sid={s.session_id} kind={s.kind} "
          f"master={bool(s.master_url)} variants={len(s.variant_entries)}", flush=True)
