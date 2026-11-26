"""One cheap probe for every budget row in benchmarks/budgets.json.

Prints one JSON object and exits 0 even when a surface is down: a missing
number is a null, so a budget row reports CANNOT-MEASURE instead of a green
(mirrors backend/services/preview_timing.py, which never throws from the
ledger path either). `app_reachable` is the row that fails loudly instead.

No backend import: this runs inside every gate, and one `py -3 -c "import
app"` per row would count as a product run in the harness census and read
torch into memory. urllib + the ledger tail is the whole cost (<1 s).

    py -3 scripts/budget-probe.py            # JSON to stdout
    py -3 scripts/budget-probe.py --selfcheck # arms without a network
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import re
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEDGER = os.path.join(ROOT, "state", "preview-timing.jsonl")
HOSTS = ("http://localhost:7897", "http://[::1]:7897")
LEDGER_TAIL_BYTES = 400_000
LEDGER_ROWS = 500
HEALTH_SAMPLES = 12
# The stale age is a textual field inside `detail` ("path=stale_rung fp=… age_ms=5011 seq=…"),
# not a column: a ledger row carries no age key of its own.
_STALE_AGE = re.compile(r"age_ms=(\d+)")
# A session id is an 8-hex token minted per preview session. Anything else
# (`live0001`, `live-hed`, `live-hedge-2`) is a pytest arm's synthetic session:
# 122 of 504 playlist rows in the ledger on 2026-11-26 were the suite's, and its
# 3 000 ms timeout made the product's p95 read 2 516 ms instead of 468 ms. The
# probe skips them and PRINTS the count, so a leak stays visible instead of
# silently re-poisoning the number. `preview_timing._ledger_path()` now routes
# test writes to a temp file; this filter covers the rows already on disk.
_SESSION_SID = re.compile(r"^[0-9a-f]{8}$")


def _get(url: str, timeout: float = 5.0) -> float | None:
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            resp.read(64)
        return round((time.perf_counter() - t0) * 1000.0, 1)
    except Exception:
        return None


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    # ceil, not int: int() truncates p95 of three samples to the MEDIAN, which
    # reads as a fast tail that was never measured.
    return round(s[min(len(s) - 1, math.ceil(q * (len(s) - 1)))], 1)


def _ledger_rows() -> list[dict]:
    try:
        size = os.path.getsize(LEDGER)
        with open(LEDGER, "rb") as f:
            f.seek(max(0, size - LEDGER_TAIL_BYTES))
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    rows = []
    for line in chunk.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows[-LEDGER_ROWS:]


def _heartbeat_age_s(rows: list[dict]) -> float | None:
    for row in reversed(rows):
        if str(row.get("event")) != "heartbeat":
            continue
        ts = str(row.get("ts") or "").replace("Z", "+00:00")
        try:
            return round((datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds(), 1)
        except ValueError:
            return None
    return None


def probe() -> dict:
    rows = _ledger_rows()
    # The heartbeat carries no sid: it is read from EVERY row, before the filter.
    heartbeat_age = _heartbeat_age_s(rows)
    skipped = [r for r in rows if not _SESSION_SID.match(str(r.get("sid") or ""))]
    rows = [r for r in rows if _SESSION_SID.match(str(r.get("sid") or ""))]
    playlist_ms = [float(r.get("server_ms") or 0) for r in rows if str(r.get("event")) == "playlist_serve"]
    segment_ms = [float(r.get("server_ms") or 0) for r in rows if str(r.get("event")) == "segment_serve"]
    stale_ages = [float(m.group(1)) for r in rows
                  if str(r.get("event")) == "playlist_serve"
                  for m in [_STALE_AGE.search(str(r.get("detail") or ""))] if m]
    # ONE sample is not a latency: measured 2026-11-26, a single GET read 3.3 ms
    # on an idle box and 14.9 ms two lanes later (+351 %), which the 15 %
    # regression tolerance called a regression. Twelve loopback GETs cost ~50 ms
    # in total and give a p95, so the budget pins a tail instead of one coin flip.
    samples = [[v for v in (_get(h + "/api/health") for _ in range(HEALTH_SAMPLES)) if v is not None]
               for h in HOSTS]
    health = [s[0] if s else None for s in samples]
    return {
        "app_reachable": 1 if health[0] is not None else 0,
        "app_reachable_ipv6": 1 if health[1] is not None else 0,
        "health_localhost_ms": health[0],
        "health_ipv6_ms": health[1],
        "health_localhost_p95_ms": _pct(samples[0], 0.95),
        "health_ipv6_p95_ms": _pct(samples[1], 0.95),
        "playlist_serve_p95_ms": _pct(playlist_ms, 0.95),
        "playlist_serve_rows": len(playlist_ms),
        "segment_serve_p95_ms": _pct(segment_ms, 0.95),
        "segment_serve_rows": len(segment_ms),
        "stale_age_p95_ms": _pct(stale_ages, 0.95),
        "stale_rows": len(stale_ages),
        "ledger_heartbeat_age_s": heartbeat_age,
        "ledger_rows": len(rows),
        "ledger_skipped_non_session_rows": len(skipped),
    }


def _selfcheck() -> None:
    # A percentile over an empty population is None, never 0.0: a zero here
    # would read as "instant" on a gate that has nothing to measure.
    assert _pct([], 0.95) is None
    assert _pct([10.0, 20.0, 30.0], 0.95) == 30.0
    assert _pct([5.0], 0.5) == 5.0
    assert _STALE_AGE.search("path=stale_rung age_ms=5011 seq=9").group(1) == "5011"
    assert _STALE_AGE.search("path=cache_hit fp=1") is None
    assert _SESSION_SID.match("e7e2dabb") and not _SESSION_SID.match("live0001")
    assert not _SESSION_SID.match("live-hedge-2")
    assert _heartbeat_age_s([]) is None
    assert _heartbeat_age_s([{"event": "heartbeat", "ts": "not-a-date"}]) is None
    # A closed port is None, not an exception: the caller decides the verdict.
    assert _get("http://127.0.0.1:9/nothing", timeout=0.3) is None
    print("budget-probe selfcheck: ok")


if __name__ == "__main__":
    if "--selfcheck" in sys.argv:
        _selfcheck()
    else:
        print(json.dumps(probe(), sort_keys=True))
