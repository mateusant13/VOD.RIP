"""Is a click on a "cold" census row actually slow?

The owner's requirement is about the CLICK: "a click on preview button should
start INSTANT". A cold disk head is only a defect if the click pays for it. This
walks the same rows the census called cold and measures, for each:

  1. POST /api/preview/warm          (the hover warm the real UI fires)
  2. POST /api/preview/session       (the click's own request)
  3. GET  .../master.m3u8            (the first thing the <video> wants)
  4. GET  .../resource?id=<seg0>     (the first media segment)

The click budget is session + master + first segment. Anything at or above
1500 ms on a row the plan calls "warm-eligible" is a real defect; the census's
`ready=false` alone is not.
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

B = "http://127.0.0.1:7897"
LIMIT = int(sys.argv[1]) if len(sys.argv) > 1 else 6


def req(path, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    hdr = {"Content-Type": "application/json"} if body is not None else {}
    r = urllib.request.Request(B + path, data=data, headers=hdr,
                               method="POST" if body is not None else "GET")
    t = time.time()
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        raw = resp.read()
        status = resp.status
        ctype = resp.headers.get("content-type", "")
    return status, raw, round((time.time() - t) * 1000), ctype


def main():
    census = json.load(open("state/warm_census.json", encoding="utf-8"))
    # json round-trips dict KEYS as strings, so `stats` (a dict) sits beside the
    # list rows; only dicts carrying a `url` are probe targets.
    cold = [r for r in census["rows"] if isinstance(r, dict) and r.get("url") and not r.get("ready")]
    # recent first: the census already carries the platform, and old rows are
    # past retention by design
    settings = json.load(urllib.request.urlopen(B + "/api/settings", timeout=30))
    dates = {}
    for ch in settings.get("saved_channels") or []:
        for v in ch.get("vodVideos") or []:
            plat = (v.get("platform") or "").lower()
            vid = v.get("id") or ""
            u = (f"https://www.youtube.com/watch?v={vid}" if plat in ("youtube", "yt")
                 else f"https://www.twitch.tv/videos/{vid}" if plat == "twitch"
                 else f"https://kick.com/video/{vid}" if plat == "kick" else "")
            if u:
                dates[u] = v.get("created_at") or ""

    def age(u):
        from datetime import datetime
        ca = dates.get(u) or ""
        if not ca:
            return 9999.0
        try:
            return (time.time() - datetime.fromisoformat(str(ca).replace("Z", "+00:00")).timestamp()) / 86400
        except Exception:
            return 9999.0

    targets = sorted(cold, key=lambda r: age(r['url']))[:LIMIT]
    print(f"=== COLD-CLICK PROBE: {len(targets)} rows the census calls cold ===")
    worst = 0
    for r in targets:
        u = r["url"]
        line = {"url": u.rsplit("/", 1)[-1], "plat": r["plat"], "ch": r["ch"], "age_d": round(age(u), 1)}
        try:
            _, body, warm_ms, _ = req("/api/preview/warm", {"url": u, "prefer_height": 720})
            wd = json.loads(body)
            line["hover_warm_ms"] = warm_ms
            line["session_available"] = wd.get("session_available")
            # immediately after the hover warm, ask the click's question
            st, sb, sess_ms, _ = req("/api/preview/session", {"url": u, "platform": r["plat"]})
            sd = json.loads(sb)
            line["session_ms"] = sess_ms
            line["session_status"] = st
            line["kind"] = sd.get("kind")
            line["playlist_ready"] = sd.get("playlist_ready")
            sid = sd.get("session_id")
            kind = (sd.get("kind") or "").lower()
            # THE SESSION'S OWN `kind` DECIDES WHICH ENDPOINT THE PLAYER ASKS.
            # Measured 2026-11-15: a `progressive` session answers 409 on
            # master.m3u8 ("Preview session is progressive - use stream.mp4"),
            # which this probe filed as a failure until it read `kind`. Asking the
            # wrong endpoint is an instrument fault, not a cold row.
            if sid and kind == "progressive":
                # FIRST BYTES, NOT THE WHOLE FILE. Measured 2026-11-15: reading
                # stream.mp4 without a Range downloaded 1 350 104 145 B in
                # 320 093 ms and this probe filed it as a "click total" — the
                # click pays for the HEAD of the stream, and the player streams
                # the rest. A 1 MiB range answers the question the click asks.
                rb = urllib.request.Request(
                    B + f"/api/preview/hls/{sid}/stream.mp4",
                    headers={"Range": "bytes=0-1048575"},
                )
                t0 = time.time()
                with urllib.request.urlopen(rb, timeout=90) as resp:
                    head = resp.read()
                    st4 = resp.status
                prog_ms = round((time.time() - t0) * 1000)
                line["progressive_ms"] = prog_ms
                line["progressive_status"] = st4
                line["progressive_bytes"] = len(head)
                line["progressive_is_mp4"] = b"ftyp" in head[:64]
                line["click_total_ms"] = sess_ms + prog_ms
                sid = None
            if sid:
                st2, mb, master_ms, ct = req(f"/api/preview/hls/{sid}/master.m3u8")
                line["master_ms"] = master_ms
                line["master_bytes"] = len(mb)
                line["is_m3u8"] = mb.lstrip().startswith(b"#EXTM3U")
                # first segment
                seg = None
                for ln in mb.decode("utf-8", "replace").splitlines():
                    if ln and not ln.startswith("#"):
                        seg = ln.strip()
                        break
                if seg:
                    sp = f"/api/preview/hls/{sid}/{seg}" if not seg.startswith("/") else seg
                    st3, sb2, seg_ms, ct2 = req(sp, timeout=90)
                    line["seg_ms"] = seg_ms
                    line["seg_bytes"] = len(sb2)
                    line["click_total_ms"] = sess_ms + master_ms + seg_ms
                else:
                    line["click_total_ms"] = sess_ms + master_ms
        except urllib.error.HTTPError as e:
            detail = e.read()[:200].decode("utf-8", "replace")
            line["err"] = f"HTTP {e.code}"
            line["detail"] = detail
            # A REFUSAL THE PLATFORM ITSELF EXPLAINS IS NOT A LATENCY DEFECT.
            # subscriber-only / VOD-gone rows cannot serve ANYONE; counting them
            # as `click_total_ms=null` made the census look like a regression.
            line["refused"] = (
                "subscriber-only" in detail or "Unavailable" in detail
                or "no playable source" in detail or "session expired" in detail
            )
            line["click_total_ms"] = None
        except Exception as e:
            line["err"] = f"{type(e).__name__}:{str(e)[:70]}"
            line["click_total_ms"] = None
        tot = line.get("click_total_ms")
        if isinstance(tot, int):
            worst = max(worst, tot)
        print(json.dumps(line))
    print(f"\nworst click total on a census-cold row: {worst} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
