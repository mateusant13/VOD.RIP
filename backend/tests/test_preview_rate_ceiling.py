"""The preview fill fetches through a declared byte-rate budget.

MEASURED 2026-11-08 on this box: with the instant-preview fill running, the I:
volume sat at busy=193 %, q_avg=1.93, 51.5 ms/op and the owner felt an
interactive stutter. The fill pulled four-second clips as fast as the line
would go. The budget is the ceiling that keeps the fill cheap without removing
anything: a 4 s 720p clip is ~2.2 MB, so 4 MB/s is still eight times the clip's
own playback rate.

Two things must hold, and they are what this file tests:
  1. the preview caller NAMES the budget (a cap nobody passes is a comment);
  2. the budget is a bucket SHARED by the parallel fetchers, so N workers
     reach the ceiling together instead of each getting 1/N of it.
"""
import threading
import time

from services.instant_preview import PREVIEW_MAX_RATE_BPS, _download_range
from services.ytdlp_hls import RateCeiling, _ceiling_for


def test_a_user_download_gets_no_ceiling():
    assert _ceiling_for(None) is None
    assert _ceiling_for(0) is None


def test_the_bucket_bounds_the_aggregate_rate_of_many_fetchers():
    rate = 1_600_000
    ceiling = RateCeiling(rate)
    chunk = 100_000
    per_thread = 4
    threads = [
        threading.Thread(target=lambda: [ceiling.pace(chunk) for _ in range(per_thread)])
        for _ in range(4)
    ]
    started = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.monotonic() - started
    moved = chunk * per_thread * len(threads)
    # 400 KB at 1.6 MB/s = 0.25 s of budget. The first chunk is free (the
    # bucket starts "now"), so the floor is (moved - chunk) / rate.
    floor = (moved - chunk) / rate
    assert elapsed >= floor * 0.9, f"{moved} bytes took {elapsed:.3f}s, floor {floor:.3f}s"
    # ...and it must not be a sleep-per-chunk serialization: 4 threads at the
    # shared rate finish in about the aggregate time, not 4x it.
    assert elapsed < floor * 3, f"bucket serialized the fetchers: {elapsed:.3f}s"


def test_the_preview_caller_names_the_budget(monkeypatch):
    seen = {}

    def fake_download_video_sync(**kwargs):
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr(
        "services.ytdlp_download.download_video_sync", fake_download_video_sync
    )
    from pathlib import Path

    _download_range(
        "https://www.twitch.tv/videos/1", Path("tmp/x.mp4"), 0.0, 4.0
    )
    assert seen["max_rate_bps"] == PREVIEW_MAX_RATE_BPS, seen
    # The budget must remain a BACKGROUND courtesy: a few MB/s, not a slow lane.
    assert 2 * 1024 * 1024 <= PREVIEW_MAX_RATE_BPS <= 8 * 1024 * 1024
