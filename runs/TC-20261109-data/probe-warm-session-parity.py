"""Is the warm route's body the SAME body the POST returns? (side by side)

The change must not fork the player: `session=1` has to answer what
`POST /api/preview/session` answers for the same row, minus the resolve. This
diffs the two bodies on the fields the player reads and prints both.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7897"
WARM = "https://www.youtube.com/watch?v=pgmyWdLCOQg"
FIELDS = (
    "kind", "master_url", "playback_url", "quality_labels", "duration",
    "trim_start", "trim_end", "crop_start", "crop_end", "prefer_height",
    "height", "playlist_ready", "mux_status", "platform",
)


def _get(path: str, headers: dict | None = None):
    req = urllib.request.Request(BASE + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _post(path: str, body: dict):
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _delete(sid: str) -> None:
    req = urllib.request.Request(BASE + f"/api/preview/session/{sid}", method="DELETE")
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.HTTPError:
        pass


def main() -> int:
    q = urllib.parse.urlencode({"url": WARM, "session": 1, "prefer_height": 480})
    code, body = _get(f"/api/preview/warm/status?{q}")
    assert code == 200, (code, body[:300])
    warm = json.loads(body)["session"]

    pcode, pbody = _post("/api/preview/session", {
        "url": WARM, "crop_start": 0, "crop_end": 0, "prefer_height": 480,
    })
    assert pcode == 200, (pcode, pbody[:400])
    post = json.loads(pbody)

    print("=== warm route (session=1) ===")
    for f in FIELDS:
        if f in warm:
            print(f"  {f}: {warm[f]}")
    print("=== POST /api/preview/session ===")
    for f in FIELDS:
        if f in post:
            print(f"  {f}: {post[f]}")

    print("\n=== diff on the fields the player reads ===")
    bad = []
    for f in FIELDS:
        if f not in warm and f not in post:
            continue
        a, b = warm.get(f), post.get(f)
        if f in ("master_url", "playback_url"):
            # session ids differ by design; compare the SHAPE
            a = (a or "").replace(warm["session_id"], "<sid>")
            b = (b or "").replace(post["session_id"], "<sid>")
        if a != b:
            bad.append(f)
            print(f"  DIFF {f}: warm={a!r} post={b!r}")
        else:
            print(f"  same {f}: {a!r}")

    print("\n=== cleanup ===")
    _delete(warm["session_id"])
    _delete(post["session_id"])
    if bad:
        print("PROBE FAILED: the warm body differs on", bad)
        return 1
    print("PROBE OK: same body, no POST needed on the click")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print("PROBE FAILED:", exc)
        sys.exit(1)
