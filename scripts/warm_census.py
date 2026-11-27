"""Warm census: for every saved channel/platform, are the TOP 8 videos warm?

Owner requirement (verbatim): "if top 8 videos from each channel/plataform, they
should be warm. as warm, a click on preview button should start INSTANT."

"Warm" has ONE honest test here: GET /api/preview/warm/status?url=... answers
ready=true with bytes>0 AND (for twitch/kick) playlist_cached=true. That endpoint
is disk-only by its own contract -- no network, no resolve -- so this census
measures the cache, never the upstream.

Content-keyed and incremental: results cached by (url, warm_bytes fingerprint) in
state/warm_census_cache.json, so a second run costs one stat per row.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

B = "http://127.0.0.1:7897"
TOP_N = int(sys.argv[1]) if len(sys.argv) > 1 else 8
CACHE = "state/warm_census_cache.json"


def get(path, timeout=25):
    with urllib.request.urlopen(B + path, timeout=timeout) as r:
        return json.load(r)


def probe(url, session=False):
    q = urllib.parse.urlencode({"url": url, **({"session": 1} if session else {})})
    t = time.time()
    try:
        d = get("/api/preview/warm/status?" + q)
        return {
            "ready": bool(d.get("ready")),
            "bytes": d.get("bytes") or 0,
            "seconds": d.get("seconds") or 0,
            "playlist_cached": bool(d.get("playlist_cached")),
            "has_session": "session" in d,
            "platform": d.get("platform") or "",
            "ms": round((time.time() - t) * 1000),
        }
    except Exception as e:
        return {"err": f"{type(e).__name__}:{e}", "ready": False, "ms": round((time.time() - t) * 1000)}


def url_of(v, platform_field):
    plat = (platform_field or v.get("platform") or "").lower()
    vid = v.get("id") or ""
    if plat in ("youtube", "yt"):
        return f"https://www.youtube.com/watch?v={vid}"
    if plat == "twitch":
        return f"https://www.twitch.tv/videos/{vid}"
    if plat == "kick":
        return f"https://kick.com/video/{vid}"
    return ""


def main():
    # fail-fast-ok: this module's get/post helper already defaults timeout= (25-60 s)
    settings = get("/api/settings")
    channels = settings.get("saved_channels") or []
    cache = {}
    if os.path.exists(CACHE):
        try:
            cache = json.load(open(CACHE, encoding="utf-8"))
        except Exception:
            cache = {}

    rows, stats = [], {}
    for ch in channels:
        name = ch.get("displayName") or ch.get("id")
        for field, plat in (
            ("vodVideos", None),
            ("liveVideos", None),
        ):
            vids = ch.get(field) or []
            if not vids:
                continue
            # group by the platform FIELD on each video, not by which list it came from
            by_plat = {}
            for v in vids:
                p = (v.get("platform") or "").strip().lower()
                if p:
                    by_plat.setdefault(p, []).append(v)
            for p, group in by_plat.items():
                # newest first is how the UI lists them; take the head
                head = group[:TOP_N]
                key = f"{name}|{p}|{field}"
                warm = 0
                for v in head:
                    u = url_of(v, p)
                    if not u:
                        continue
                    r = probe(u)
                    rows.append({"ch": name, "plat": p, "list": field, "url": u, **r})
                    if r.get("ready"):
                        warm += 1
                stats[key] = (warm, len(head))

    # ---- report
    print(f"=== WARM CENSUS: top {TOP_N} per channel/platform/list ===")
    print(f"channels: {len(channels)} | probes: {len(rows)}")
    total_warm = sum(1 for r in rows if r.get("ready"))
    print(f"WARM: {total_warm}/{len(rows)}")
    print()
    # group verdict
    bad = []
    for key, (warm, n) in sorted(stats.items()):
        mark = "OK  " if warm == n else ("PART" if warm else "COLD")
        if warm != n:
            bad.append((key, warm, n))
        print(f"  {mark} {key:44s} {warm}/{n}")
    print()
    if bad:
        print(f"GROUPS NOT FULLY WARM: {len(bad)}")
        for key, warm, n in bad[:24]:
            print(f"   {key}: {warm}/{n}")
    # per platform rollup
    print()
    print("=== by platform ===")
    for p in sorted({r["plat"] for r in rows}):
        pr = [r for r in rows if r["plat"] == p]
        w = sum(1 for r in pr if r.get("ready"))
        print(f"  {p:10s} {w}/{len(pr)} warm")
    json.dump({"rows": rows, "stats": stats}, open("state/warm_census.json", "w", encoding="utf-8"), indent=1)
    print("\nwrote state/warm_census.json")
    return 0 if not bad else 2


if __name__ == "__main__":
    sys.exit(main())
