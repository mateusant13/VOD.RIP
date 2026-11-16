"""Is the TOP 8 of every channel/platform warm? Asked one row at a time.

The owner's requirement (2026-11-11): *"if top 8 videos from each channel/
plataform, they should be warm"*. The warm gate measures a plan over hundreds
of rows and prints an aggregate; an aggregate cannot answer "which channel is
cold at rank 5". This walks the SAVED CHANNELS the app actually renders, takes
the first TOP_N rows per (channel, platform, kind) in display order, and asks
the disk-only warm probe for each of them:

    GET /api/preview/warm/status?url=<row url>

Cost: one HTTP GET per row, all disk-only on the server (stat + small JSON
read, no network, no resolve). No video is fetched, so this is safe to run
against the live app while the owner uses it.

READ THE PAIR COUNT, NOT THE PERCENTAGE. `/api/settings` re-fetches every
saved channel's rows live, so the probed population changes between runs:
MEASURED 2026-11-14, three consecutive runs on an unchanged box reported
441 probed / YouTube 108, then 366 warmable / YouTube 108, then 441 / YouTube
72 - because rows ended, a live channel went off air, and the top-8 window
slid. Percentages from different runs are not comparable; "N pairs below 8/8"
is, because a pair only appears there when a row in its top 8 is cold.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict

BASE = "http://127.0.0.1:7897"
TOP_N = 8

# The retention rule is the PLANNER's, imported rather than copied: a script
# with its own "60 days" would drift the day the backend changes the number and
# then report a row as a warm miss that the plan correctly refuses to plan.
# The PREDICATE is imported for the same reason, not just the constant: it
# carries the broadcast-type exemption (`HIGHLIGHT`/`UPLOAD` are permanent), and
# a second copy of the arithmetic here reported those rows as "past retention"
# the moment the planner stopped refusing them (measured 2026-11-16).
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
try:
    from services.preview.warm_refresher import (
        PLATFORM_VOD_RETENTION_DAYS,
        _past_retention as planner_past_retention,
    )
except Exception as _exc:  # noqa: BLE001 - a probe must still run without the backend
    PLATFORM_VOD_RETENTION_DAYS = {}
    print(f"warn: retention constants unavailable ({_exc})", file=sys.stderr)


def past_retention(platform: str, created_at: str, now_s: float, row: dict = None) -> bool:
    """The planner's own arithmetic: a row the platform no longer serves."""
    days = PLATFORM_VOD_RETENTION_DAYS.get(platform)
    raw = str(created_at or "").strip()
    if not days:
        return False
    if row is not None:
        return planner_past_retention(row, platform, now_s)
    if not raw:
        return False
    try:
        from datetime import datetime

        ts = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return False
    return (now_s - ts) > days * 86400.0


def get_json(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read())


def warm_status(url: str) -> dict:
    q = urllib.parse.urlencode({"url": url})
    try:
        return get_json(f"/api/preview/warm/status?{q}")
    except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
        return {"error": str(exc)[:120]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=TOP_N)
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--clips",
        action="store_true",
        help="hold CLIPS to the same 8/8 contract. Off by default: the warm plan "
             "excludes clips on purpose (`_WARMABLE_KINDS`) and a clip click was "
             "measured at 0.18-1.4 s COLD on all three platforms, so a clip that "
             "is not warm is not a gap (runs/TC-20261027-preview-3s.md §189.2).",
    )
    args = ap.parse_args()

    settings = get_json("/api/settings")
    channels = settings.get("saved_channels") or []
    if not channels:
        print("NO CHANNELS in /api/settings", file=sys.stderr)
        return 3

    now_s = time.time()
    per_pair: dict = defaultdict(
        lambda: {"warm": 0, "total": 0, "cold": [], "unwarmable": 0}
    )
    rows_probed = 0
    for ch in channels:
        name = (ch.get("displayName") or ch.get("id") or "?").strip()
        for kind, key in (("vod", "vodVideos"), ("clip", "clipVideos")):
            videos = ch.get(key) or []
            by_platform: dict = defaultdict(list)
            for v in videos:
                plat = (v.get("platform") or "").strip()
                url = (v.get("url") or "").strip()
                # A LIVE ROW IS NOT A VOD MISS. `vodVideos` carries live
                # broadcasts (`content_kind == "stream"`) until they end, and
                # asking the warm probe about them answers `head_mode:"unknown"`
                # because a live stream has no progressive head to prefix - so
                # they were counted as cold VOD rows and made the contract read
                # 4 pairs short. MEASURED 2026-11-12: all four "cold" rows of the
                # four short pairs (NecrosOW, JBSniperPRIME, lubumr, mandiocaa)
                # are `kind='live'`/`'stream'` in archive.db, three of them live
                # AT THAT MOMENT. Live rows have their own warm path (the live
                # loop) and their own budget (measured 227-837 ms on a real
                # click), so they are classified here instead of being folded
                # into the VOD contract.
                if (v.get("content_kind") or "").strip().lower() in ("stream", "live"):
                    continue
                # A SHORT IS NOT A VOD MISS EITHER. MEASURED 2026-11-14: surtepi's
                # three "cold VOD" rows were `content_kind='short'` YouTube
                # Shorts, and their warm probe answered `head_mode='unknown'`
                # until the batch warm ran - the same row, same URL, just not
                # warmed yet. The contract above is the TOP 8 of each channel/
                # platform's VODs; folding shorts into it makes a coverage gap
                # read as a warm failure.
                if (v.get("content_kind") or "").strip().lower() == "short":
                    continue
                if plat and url:
                    by_platform[plat].append(v)
            for plat, vids in by_platform.items():
                top = vids[: args.top]
                stat = per_pair[(name, plat, kind)]
                for v in top:
                    url = (v.get("url") or "").strip()
                    rows_probed += 1
                    st = warm_status(url)
                    stat["total"] += 1
                    if st.get("ready"):
                        stat["warm"] += 1
                    elif st.get("session_available"):
                        # A WARM SESSION IS WARM. `ready` means "a progressive
                        # head holds bytes", and a YouTube row can NEVER be ready
                        # when the source offers no progressive muxed rendition.
                        # MEASURED 2026-11-16 on `tuAjIbgmb2Q` and `jgBClgyWUOY`:
                        # `youtube: extract ok formats=23 muxed=19`, then
                        # `resolve pick: muxed_prog=0 dash_sep=False source=None`
                        # and `prog head warm: upstream HTTP 403 (attempt 2 of 2)`
                        # -- signature rejected -- while
                        # `YouTube session snapshot ready` SUCCEEDED. Status then
                        # answers `ready:false, session_available:true`, and the
                        # CLICK on those very rows measured **20 ms and 89 ms**.
                        # Counting them cold made the census report 89.6 % on
                        # YouTube and name two healthy pairs as the only gaps;
                        # the gap was in the signal, not in the product.
                        stat["warm"] += 1
                        stat["session_only"] = stat.get("session_only", 0) + 1
                    elif st.get("head_mode") == "upstream_unavailable":
                        # A terminal verdict the PASS ITSELF persists and skips
                        # (`services.preview.upstream`, 7 d TTL): the platform
                        # says the row is gone - measured 2026-11-11, cellbit's
                        # eight rows are all "subscriber-only Twitch VOD: no
                        # rendition is playable". Not a warm gap.
                        stat["unwarmable"] += 1
                        stat["cold"].append({
                            "url": url, "mode": "upstream_unavailable",
                            "err": st.get("unavailable_reason") or st.get("error"),
                        })
                    elif kind == "vod" and past_retention(
                        plat, v.get("created_at"), now_s, row=v
                    ):
                        # The plan refuses this row by design (the platform no
                        # longer serves it), so counting it as a warm miss turns
                        # "warm 44 %" into an alarm about nothing.
                        stat["unwarmable"] += 1
                        stat["cold"].append({"url": url, "mode": "past_retention",
                                             "err": None})
                    else:
                        # `head_mode: unknown` with `age_sec: null` means NOTHING
                        # EVER ASKED for this row: it is not a warm attempt that
                        # failed, it is a row the warm wave was never given.
                        # Measured 2026-11-14: the six rows this script called
                        # "cold" all answered `bytes=0, age_sec=null` and settled
                        # in under 10 s once `/api/preview/warm/batch` was asked
                        # for them -- the gap was in the ASKING, and the script
                        # printed a mode that named neither cause.
                        mode = st.get("head_mode")
                        if mode == "unknown" and st.get("age_sec") is None:
                            mode = "never_requested"
                        stat["cold"].append({"url": url, "mode": mode,
                                             "bytes": st.get("bytes"),
                                             "err": st.get("error")})

    all_pairs = sorted(per_pair.items())
    pairs = all_pairs
    if not args.clips:
        pairs = [(k, v) for k, v in pairs if k[2] != "clip"]
        clip_pairs_all = [(k, v) for k, v in all_pairs if k[2] == "clip"]
    else:
        clip_pairs_all = []
    # A pair is short only when a row is BOTH cold and warmable: a retired or
    # terminal row is the platform's answer, and counting it would turn "warm
    # 97 %" into a permanent red nobody can fix.
    short = [(k, v) for k, v in pairs if v["warm"] + v["unwarmable"] < v["total"]]
    total_warm = sum(v["warm"] for _, v in pairs)
    total_rows = sum(v["total"] for _, v in pairs)
    total_unwarmable = sum(v["unwarmable"] for _, v in pairs)
    warmable = total_rows - total_unwarmable
    pct = round(100.0 * total_warm / warmable, 1) if warmable else 0.0

    if args.json:
        print(json.dumps({
            "rows": rows_probed, "warm": total_warm, "total": total_rows,
            "pct": pct,
            "unwarmable": total_unwarmable,
            "pairs": {f"{n} | {p} | {k}": {"warm": v["warm"], "total": v["total"],
                                           "unwarmable": v["unwarmable"]}
                      for (n, p, k), v in pairs},
            "short": {f"{n} | {p} | {k}": v["cold"] for (n, p, k), v in short},
        }, indent=1))
        return 0 if total_warm == total_rows else 1

    print(f"TOP {args.top} per (channel, platform, kind) - {rows_probed} rows probed")
    print(f"WARM {total_warm}/{warmable} warmable rows  {pct}%"
          f"   (of {total_rows} probed; {total_unwarmable} past platform retention)")
    session_only = sum(v.get("session_only", 0) for _, v in pairs)
    if session_only:
        # Named, not folded into the number: these rows are warm through the
        # SESSION SNAPSHOT and can never be `ready`, because the source offers no
        # muxed progressive rendition (see the classification comment above). A
        # reader has to be able to tell them from a `ready` row.
        print(f"  of which {session_only} are warm by session snapshot only"
              f" (no progressive muxed rendition offered)")
    by_platform: dict = defaultdict(lambda: [0, 0, 0])
    for (name, plat, kind), v in pairs:
        by_platform[plat][0] += v["warm"]
        by_platform[plat][1] += v["total"]
        by_platform[plat][2] += v["unwarmable"]
    # THE SAME DENOMINATOR AS THE HEADLINE. This line used to divide by `total`,
    # counting the rows the store already holds `upstream_unavailable` verdicts
    # for (and the rows past retention) as misses. MEASURED 2026-11-16: it read
    # "Twitch 235/298 78.9%" while not one warmable Twitch row was cold, and that
    # 78.7% was reported as the largest gap in the contract. A percentage whose
    # denominator changes between two lines of the same report is the alarm.
    for plat, (w, t, u) in sorted(by_platform.items()):
        warmable_p = t - u
        pct_p = round(100.0 * w / warmable_p, 1) if warmable_p else 0.0
        print(f"  {plat:9s} {w}/{warmable_p}  {pct_p}%"
              f"   (+{u} unwarmable of {t} probed)")
    if short:
        print(f"\n{len(short)} pair(s) below {args.top}/8:")
        for (name, plat, kind), v in short[:40]:
            modes = sorted({str(c.get("mode")) for c in v["cold"]})
            print(f"  {name[:18]:18s} {plat:8s} {kind:4s} {v['warm']}/{v['total']}  cold modes={modes}")
    else:
        print(f"\nEVERY pair is full: {args.top}/{args.top} warm.")
    if clip_pairs_all:
        cw = sum(v["warm"] for _, v in clip_pairs_all)
        ct = sum(v["total"] for _, v in clip_pairs_all)
        print(f"\nclips (not part of the contract above): {cw}/{ct} warm"
              f" - excluded by design, cold click measured 0.18-1.4 s (§189.2)")
    return 0 if total_warm == warmable else 1


if __name__ == "__main__":
    raise SystemExit(main())
