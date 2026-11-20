"""Measure: does a user clips request queue behind background channel work?

Fires the same shape the frontend grid uses (force=1 channel/videos for real
channels -> each spawns a YouTube walk, a streams walk, an innertube clue, a
background delta refresh and a paced original-title backfill on
CHANNEL_EXECUTOR), then times the user's clips request and samples
/api/health executors.channel while it runs.

Run from the repo root:  py -3 runs/probe-channel-pool.py [tag]
"""
import json
import sys
import threading
import time
import urllib.request

BASE = "http://127.0.0.1:7897"
TAG = sys.argv[1] if len(sys.argv) > 1 else "run"

CHANNELS = ["jynxzi", "titiltei", "summit1g", "jynxzi2", "kaicenat", "xqc"]


def get(path, timeout=120):
    t0 = time.perf_counter()
    req = urllib.request.Request(BASE + path)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
        return time.perf_counter() - t0, r.status, body
    except Exception as exc:  # noqa: BLE001
        return time.perf_counter() - t0, 0, repr(exc)


def health_channel():
    _, _, body = get("/api/health", timeout=10)
    try:
        return json.loads(body)["executors"]["channel"]
    except Exception:  # noqa: BLE001
        return {"error": body[:120]}


def wave():
    """The frontend's grid refresh: one force=1 request per saved channel."""
    threads = []
    for ch in CHANNELS:
        p = (
            f"/api/channel/videos?force=1&limit=25&days=0&platforms=Kick,Twitch,YouTube"
            f"&kick_slug={ch}&twitch_login={ch}&youtube_slug={ch}&url={ch}"
        )
        t = threading.Thread(target=get, args=(p, 180), daemon=True)
        t.start()
        threads.append(t)
    return threads


samples = []
stop = threading.Event()


def sampler():
    while not stop.is_set():
        samples.append((round(time.perf_counter() - t_start, 1), health_channel()))
        time.sleep(1.0)


print(f"[{TAG}] baseline executors.channel =", health_channel())
t_start = time.perf_counter()
threads = wave()
s = threading.Thread(target=sampler, daemon=True)
s.start()
time.sleep(1.5)

# The user's click: cold cache, clips for a channel with real clips.
print(f"[{TAG}] firing user clips (jynxzi, Kick+Twitch), cache-busted")
elapsed, status, body = get(
    f"/api/channel/clips?platforms=Kick,Twitch&limit=25&page=1&days=0&sort=date"
    f"&kick_slug=jynxzi&twitch_login=jynxzi&_t={int(time.time() * 1000)}",
    timeout=180,
)
try:
    payload = json.loads(body)
    clips = len(payload.get("clips") or [])
    errs = payload.get("per_platform_errors") or {}
except Exception:  # noqa: BLE001
    clips, errs = -1, {"raw": body[:200]}
print(f"[{TAG}] USER CLIPS: status={status} {elapsed * 1000:.0f} ms clips={clips} errors={errs}")

for t in threads:
    t.join(timeout=200)
stop.set()
s.join(timeout=5)
peak = max(
    (row for _, row in samples if isinstance(row, dict) and "queued" in row),
    key=lambda r: r.get("queued", 0),
    default={},
)
print(f"[{TAG}] executors.channel peak during run =", peak)
print(f"[{TAG}] samples =", json.dumps(samples[:20]))
