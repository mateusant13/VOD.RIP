#!/usr/bin/env python3
"""Measure the live-strip detection bound on the real saved-channel population.

Run from the repo root, caged (the CPU cap is on THIS probe, never the product):

    PYTHONPATH=I:/!watcher py -3 -m watcher run --cpu 10 --single live-detect-verify -- \
        py -3 scripts/verify-live-detection-latency.py

Real code (`routers.live`), real saved channels (read from the running API),
real platform reads for the refresh wave. Cache writes are redirected to a
scratch dir so the owner's app data is never touched. The same script runs
before and after the fast-detection split; the arms print numbers, not stories.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import as_completed
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import psutil  # noqa: E402

from routers import live as L  # noqa: E402
from services import archive_db  # noqa: E402

archive_db.upsert_channel_avatar = lambda *a, **k: None
_scratch = Path(tempfile.mkdtemp(prefix="live-detect-verify-"))
L._live_cache_path = lambda: _scratch / "live_status_cache.json"
L._save_live_status_cache = lambda: None

with urllib.request.urlopen("http://127.0.0.1:7897/api/settings", timeout=20) as r:
    saved = json.load(r).get("saved_channels") or []
channels = [c for c in saved if c.get("id")]
assert channels, "no saved channels: the probe would be vacuous"

# A channel currently LIVE upstream, used for the "went live" transition arm.
with urllib.request.urlopen("http://127.0.0.1:7897/api/channels/live-status", timeout=20) as r:
    upstream = json.load(r).get("statuses") or {}
live_ids = [cid for cid, v in upstream.items()
            if v.get("live") and str(cid).startswith("idx_")]
assert live_ids, "no live upstream channel: the transition arm would be vacuous"
transition_id = live_ids[0]
transition_ch = next((c for c in channels if str(c.get("id")) == transition_id), None)
transition_ch = transition_ch or next(
    (c for c in channels if str(c.get("id")) == transition_id),
    {"id": transition_id, "twitchSlug": "summit1g"},
)

proc = psutil.Process()
cores = psutil.cpu_count()
FAST_AVAILABLE = hasattr(L, "_LIVE_PROBE_TTL_SEC")


def cpu_now() -> float:
    t = proc.cpu_times()
    return t.user + t.system


def banner(label: str) -> None:
    print(f"\n--- {label} ---", flush=True)


def clear_cache() -> None:
    with L._LIVE_STATUS_LOCK:
        L._LIVE_STATUS_CACHE.clear()
        L._LIVE_REFRESH_INFLIGHT.clear()
    L._LIVE_REFRESH_BACKOFF.clear()


class RecordingPool:
    """Never executes: proves the endpoint never waits on a platform fetch."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, *args, **kwargs):
        from concurrent.futures import Future

        self.calls.append((fn.__name__, args, kwargs))
        return Future()


original_pool = L._LIVE_WARM_POOL
original_settings = L.settings_mgr
L.settings_mgr = SimpleNamespace(get=lambda: SimpleNamespace(saved_channels=channels))

banner("POPULATION / MACHINE")
print(
    f"pid={proc.pid} cores={cores} caged={os.environ.get('VODRIP_CAGED')} "
    f"cpu_before={cpu_now():.2f}s"
)
print(
    f"saved={len(channels)} kick={sum(bool(c.get('kickSlug')) for c in channels)} "
    f"twitch={sum(bool(c.get('twitchSlug')) for c in channels)} "
    f"youtube={sum(bool(c.get('youtubeSlug')) for c in channels)}"
)
print(
    f"mode={'FAST_SPLIT' if FAST_AVAILABLE else 'OLD_FULL_PATH'} "
    f"status_ttl={L._LIVE_STATUS_TTL_SEC:.0f}s "
    + (f"probe_ttl={L._LIVE_PROBE_TTL_SEC:.0f}s" if FAST_AVAILABLE else "probe_ttl=n/a")
)

banner("A) WARM CACHE: endpoint latency + first response already carries a LIVE tile")
pool = RecordingPool()
L._LIVE_WARM_POOL = pool
try:
    clear_cache()
    now = time.monotonic()
    for i, ch in enumerate(channels):
        live_entry = (i % 4 == 0)
        L._LIVE_STATUS_CACHE[str(ch["id"])] = (now, {
            "live": ([{"is_live": True, "platform": "Twitch", "url": "u"}]
                     if live_entry else []),
            "channel_id": str(ch["id"]),
        })
    timings = []
    first_body = None
    for _ in range(3):
        t0 = time.perf_counter()
        body = L.channels_live_status_batch()
        timings.append((time.perf_counter() - t0) * 1000.0)
        first_body = first_body or body
    live_in_first = sum(1 for v in first_body["statuses"].values() if v.get("live"))
    print(f"wall_x3_ms={', '.join(f'{t:.2f}' for t in timings)} max={max(timings):.2f}ms")
    print(f"live_tiles_in_first_response={live_in_first} stale={first_body['stale']}")
    assert len(first_body["statuses"]) == len(channels)
    assert live_in_first > 0, "warm cache must paint a LIVE tile in the first response"
    assert max(timings) < 100.0, f"cached endpoint took {max(timings):.1f} ms"
finally:
    L._LIVE_WARM_POOL = original_pool

banner("B) COLD CACHE: time from first endpoint call to first LIVE tile (real wave)")
clear_cache()
t0 = time.perf_counter()
body0 = L.channels_live_status_batch()
first_stale = body0["stale"]
first_live_at = None
polls = 0
deadline = t0 + 45.0
while time.perf_counter() < deadline:
    polls += 1
    time.sleep(0.5)
    body = L.channels_live_status_batch()
    if any(v.get("live") for v in body["statuses"].values()):
        first_live_at = time.perf_counter() - t0
        break
print(
    f"first_call_stale={first_stale} polls={polls} "
    f"time_to_first_live={f'{first_live_at:.2f}s' if first_live_at else '>45s (NONE)'}"
)
clear_cache()

banner("C) TRANSITION: cached OFFLINE just before it went live -> time to LIVE tile")
# Seed a FRESH offline entry for a channel that IS live upstream. The batch
# endpoint must re-probe it and flip the tile; with a single 60 s TTL this
# transition was invisible for the rest of the TTL (plus the 300 s YT memo).
now = time.monotonic()
with L._LIVE_STATUS_LOCK:
    L._LIVE_STATUS_CACHE[transition_id] = (
        now, {"live": [], "channel_id": transition_id}
    )
L.settings_mgr = SimpleNamespace(
    get=lambda: SimpleNamespace(saved_channels=[transition_ch])
)
t0 = time.perf_counter()
flip_at = None
polls = 0
deadline = t0 + 45.0
while time.perf_counter() < deadline:
    polls += 1
    time.sleep(1.0)
    body = L.channels_live_status_batch()
    statuses = body.get("statuses") or {}
    payload = statuses.get(transition_id) or next(iter(statuses.values()), {})
    if payload.get("live"):
        flip_at = time.perf_counter() - t0
        break
print(
    f"channel={transition_id} upstream_live={[e.get('platform') for e in upstream.get(transition_id, {}).get('live', [])]} "
    f"polls={polls} offline_to_live={f'{flip_at:.2f}s' if flip_at else '>45s (NEVER)'}"
)
L.settings_mgr = SimpleNamespace(get=lambda: SimpleNamespace(saved_channels=channels))
clear_cache()

banner("D) WAVE/REFRESH PATH: wall + CPU for a bounded sample (real platform reads)")
sample = channels[:12]
c0, t0 = cpu_now(), time.perf_counter()
if FAST_AVAILABLE:
    futs = [L._LIVE_WARM_POOL.submit(L._fetch_channel_live_payload, ch, fast=True)
            for ch in sample]
else:
    futs = [L._LIVE_WARM_POOL.submit(L._fetch_channel_live_payload, ch)
            for ch in sample]
found = failed = 0
for f in as_completed(futs):
    try:
        found += bool(f.result().get("live"))
    except Exception as exc:  # noqa: BLE001
        failed += 1
        print(f"  refresh failed: {type(exc).__name__}: {exc}")
wall = time.perf_counter() - t0
cpu = cpu_now() - c0
cores_used = cpu / wall
print(
    f"sample={len(sample)} wall={wall:.2f}s cpu={cpu:.2f}s "
    f"cores={cores_used:.3f} ({100.0 * cores_used / cores:.1f}% of {cores}) "
    f"live_channels={found} failed={failed}"
)
assert failed == 0, f"{failed} refreshes raised"
print(f"cpu_after={cpu_now():.2f}s  PROBE COMPLETE")
