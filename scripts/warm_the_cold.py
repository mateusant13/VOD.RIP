"""Warm every top-8 row that is COLD but PLAYABLE, then re-census.

The census found 76 cold rows; 70 of them answer `POST /api/preview/session`
with a session_id, which means the platform serves them and the only thing
missing is bytes on disk. Those are the defect. The 6 refusals (subscriber-only,
VOD gone) are the platform's own answer and warming cannot fix them.

Runs in ONE process (the per-process import/index load is paid once) and is
idempotent: a row whose head is already fresh is a stat, not a request.
"""
import json
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, "backend")

B = "http://127.0.0.1:7897"
LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else 0


def post(path, body, timeout=45):
    r = urllib.request.Request(
        B + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(r, timeout=timeout) as x:
        return json.loads(x.read())


def warm_status(url):
    q = urllib.parse.urlencode({"url": url})
    with urllib.request.urlopen(B + "/api/preview/warm/status?" + q, timeout=20) as r:
        return json.load(r)


import urllib.parse  # noqa: E402  (kept beside its only use)


def main():
    census = json.load(open("state/warm_census.json", encoding="utf-8"))
    rows = [r for r in census["rows"] if isinstance(r, dict) and r.get("url")]
    cold = [r for r in rows if not r.get("ready")]

    # playable set: a session is minted only when the platform serves the row
    playable = []
    for r in cold:
        try:
            # fail-fast-ok: this module's get/post helper already defaults timeout= (25-60 s)
            sd = post("/api/preview/session", {"url": r["url"], "platform": r["plat"]})
            if sd.get("session_id"):
                playable.append(r)
        except urllib.error.HTTPError:
            pass
        except Exception as _swallowed:
            # A row that cannot be probed is skipped, never warmed blind; the
            # printed count below reports how many were kept.
            print(f"skip {r.get('url')}: {type(_swallowed).__name__}", flush=True)
    if LIMIT:
        playable = playable[:LIMIT]
    print(f"playable-but-cold rows to warm: {len(playable)}", flush=True)

    from services.preview.prog_head import warm_prog_head_blocking
    from services.preview.vod_head import warm_vod_head_blocking

    ok = fail = 0
    t_all = time.time()
    for i, r in enumerate(playable, 1):
        t = time.time()
        try:
            # TWO CACHES, TWO OWNERS. Measured 2026-11-15: `warm_vod_head_blocking`
            # answers False in 0 ms for every YouTube row -- that cache only holds
            # Twitch/Kick heads, and YouTube's progressive head is `prog_head`'s
            # ("Twitch/Kick heads live in vod_head", prog_head.py:220). Calling the
            # wrong one made YouTube look unwarmable when it was simply unrouted.
            if (r["plat"] or "").lower() in ("youtube", "yt"):
                okw = warm_prog_head_blocking(r["url"], 360) in ("warmed", "already")
            else:
                okw = warm_vod_head_blocking(r["url"], 720, r["plat"])
        except Exception as e:
            okw = False
            print(f"  [{i}/{len(playable)}] EXC {r['ch'][:16]} {type(e).__name__}: {str(e)[:50]}", flush=True)
        ms = round((time.time() - t) * 1000)
        st = warm_status(r["url"])
        if okw and st.get("ready"):
            ok += 1
        else:
            fail += 1
        print(
            f"  [{i}/{len(playable)}] {'WARM' if st.get('ready') else 'cold'} "
            f"{ms:6d} ms  bytes={st.get('bytes')}  {r['ch'][:16]:16s} {r['plat']:8s}",
            flush=True,
        )
    print(f"\nwarmed: {ok} | failed: {fail} | total {round(time.time() - t_all)} s", flush=True)
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
