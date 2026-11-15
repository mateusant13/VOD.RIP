"""Probe the warm-click disk session against the RUNNING API (no stack start).

The gate measures the browser; this measures the two routes the click now takes
and the bytes the player receives, which is what "the player path still works"
means for a warm row:

  1. GET /api/preview/warm/status?...&session=1  -> ready + a player body
  2. GET <master_url>                            -> 200 synthetic, or 409 (progressive)
  3. GET <playback_url> (Range: 0-65535)         -> 206 with an MP4 head (ftyp/moov)
  4. the plain probe (no session=1) mints nothing: no `session` key

Also asserts the cold side is untouched: a URL with no warm head answers
ready=false and NO session key even when session=1 is asked, so the client keeps
its unchanged POST.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7897"
WARM = "https://www.youtube.com/watch?v=pgmyWdLCOQg"
COLD = "https://www.youtube.com/watch?v=zzzzzzzzzz1"
TIMEOUT = 30


def get(path: str, headers: dict | None = None):
    req = urllib.request.Request(BASE + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            return res.status, dict(res.headers), res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


def status(url: str, session: int = 0, height: int = 480) -> dict:
    q = urllib.parse.urlencode({"url": url, "session": session, "prefer_height": height})
    code, _h, body = get(f"/api/preview/warm/status?{q}")
    assert code == 200, f"warm/status answered {code}: {body[:300]!r}"
    return json.loads(body)


def main() -> int:
    print("=== 1. plain probe (no session=1) mints nothing ===")
    plain = status(WARM)
    print("ready:", plain.get("ready"), "seconds:", plain.get("seconds"),
          "keys:", sorted(plain))
    assert plain.get("ready") is True, "the chosen row must be warm for this probe"
    assert "session" not in plain, "a plain probe must never mint a session"

    print("\n=== 2. session=1 answers the player body with no POST ===")
    warm = status(WARM, session=1)
    sess = warm.get("session")
    assert sess, f"session=1 answered no session body: {warm}"
    sid = sess["session_id"]
    print("session_id:", sid)
    print("kind:", sess.get("kind"), "| master_url:", sess.get("master_url"))
    print("playback_url:", sess.get("playback_url"))
    print("height:", sess.get("prefer_height"), "| labels:", sess.get("quality_labels"))
    assert sess.get("master_url"), "the body must carry the master the player needs"

    print("\n=== 3. the master answers locally (200) or 409 (progressive) ===")
    mcode, mhdrs, mbody = get(sess["master_url"])
    print("master status:", mcode, "| ctype:", mhdrs.get("content-type"))
    if mcode == 200:
        assert mbody.lstrip().startswith(b"#EXTM3U"), mbody[:120]
        print("master is a playlist:", mbody[:60])
    else:
        assert mcode == 409, f"master answered {mcode}: {mbody[:200]!r}"

    print("\n=== 4. the player's bytes are an MP4 head ===")
    target = sess.get("playback_url") or sess["master_url"]
    if mcode == 200:
        print("skipped: the warm body is a playlist, the player reads it via hls.js")
    else:
        pcode, phdrs, pbody = get(target, {"Range": "bytes=0-65535"})
        print("stream status:", pcode, "| bytes:", len(pbody),
              "| content-range:", phdrs.get("content-range"))
        assert pcode in (200, 206), f"stream answered {pcode}: {pbody[:200]!r}"
        assert b"ftyp" in pbody[:64], f"no ftyp in the first 64 B: {pbody[:64]!r}"
        assert b"moov" in pbody[:2_000_000], "no moov inside the served head"

    print("\n=== 5. a cold row still answers ready=false and no session ===")
    cold = status(COLD, session=1)
    print("ready:", cold.get("ready"), "keys:", sorted(cold))
    assert cold.get("ready") is False
    assert "session" not in cold, "a cold row must keep the unchanged POST path"

    print("\n=== cleanup ===")
    dcode, _dh, dbody = get(f"/api/preview/session/{sid}", {"X-HTTP-Method": "DELETE"})
    req = urllib.request.Request(
        BASE + f"/api/preview/session/{sid}", method="DELETE"
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            print("DELETE:", res.status)
    except urllib.error.HTTPError as exc:
        print("DELETE:", exc.code, exc.read()[:120])
    print("\nPROBE OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print("PROBE FAILED:", exc)
        sys.exit(1)
