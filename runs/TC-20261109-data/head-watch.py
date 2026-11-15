"""Poll the warm status of the outlier row while the gate clicks it.

The gate's row1 (`wqjecNJPAnU`) answers `master.m3u8` 503 x14 despite the row
reading `ready=true seconds=6`. The only branch that produces that 503 is
`hls.proxy_master`'s relative-master path, whose 409 guard requires
`prog_head_status(vod_url)['ready']`. This polls exactly that route at 5 Hz and
stamps every flip, so the gate's timeline can be correlated with the status the
guard would have seen.
"""
from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7897"
URL = "https://www.youtube.com/watch?v=wqjecNJPAnU"
DURATION = 75.0
OUT = "runs/TC-20261109-data/head-watch.log"


def status() -> dict:
    q = urllib.parse.urlencode({"url": URL})
    try:
        with urllib.request.urlopen(f"{BASE}/api/preview/warm/status?{q}", timeout=10) as res:
            return json.loads(res.read())
    except Exception as exc:  # noqa: BLE001 - a probe must report, not raise
        return {"error": repr(exc)[:120]}


def main() -> int:
    t0 = time.time()
    last = None
    lines = []
    while time.time() - t0 < DURATION:
        body = status()
        key = (body.get("ready"), body.get("seconds"), body.get("bytes"))
        stamp = time.strftime("%H:%M:%S", time.localtime())
        if key != last:
            lines.append(f"{stamp} t+{(time.time()-t0):6.2f}s ready={body.get('ready')} "
                         f"seconds={body.get('seconds')} bytes={body.get('bytes')} "
                         f"reason={body.get('reason')} err={body.get('error')}")
            last = key
        time.sleep(0.2)
    lines.append(f"--- {len(lines)} state change(s) in {DURATION:.0f}s")
    io.open(OUT, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
