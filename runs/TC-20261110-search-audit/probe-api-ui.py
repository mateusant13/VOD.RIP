"""Second live-API probe: the paths the UI actually sends.

buildSearchUrl (src/archiveSearchUtils.ts:282) defaults to mode=exact&limit=30
with source = transcript+chat (titles OFF). Those are the keystroke paths; the
plain `mode=exact` measured in probe-api.py still pays the title pass because
omitted `source` means 'both'.
"""
from __future__ import annotations

import http.client
import json
import statistics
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
    ("ui_exact",  {"mode": "exact", "source": "transcript,chat"}),
    ("ui_broad",  {"mode": "broad", "source": "transcript,chat"}),
    ("ui_cov",    {"mode": "exact", "source": "transcript,chat", "coverage": "1"}),
    ("date_lang", {"mode": "exact", "source": "transcript", "date_from": "2026-10-01", "lang": "pt"}),
    ("platform",  {"mode": "exact", "platform": "twitch,kick"}),
    ("chan_gav",  {"mode": "exact", "channel": "gaveta"}),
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


def pct(xs, p):
    s = sorted(xs)
    k = (len(s) - 1) * p / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


out = {}
for name, extra in PATHS:
    samples, rows = [], []
    for qq in QUERIES:
        ms, status, hits = one({"q": qq, **extra})
        samples.append(ms)
        rows.append((qq, round(ms, 1), hits))
        print(f"  {name:10s} {qq:22s} {ms:9.1f} ms  http={status} hits={hits}", flush=True)
    out[name] = {
        "n": len(samples), "p50": round(pct(samples, 50), 1),
        "p95": round(pct(samples, 95), 1), "p99": round(pct(samples, 99), 1),
        "mean": round(statistics.fmean(samples), 1), "max": round(max(samples), 1),
        "min": round(min(samples), 1),
        "slowest": sorted(rows, key=lambda r: -r[1])[:4],
    }
    print(f"== {name}: n={out[name]['n']} p50={out[name]['p50']} p95={out[name]['p95']} "
          f"p99={out[name]['p99']} max={out[name]['max']}", flush=True)

# Memo check: the same query twice, back to back (search cache TTL is 30 s).
for label, params in (("exact-first", {"mode": "exact", "source": "transcript,chat"}),
                      ("exact-again", {"mode": "exact", "source": "transcript,chat"})):
    ms, st, hits = one({"q": "campeonato brasileiro de league of legends", **params})
    print(f"  memo {label:12s} {ms:9.1f} ms http={st} hits={hits}", flush=True)

print(json.dumps(out, indent=1, ensure_ascii=False))
