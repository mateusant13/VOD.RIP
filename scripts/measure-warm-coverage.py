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


def population(settings, per_platform):
    """(channel, platform, url) rows the plan would hold, retention applied."""
    now = dt.datetime.now(dt.timezone.utc)
    rows = []
    for chan in settings.get("saved_channels") or []:
        name = str(chan.get("displayName") or chan.get("id") or "").strip()
        seen = defaultdict(int)
        for row in chan.get("vodVideos") or []:
            platform = str((row or {}).get("platform") or "").strip()
            url = str((row or {}).get("url") or "").strip()
            if platform not in WARMABLE or not url or seen[platform] >= per_platform:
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


def render(table):
    lines = []
    agg = defaultdict(lambda: [0, 0])
    for row in table:
        agg[row["platform"]][0] += 1
        agg[row["platform"]][1] += 1 if row["warm"] else 0
    total = [0, 0]
    for platform in sorted(agg):
        warm, plan = agg[platform][1], agg[platform][0]
        lines.append(f"{platform:8s} warmable={plan:4d} warm={warm:4d} {100 * warm / max(1, plan):3.0f}%")
        total[0] += plan
        total[1] += warm
    lines.append(f"{'ALL':8s} warmable={total[0]:4d} warm={total[1]:4d} {100 * total[1] / max(1, total[0]):3.0f}%")
    misses = [row for row in table if not row["warm"]]
    lines.append(f"misses={len(misses)}")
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
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", help="write the table here (implied by --diff)")
    parser.add_argument("--diff", help="compare against an earlier --out file")
    parser.add_argument(
        "--plan",
        action="store_true",
        help="ask whether the warm leg's YouTube PLAN contains the rows the "
             "contract names (newest 8 per channel from the live list)",
    )
    args = parser.parse_args(argv)

    settings = json.load(open(_settings_path(), encoding="utf-8"))
    if args.plan:
        return plan_overlap(settings)
    rows = population(settings, args.per_platform)
    started = time.monotonic()
    table = measure(rows, args.min_seconds, args.workers)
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
    return 0 if total[0] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
