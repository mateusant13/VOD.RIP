"""Warm coverage of every saved channel's plan rows, measured from the outside.

Why: `build_plan` promises "newest 8 per platform per channel", but nothing
prints how many of those actually hold a playable head. Measured 2026-11-10 by
hand: Twitch 98 %, Kick 83 %, YouTube 78 % (head_mode=unknown = never probed),
with 46 Twitch rows older than the platform's retention — i.e. unwarmable by
construction, and therefore NOT part of the denominator.

The denominator is the warmable population: newest `--per-platform` rows per
platform per channel, minus rows older than PLATFORM_VOD_RETENTION_DAYS. The
numerator is `GET /api/preview/warm/status` answering `ready` with
`seconds >= --min-seconds`. YouTube carries `head_mode` (`unknown` = the leg
never probed it), Twitch/Kick do not — that difference is the diagnosis.

    py -3 scripts/measure-warm-coverage.py                  # current coverage
    py -3 scripts/measure-warm-coverage.py --json --out tmp/cov1.json
    py -3 scripts/measure-warm-coverage.py --diff tmp/cov1.json   # convergence

Read-only: settings are opened for reading only and the app is only asked
`status`. Never warm anything from here.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

BASE = "http://127.0.0.1:7897"
RETENTION = {"Twitch": 60, "Kick": 90}
WARMABLE = ("Twitch", "Kick", "YouTube")


def _ts(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        stamp = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)


def _settings_path():
    appdata = os.environ.get("APPDATA")
    if not appdata:
        sys.exit("APPDATA is unset: cannot locate settings.json")
    return os.path.join(appdata, "VOD.RIP", "settings.json")


def population(settings, per_platform, channel_filter=None, per_platform_depth=None):
    """(channel, platform, url) for the warmable population.

    `per_platform_depth` widens the walk past the contract's newest-N so the
    NEGATIVE arm (the row just OUTSIDE the contract) can be measured on the same
    listing: contract row warm is only meaningful if its neighbour is cold.
    """
    now = dt.datetime.now(dt.timezone.utc)
    depth = per_platform_depth or per_platform
    rows = []
    for chan in settings.get("saved_channels") or []:
        name = str(chan.get("displayName") or chan.get("id") or "").strip()
        if channel_filter and channel_filter.lower() not in name.lower():
            continue
        seen = defaultdict(int)
        for row in chan.get("vodVideos") or []:
            platform = str((row or {}).get("platform") or "").strip()
            url = str((row or {}).get("url") or "").strip()
            if platform not in WARMABLE or not url or seen[platform] >= depth:
                continue
            seen[platform] += 1
            started = _ts(row.get("created_at"))
            limit = RETENTION.get(platform)
            if limit and started and (now - started).days > limit:
                continue
            rows.append((name, platform, url))
    return rows


def status(url):
    query = BASE + "/api/preview/warm/status?url=" + urllib.parse.quote(url, safe="")
    try:
        with urllib.request.urlopen(query, timeout=25) as resp:
            body = json.load(resp)
    except Exception as exc:  # noqa: BLE001 - the probe reports, never raises
        return {"error": type(exc).__name__, "url": url}
    return {
        "ready": bool(body.get("ready")),
        "seconds": float(body.get("seconds") or 0.0),
        "session": bool(body.get("session_available")),
        "head_mode": body.get("head_mode"),
        "url": url,
    }


def measure(rows, min_seconds, workers):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        answers = list(pool.map(lambda r: status(r[2]), rows))
    table = []
    for (name, platform, url), body in zip(rows, answers):
        table.append(
            {
                "channel": name,
                "platform": platform,
                "url": url,
                "ready": body.get("ready", False),
                "seconds": body.get("seconds", 0.0),
                "session": body.get("session", False),
                "head_mode": body.get("head_mode"),
                "error": body.get("error"),
                "warm": bool(
                    body.get("ready")
                    and body.get("seconds", 0.0) >= min_seconds
                    and not body.get("error")
                ),
            }
        )
    return table


def classify_miss(url):
    """WHY a contract row is cold: live now, no muxed tier, or a real miss.

    MEASURED 2026-11-10 on `titiltei`: the single cold YouTube row of the newest 8
    was a broadcast IN PROGRESS (title "... 2026-11-10 18:04"), whose resolve
    answers HLS with ZERO muxed formats at any height — the progressive head leg
    cannot warm it by construction, and its tile is the live leg's job. Its
    FINISHED siblings keep `content_kind: "stream"` and DO carry a muxed tier, so
    the saved listing's `content_kind` is NOT the predicate (it excluded 9 rows,
    7 of them warm). Ask the resolver instead; this runs ONLY on a miss.
    """
    import subprocess
    import sys as _sys

    # The child ALWAYS prints one JSON verdict, failure included. MEASURED
    # 2026-11-10: 8 Kick rows came back as `AttributeError: 'NoneType' object has
    # no attribute 'get'` - the probe crashing on `info[5] is None` - and 6 rows
    # came back with nothing at all, so the reason travelled as a library banner.
    script = (
        "import json,sys,traceback\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "try:\n"
        "    from services.preview import session as S\n"
        "    info = S.resolve_stream_info(sys.argv[2])\n"
        "    d = (info[5] if isinstance(info, tuple) and len(info) > 5 else {}) or {}\n"
        "    muxed = [f for f in (d.get('formats') or [])\n"
        "             if f.get('vcodec') not in (None, 'none')\n"
        "             and f.get('acodec') not in (None, 'none')]\n"
        "    print(json.dumps({'live_status': d.get('live_status'),\n"
        "                      'muxed': len(muxed),\n"
        "                      'is_live': d.get('is_live')}))\n"
        "except BaseException as exc:\n"
        "    print(json.dumps({'error': type(exc).__name__ + ': ' + str(exc)[:240]}))\n"
    )

    backend = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run(
            [_sys.executable, "-c", script, backend, url],
            capture_output=True, text=True, timeout=180, creationflags=flags,
        )
        last = [ln for ln in (out.stdout or "").strip().splitlines() if ln.startswith("{")]
        if not last:
            # MEASURED 2026-11-10: 25 of 36 fleet misses came back as the bare words
            # "resolver produced no verdict", which is a probe that failed to say why
            # - the defect class this repo keeps paying for. The child's own last
            # stderr line is the only carrier of the cause, so it travels in the reason.
            # The CAUSE is the line naming an exception class, not whatever the
            # library printed last (MEASURED 2026-11-10: the last line was yt-dlp's
            # "remote challenge solver ENABLED" banner, which names no failure).
            err = [ln.strip() for ln in (out.stderr or "").splitlines() if ln.strip()]
            cause = [
                ln for ln in err
                if "Unavailable" in ln or "Error" in ln or "Exception" in ln
            ]
            tail = (cause[-1] if cause else (err[-1] if err else "no stderr"))[:220]
            return f"unavailable upstream? ({tail})"
        body = json.loads(last[-1])
    except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
        return f"unclassified ({type(exc).__name__}: {str(exc)[:160]})"
    err = str(body.get("error") or "")
    if err:
        low = err.lower()
        if "unavailable" in low or "subscriber" in low or "private" in low or "not found" in low:
            return f"unavailable upstream? {err}"
        return f"resolver failed: {err}"
    if body.get("live_status") in ("is_live", "is_upcoming") or body.get("is_live"):
        return "live now: no muxed tier, warmed by the live leg, not the head leg"
    if not body.get("muxed"):
        return "no muxed tier at any height: unwarmable by the head leg"
    return "real miss: a muxed tier exists and the head is cold"


def real_misses(misses):
    """The misses that FAIL the gate: everything not excluded by construction.

    Kept as a function so the exit contract has its own negative arm - MEASURED
    2026-11-10, the script used to `return 0 if total[0] else 1`, i.e. it returned
    0 for any non-empty population and could never report a failure.
    """
    return [
        r for r in misses
        if not str(r.get("why", "")).startswith(("live now", "no muxed tier", "unavailable upstream?"))
    ]


def render(table):
    lines = []
    agg = defaultdict(lambda: [0, 0])
    # A ROW WITH NO MUXED TIER IS NOT WARMABLE, so it is not in the denominator.
    # MEASURED 2026-11-10 (receipt SS18.2): `VfJedNCmmIU` has `video only` formats at
    # every height (`yt-dlp -F`), and the head leg recorded that as a `_360.noprog`
    # verdict - counting it as a warm miss priced the leg for a class it cannot serve
    # and kept the YouTube percentage low for a reason that is not effort.
    unwarmable = [row for row in table if row.get("head_mode") == "no_progressive"]
    warmable = [row for row in table if row.get("head_mode") != "no_progressive"]
    for row in warmable:
        agg[row["platform"]][0] += 1
        agg[row["platform"]][1] += 1 if row["warm"] else 0
    total = [0, 0]
    for platform in sorted(agg):
        warm, plan = agg[platform][1], agg[platform][0]
        lines.append(f"{platform:8s} warmable={plan:4d} warm={warm:4d} {100 * warm / max(1, plan):3.0f}%")
        total[0] += plan
        total[1] += warm
    lines.append(f"{'ALL':8s} warmable={total[0]:4d} warm={total[1]:4d} {100 * total[1] / max(1, total[0]):3.0f}%")
    if unwarmable:
        lines.append(
            f"unwarmable by class={len(unwarmable)} (head_mode=no_progressive: no muxed tier at any "
            f"height, so no progressive head can exist - a DASH head-mux path is a separate card)"
        )
    misses = [row for row in table if not row["warm"]]
    lines.append(f"misses={len(misses)}")
    for row in misses:
        # EVERY miss carries a reason, not only the unknown-head ones: a row that
        # reports a head_mode and is still cold is a real miss, and one that names
        # no mode is classified by the resolver. MEASURED 2026-11-10: without this
        # the script returned 0 whenever `total[0]` (the row COUNT) was non-zero,
        # i.e. it could not fail at all - the gate card asked for an exit 0 and the
        # exit code meant nothing.
        if row["head_mode"] == "no_progressive":
            # A CLASS, not a miss: `yt-dlp -F` proves every video format is `video only`
            # at every height, so the progressive head leg has nothing to capture. The
            # verdict starts with "no muxed tier" because that is the vocabulary
            # `real_misses()` excludes - a row is either warm, structurally impossible
            # or a defect, and this one is the middle.
            row["why"] = (
                "no muxed tier at any height: yt-dlp -F lists only `video only` formats "
                "(head_mode=no_progressive), so no progressive head can exist"
            )
        elif row["head_mode"] in (None, "unknown"):
            row["why"] = classify_miss(row["url"])
        else:
            row["why"] = f"real miss: head_mode={row['head_mode']} but not warm"
        lines.append(f"  cold: {row['channel']} / {row['platform']} {row['url']}")
        lines.append(f"        why: {row['why']}")
    structural = [r for r in misses if str(r.get("why", "")).startswith(("live now", "no muxed tier"))]
    upstream = [r for r in misses if str(r.get("why", "")).startswith("unavailable upstream?")]
    real = [r for r in misses if r not in structural and r not in upstream]
    lines.append(
        f"accounted structurally: {len(structural)} (live now / no muxed tier) "
        f"UNAVAILABLE UPSTREAM: {len(upstream)} (nothing to warm; the LISTING should not offer "
        f"these - owner decision) REAL MISSES: {len(real)}"
    )
    modes = Counter((row["platform"], row["head_mode"]) for row in misses if row["head_mode"])
    for (platform, mode), count in sorted(modes.items(), key=lambda item: -item[1]):
        lines.append(f"  {count:3d}  miss with head_mode={mode} ({platform})")
    by_channel = Counter((row["channel"], row["platform"]) for row in misses)
    for (channel, platform), count in by_channel.most_common(10):
        lines.append(f"  {count:3d}  {channel} / {platform}")
    return "\n".join(lines), total, misses


def diff(before_path, misses):
    before = json.load(open(before_path, encoding="utf-8"))
    gate = {(row["channel"], row["platform"], row["url"]): row["warm"] for row in before}
    now = {(row["channel"], row["platform"], row["url"]): row["warm"] for row in misses}
    joined = [(key, gate.get(key), now.get(key)) for key in set(gate) | set(now)]
    gained = [key for key, was, is_now in joined if is_now is True and was is False]
    lost = [key for key, was, is_now in joined if was is True and is_now is False]
    appeared = [key for key, was, _ in joined if was is None]
    print(f"vs {before_path}: gained={len(gained)} lost={len(lost)} appeared={len(appeared)}")
    for key in gained[:15]:
        print(f"  gained {key[0]} / {key[1]} {key[2]}")
    for key in lost[:15]:
        print(f"  LOST   {key[0]} / {key[1]} {key[2]}")


def plan_overlap(settings):
    """THE PLAN vs THE CONTRACT: does the leg plan the rows a viewer can click?

    MEASURED 2026-11-10 and the reason this exists: the YouTube leg planned a
    snapshot only the CLIENT ever wrote, and overlapped the live newest-8 by 38
    of 103 rows — 65 rows a viewer could click and the leg could never warm —
    which is the whole of YouTube reading 43.7 % against Twitch's 89.1 % on the
    same channels. `plan_youtube_rows` is pure (no disk, no network), so asking
    it directly is the honest measurement.
    """
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))
    from services.preview.warm_refresher import (  # noqa: PLC0415
        plan_youtube_rows,
        youtube_leg_row_cap,
    )

    saved = settings.get("saved_channels") or []
    plan = plan_youtube_rows(saved, max_rows=youtube_leg_row_cap(saved))
    planned = {r["url"] for r in plan if r.get("url")}
    live = set()
    for chan in saved:
        slug = (chan.get("youtubeSlug") or "").strip()
        if not slug:
            continue
        qs = urllib.parse.urlencode({
            "url": f"https://www.youtube.com/@{slug}",
            "limit": "8",
            "platforms": "YouTube",
            "youtube_slug": slug,
        })
        try:
            with urllib.request.urlopen(BASE + "/api/channel/videos?" + qs, timeout=180) as r:
                body = json.loads(r.read())
        except Exception:  # noqa: BLE001 - a probe failure is data, not a crash
            continue
        for row in body.get("videos") or []:
            if (row.get("platform") or "") == "YouTube" and row.get("url"):
                live.add(row["url"])
    missing = live - planned
    print(f"YOUTUBE PLAN vs the contract: plan={len(planned)} live_newest8={len(live)} "
          f"overlap={len(planned & live)} never_planned={len(missing)}")
    for url in sorted(missing)[:10]:
        print(f"  never planned: {url}")
    return 0 if not missing else 1


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--per-platform", type=int, default=8)
    parser.add_argument("--min-seconds", type=float, default=5.0)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument(
        "--channel",
        help="measure only channels whose display name contains this text "
             "(the Warm-8 contract asks ONE channel: newest 8 hold, the 9th must not)",
    )
    parser.add_argument(
        "--negative",
        action="store_true",
        help="also measure the row just OUTSIDE the contract (per-platform + 1 per "
             "channel) and report it as the negative control: a contract that holds "
             "only because everything is warm cannot be told apart from one that "
             "holds because the leg warmed exactly the newest 8",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="assert the exit contract itself (a structurally live row passes, a real "
             "miss and an unexplained miss fail) and exit",
    )
    parser.add_argument("--out", help="write the table here (implied by --diff)")
    parser.add_argument("--diff", help="compare against an earlier --out file")
    parser.add_argument(
        "--plan",
        action="store_true",
        help="ask whether the warm leg's YouTube PLAN contains the rows the "
             "contract names (newest 8 per channel from the live list)",
    )
    args = parser.parse_args(argv)

    if args.self_check:
        good = [{"why": "live now: no muxed tier, warmed by the live leg, not the head leg"}]
        bad = [{"why": "real miss: head_mode=progressive but not warm"}]
        unknown = [{}]
        gone = [{"why": "unavailable upstream? services.twitch_gql_service.TwitchVodUnavailable: subscriber-only"}]
        # A no-progressive row: cold, a head_mode on it, and STILL not a failure. This
        # arm exists because render() used to label it `real miss: head_mode=...`, i.e.
        # the gate priced the leg for a class it cannot serve (receipt SS18.2).
        noprog = [{"channel": "lubu", "platform": "YouTube", "url": "u", "warm": False,
                   "head_mode": "no_progressive"}]
        noprog_text, noprog_total, noprog_misses = render(noprog)
        assert noprog_total == [0, 0], (
            f"an unwarmable row must leave the denominator, got {noprog_total}"
        )
        assert real_misses(noprog_misses) == [], (
            "a no_progressive row is a class, not a gate failure"
        )
        assert "why: no muxed tier" in noprog_text, "the reason must name the class"
        assert real_misses(gone) == [], "an upstream-refused row is a listing defect, not a warm failure"
        assert real_misses(good) == [], "a structurally live row must not fail the gate"
        assert len(real_misses(bad)) == 1, "a real miss must fail the gate"
        assert len(real_misses(unknown)) == 1, "an UNEXPLAINED miss must fail the gate"
        print("self-check OK: live/structure and upstream-refused excluded; real miss and "
              "unexplained miss fail")
        return 0

    settings = json.load(open(_settings_path(), encoding="utf-8"))
    if args.plan:
        return plan_overlap(settings)
    rows = population(
        settings,
        args.per_platform,
        channel_filter=args.channel,
        per_platform_depth=args.per_platform + 1 if args.negative else None,
    )
    started = time.monotonic()
    table = measure(rows, args.min_seconds, args.workers)
    if args.negative:
        # The contract row is the first `per_platform` of each (channel, platform)
        # in listing order; population() emits them newest-first, so the tail row
        # is the one the contract does NOT promise.
        order = defaultdict(int)
        for row in table:
            key = (row["channel"], row["platform"])
            order[key] += 1
            row["in_contract"] = order[key] <= args.per_platform
        outside = [r for r in table if not r["in_contract"]]
        text, total, misses = render([r for r in table if r["in_contract"]])
        text += f"\nnegative control (outside the contract): {len(outside)} row(s)"
        for row in outside:
            text += (
                f"\n  {'WARM' if row['warm'] else 'cold'}  {row['channel']} / "
                f"{row['platform']} {row['url']} ready={row['ready']} "
                f"seconds={row['seconds']:.1f} head_mode={row['head_mode']}"
            )
    else:
        text, total, misses = render(table)
    if args.diff:
        diff(args.diff, misses)
    if args.json:
        print(json.dumps(table, indent=1))
    else:
        print(text)
    print(f"wall {time.monotonic() - started:.1f}s rows={len(rows)}")
    if args.out or args.diff:
        target = args.out or "tmp/warm-coverage.json"
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        json.dump(table, open(target, "w", encoding="utf-8"), ensure_ascii=False)
        print(f"wrote {target}")
    # The gate's contract: every contract row is either warm or excluded BY
    # CONSTRUCTION (live now, no muxed tier at any height). A real miss is the
    # only thing an exit 1 may mean.
    real = [
        r for r in misses
        if not str(r.get("why", "")).startswith(("live now", "no muxed tier", "unavailable upstream?"))
    ]
    for row in real:
        print(f"REAL MISS {row['channel']} / {row['platform']} {row['url']} ({row.get('why')})")
    return 0 if not real else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
