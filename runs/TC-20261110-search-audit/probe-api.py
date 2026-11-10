"""Live-API latency probe for /api/archive/search.

Hits the running dev stack (never restarts it) with 24 distinct real queries per
path and prints per-path p50/p95/p99 plus every sample. Distinct queries per
path so the 30 s search() memo never masks the measured pass.
"""
from __future__ import annotations

import http.client
import json
import statistics
import sys
import time
import urllib.parse

HOST, PORT = "127.0.0.1", 7897

QUERIES = [
    "jogo", "casa", "gente", "coisa", "tempo", "mundo",
    "dinheiro", "vitoria", "derrota", "partida", "amigo", "trabalho",
    "vale da estranheza", "fim de ano", "bom dia", "top one", "clima de fim",
    "pirate", "token", "challenge", "stream",
    "finding the pirate", "top 71", "pdl",
]

PATHS = [
    ("broad",     {}),
    ("exact",     {"mode": "exact"}),
    ("semantic",  {"mode": "semantic"}),
    ("channel",   {"mode": "exact", "channel": "lubumr"}),
    ("kind",      {"mode": "exact", "kind": "vod"}),
    ("src_chat",  {"mode": "exact", "source": "chat"}),
    ("src_tr",    {"mode": "exact", "source": "transcript"}),
    ("src_video", {"mode": "exact", "source": "video"}),
]


def one(params: dict, limit: int = 30) -> tuple[float, int, int]:
    q = dict(params)
    q["limit"] = limit
    url = "/api/archive/search?" + urllib.parse.urlencode(q)
    conn = http.client.HTTPConnection(HOST, PORT, timeout=120)
    t = time.perf_counter()
    try:
        conn.request("GET", url)
        r = conn.getresponse()
        body = r.read()
        ms = (time.perf_counter() - t) * 1000.0
        try:
            hits = len(json.loads(body).get("hits") or [])
        except Exception:
            hits = -1
        return ms, r.status, hits
    finally:
        conn.close()


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return float("nan")
    s = sorted(xs)
    k = (len(s) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def main() -> int:
    only = sys.argv[1:] or None
    out = {}
    for name, extra in PATHS:
        if only and name not in only:
            continue
        samples, rows = [], []
        for qq in QUERIES:
            ms, status, hits = one({"q": qq, **extra})
            samples.append(ms)
            rows.append((qq, round(ms, 1), status, hits))
            print(f"  {name:9s} {qq:22s} {ms:9.1f} ms  http={status} hits={hits}", flush=True)
        out[name] = {
            "n": len(samples),
            "p50": round(pct(samples, 50), 1),
            "p95": round(pct(samples, 95), 1),
            "p99": round(pct(samples, 99), 1),
            "mean": round(statistics.fmean(samples), 1),
            "max": round(max(samples), 1),
            "min": round(min(samples), 1),
            "slowest": sorted(rows, key=lambda r: -r[1])[:5],
        }
        print(f"== {name}: n={out[name]['n']} p50={out[name]['p50']} p95={out[name]['p95']} "
              f"p99={out[name]['p99']} max={out[name]['max']}", flush=True)
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
