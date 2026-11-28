"""One-shot latency census of the live API's GET routes (scratch, delete after).

Usage:
  py -3 scripts/_api_latency_census.py census        # 1 call per route, sorted
  py -3 scripts/_api_latency_census.py sample N      # N calls for the slowest 5

Every route is read-only; download/start/stream/cancel verbs are skipped.
Timing is a raw socket round trip so the client never masks a stall.
"""
import json
import socket
import sys
import time
import urllib.parse

HOST, PORT = "127.0.0.1", 7897

# (path, label) — plausible params from the live archive DB.
ROUTES = [
    ("/api/health", "health"),
    ("/api/info", "info"),
    ("/api/app/version", "app-version"),
    ("/api/ytdlp/status", "ytdlp-status"),
    ("/api/asr/runtime", "asr-runtime"),
    ("/api/errors/latest", "errors-latest"),
    ("/api/system/disk-burden", "system-disk-burden"),
    ("/api/local/media", "local-media"),
    ("/api/disk/usage", "disk-usage"),
    ("/api/disks", "disks"),
    ("/api/disk/status", "disk-status"),
    ("/api/settings", "settings"),
    ("/api/settings/saved-channels", "settings-saved-channels"),
    ("/api/settings/recommended", "settings-recommended"),
    ("/api/plugins", "plugins"),
    ("/api/entities", "entities"),
    ("/api/entities/hits", "entities-hits"),
    ("/api/downloads", "downloads"),
    ("/api/archive/jobs", "archive-jobs"),
    ("/api/archive/dedupe", "archive-dedupe"),
    ("/api/archive/video-index", "archive-video-index"),
    ("/api/archive/channel-avatars?channels=xqc,kaicenat", "archive-channel-avatars"),
    ("/api/archive/sample-text", "archive-sample-text"),
    ("/api/archive/videos?limit=50", "archive-videos"),
    ("/api/twitch/clips/history?limit=50", "twitch-clips-history"),
    ("/api/previews/status", "previews-status"),
    ("/channels/live-status", "channels-live-status"),
    ("/chat/emotes?platform=twitch&slug=xqc", "chat-emotes"),
    ("/api/extension/status", "extension-status"),
    ("/api/session/cookies/status", "cookie-status"),
    ("/live/kick?slug=xqc", "live-kick"),
]

# Excluded by the assignment (measured by sibling lanes).
EXCLUDED_PREFIXES = ("/api/preview/moments", "/api/preview/dropped",
                     "/api/preview/panel", "/api/preview/heatmap")


def fetch(path, timeout=120.0):
    """Return (ms, body_bytes, status). Raw socket, no client buffering."""
    t = time.perf_counter()
    s = socket.create_connection((HOST, PORT), timeout=10)
    s.settimeout(timeout)
    try:
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n"
                   "Accept: application/json\r\nConnection: close\r\n\r\n").encode())
        n = 0
        while True:
            d = s.recv(65536)
            if not d:
                break
            n += len(d)
    finally:
        s.close()
    return (time.perf_counter() - t) * 1000.0, n


def status_of(path):
    """Cheap HEAD-ish status read for the census table (body length covers it)."""
    return None


def census():
    rows = []
    for path, label in ROUTES:
        if any(path.startswith(p) for p in EXCLUDED_PREFIXES):
            continue
        try:
            ms, n = fetch(path)
            rows.append((ms, label, path, n))
            print(f"{ms:9.1f} ms  {n:8d} B  {label}", flush=True)
        except Exception as e:  # noqa: BLE001 - census must not die on one route
            print(f"{'ERR':>9}        -  {label}  {type(e).__name__}: {e}", flush=True)
    rows.sort(reverse=True)
    print("\n--- sorted slowest first ---")
    for ms, label, path, n in rows:
        print(f"{ms:9.1f} ms  {n:8d} B  {label:28} {path}")
    return rows


def sample(n_calls):
    inner = [("previews-status", "/api/previews/status"),
             ("entities", "/api/entities"),
             ("archive-videos", "/api/archive/videos?limit=50"),
             ("archive-video-index", "/api/archive/video-index"),
             ("settings", "/api/settings")]
    if len(sys.argv) > 3:
        inner = [(sys.argv[3], sys.argv[4])]
    out = {}
    for label, path in inner:
        vals = []
        for _ in range(n_calls):
            ms, _n = fetch(path)
            vals.append(ms)
        vals.sort()
        p50 = vals[len(vals) // 2]
        p95 = vals[min(len(vals) - 1, int(round(0.95 * (len(vals) - 1))))]
        out[label] = {"p50": round(p50, 1), "p95": round(p95, 1),
                      "min": round(vals[0], 1), "max": round(vals[-1], 1)}
        print(f"{label:24} p50={p50:8.1f}  p95={p95:8.1f}  "
              f"min={vals[0]:8.1f} max={vals[-1]:8.1f} n={n_calls}", flush=True)
    print(json.dumps(out))


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "census"
    if mode == "census":
        census()
    else:
        sample(int(sys.argv[2]) if len(sys.argv) > 2 else 10)
