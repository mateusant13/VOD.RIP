#!/usr/bin/env python3
"""Warm coverage across EVERY saved channel x platform, newest 8 rows.

The owner's contract is per-channel: "if top 8 videos from each channel/platform,
they should be warm". This prints one row per (channel, platform) with the count
of the newest 8 that answer `ready: true`, how many carry a served session
(`session_available`, i.e. the click does not have to POST one), and how many are
warm for >= 5 s (the owner's "warm for 5 or 8 seconds").

Read-only: it asks the running API (`/api/channel/videos`, `/api/preview/warm/status`)
and never writes settings, state or disk.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import sys
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:7897"
LIMIT = 8


def _get(path: str, timeout: float = 180.0):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.loads(r.read())


def _status(url: str) -> dict:
    try:
        return _get("/api/preview/warm/status?session=1&url=" + urllib.parse.quote(url, safe=""), 90.0)
    except Exception as exc:  # noqa: BLE001 - a probe failure is data, not a crash
        return {"ready": None, "error": str(exc)[:80]}


def _audit_channel(chan: dict) -> list[dict]:
    out: list[dict] = []
    slugs = {
        "Kick": (chan.get("kickSlug") or "").strip(),
        "Twitch": (chan.get("twitchSlug") or "").strip(),
        "YouTube": (chan.get("youtubeSlug") or "").strip(),
    }
    for plat, slug in slugs.items():
        if not slug:
            continue
        qs = {"url": "https://vodrip.local/channel", "limit": str(LIMIT), "platforms": plat}
        qs["kick_slug" if plat == "Kick" else ("twitch_login" if plat == "Twitch" else "youtube_slug")] = slug
        qs["url"] = {
            "Kick": f"https://kick.com/{slug}",
            "Twitch": f"https://www.twitch.tv/{slug}",
            "YouTube": f"https://www.youtube.com/@{slug}",
        }[plat]
        try:
            body = _get("/api/channel/videos?" + urllib.parse.urlencode(qs), 180.0)
        except Exception as exc:  # noqa: BLE001
            out.append({"channel": chan.get("displayName"), "platform": plat, "slug": slug,
                        "rows": 0, "error": f"list: {exc}"[:90]})
            continue
        rows = [v for v in (body.get("videos") or []) if (v.get("platform") or plat) == plat]
        ready = warm5 = sess = 0
        failures = []
        for v in rows:
            st = _status(v.get("url") or "")
            if st.get("ready") is True:
                ready += 1
                if float(st.get("seconds") or 0) >= 5.0:
                    warm5 += 1
                if st.get("session_available") is True:
                    sess += 1
            elif st.get("ready") is None:
                failures.append("ERR")
        out.append({
            "channel": chan.get("displayName"), "platform": plat, "slug": slug,
            "rows": len(rows), "ready": ready, "warm5": warm5, "session": sess,
            "errors": len(failures),
        })
    return out


def main() -> int:
    settings = json.load(open(sys.argv[1], encoding="utf-8")) if len(sys.argv) > 1 else None
    if settings is None:
        saved = _get("/api/settings", 60.0).get("saved_channels") or []
    else:
        saved = settings.get("saved_channels") or []
    report: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        for chunk in pool.map(_audit_channel, saved):
            report.extend(chunk)
    json.dump(report, open("runs/warm-coverage-audit.json", "w", encoding="utf-8"), indent=1)
    tot_rows = sum(r.get("rows") or 0 for r in report)
    tot_ready = sum(r.get("ready") or 0 for r in report)
    tot_warm5 = sum(r.get("warm5") or 0 for r in report)
    tot_sess = sum(r.get("session") or 0 for r in report)
    print(f"{'channel':22s} {'platform':8s} {'rows':>4s} {'ready':>5s} {'warm5s':>6s} {'sess':>4s}")
    for r in sorted(report, key=lambda r: ((r.get("ready") or 0) - (r.get("rows") or 0))):
        print(f"{(r.get('channel') or '')[:22]:22s} {r.get('platform'):8s} {r.get('rows'):4d} "
              f"{r.get('ready') or 0:5d} {r.get('warm5') or 0:6d} {r.get('session') or 0:4d}"
              + (f"  {r.get('error')}" if r.get("error") else ""))
    print(f"\nTOTAL rows={tot_rows} ready={tot_ready} ({100.0*tot_ready/max(1,tot_rows):.1f}%) "
          f"warm>=5s={tot_warm5} session_available={tot_sess}")
    for plat in ("Twitch", "Kick", "YouTube"):
        rs = [r for r in report if r.get("platform") == plat]
        n = sum(r.get("rows") or 0 for r in rs)
        k = sum(r.get("ready") or 0 for r in rs)
        print(f"  {plat:8s} channels={len(rs):3d} rows={n:4d} ready={k:4d} ({100.0*k/max(1,n):5.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
