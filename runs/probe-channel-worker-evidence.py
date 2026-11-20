"""Per-worker evidence: WHERE the channel pool's workers go.

Drives the REAL ``backfill_original_titles`` (services/archive_ytdlp.py) and the
REAL priority gate (services/ytdlp_guard.py) with only the network leaf stubbed,
and measures:

  A. the throttle cost per candidate row (the function sleeps 1.5 s per row);
  B. what one channel/videos response costs the pool
     (limit=100 => candidates x (throttle + fetch));
  C. the user-visible consequence: put that work on a 6-worker pool and time a
     submission made afterwards (the clips click).

Run from backend/:  py -3 ../runs/probe-channel-worker-evidence.py
"""
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
os.chdir(os.path.join(ROOT, "backend"))

from services import archive_ytdlp  # noqa: E402

print("=== A. real _original_throttle_wait(), 5 consecutive calls ===")
t0 = time.perf_counter()
for _ in range(5):
    archive_ytdlp._original_throttle_wait()
per_call = (time.perf_counter() - t0) / 5
print(f"throttle per candidate row: {per_call * 1000:.0f} ms "
      f"(source: _ORIGINAL_MIN_GAP_S={archive_ytdlp._ORIGINAL_MIN_GAP_S})")

ROWS = 8
fake_rows = [{"video_id": "dQw4w9WgXcQ"} for _ in range(ROWS)]

print(f"\n=== B. real backfill_original_titles(limit=100) with {ROWS} candidates ===")
archive_ytdlp.archive_db.videos_missing_original_title = lambda *a, **k: list(fake_rows)
import services.youtube_innertube as yt_innertube  # noqa: E402

_orig_meta = yt_innertube.innertube_original_meta


def _fake_meta(_vid):  # leaf only: the network
    return {"title": "t", "language": "en"}


yt_innertube.innertube_original_meta = _fake_meta

t0 = time.perf_counter()
report = archive_ytdlp.backfill_original_titles("probe-channel", limit=100)
wall = time.perf_counter() - t0
print(f"{ROWS} candidates took {wall:.1f}s -> report={report}")
print(f"extrapolated for the route's real limit=100: "
      f"{wall / ROWS * 100:.0f}s inside ONE pool worker, no wait_for around it")

print("\n=== C. user miss: 6 such tasks on the 6-worker pool, then a 'clips' submit ===")
pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="probe-channel")
gate = threading.Event()


def parked():
    gate.wait(60)  # stands in for one backfill holding a worker


blocks = [pool.submit(parked) for _ in range(6)]
time.sleep(0.2)
print("workers alive:", len(pool._threads), "queued:", pool._work_queue.qsize())
t0 = time.perf_counter()
user = pool.submit(lambda: "clips answered")
time.sleep(2.0)
print(f"after 2.0s the user task is done={user.done()} "
      f"queued={pool._work_queue.qsize()} (it never got a worker)")
gate.set()
print(f"user task finally answered after {time.perf_counter() - t0:.1f}s")
user.result(timeout=30)
pool.shutdown(wait=True)
yt_innertube.innertube_original_meta = _orig_meta
