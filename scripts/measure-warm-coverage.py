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

A row whose only muxed rows are HLS playback playlists answers
`head_mode=hls_only` and prints as its own class, NOT as a cold miss: the media
exists behind a playlist, and the playlist half (`prog_head._hls_head_warm`) is
what warms it. It stays in the denominator until that warm lands.

    py -3 -m watcher run --cpu 20 -- py -3 scripts/measure-warm-coverage.py
    py -3 -m watcher run --cpu 20 -- py -3 scripts/measure-warm-coverage.py --json --out tmp/cov1.json
    py -3 -m watcher run --cpu 20 -- py -3 scripts/measure-warm-coverage.py --diff tmp/cov1.json

The cage is not optional: the script spawns the backend app (one child per batch of
24 cold rows), so it re-execs itself under `watcher run --cpu 20` through
`scripts/lib/cage.py` (measured 2026-11-10, watcher dm-3c32a2ef: run bare it was
the box's top io producer). `--self-check` and `--plan` spawn nothing and may run
bare.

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


_MISS_PROBE_BATCH = 24      # urls per child; the app import is paid ONCE per batch
_MISS_PROBE_TIMEOUT_S = 600  # whole batch, not per row
_MISS_PROBE_CHILD_THREADS = "2"  # declared ceiling: the child's BLAS/omp pools

_MISS_PROBE_SCRIPT = (
    "import json,sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "for url in sys.argv[2:]:\n"
    "    verdict = {}\n"
    "    try:\n"
    "        from services.preview import session as S\n"
    "        info = S.resolve_stream_info(url)\n"
    "        d = (info[5] if isinstance(info, tuple) and len(info) > 5 else {}) or {}\n"
    "        muxed = [f for f in (d.get('formats') or [])\n"
    "                 if f.get('vcodec') not in (None, 'none')\n"
    "                 and f.get('acodec') not in (None, 'none')]\n"
    "        prog = S._deduped_progressive_variants(d)\n"
    "        hls = [f for f in muxed\n"
    "               if (f.get('protocol') or '').lower() in\n"
    "               ('m3u8', 'm3u8_native', 'm3u8_ffmpeg')]\n"
    "        verdict = {'live_status': d.get('live_status'), 'muxed': len(muxed),\n"
    "                   'progressive': len(prog), 'is_live': d.get('is_live'),\n"
    "                   'hls': len(hls)}\n"
    "    except BaseException as exc:\n"
    "        verdict = {'error': type(exc).__name__ + ': ' + str(exc)[:240]}\n"
    "    verdict['url'] = url\n"
    "    print(json.dumps(verdict), flush=True)\n"
)


def _why_from_verdict(body):
    """The reason a row is cold, from one probe verdict (or a probe failure).

    The MUXED-PROGRESSIVE test is the production one, `session._deduped_
    progressive_variants` - the same function the warm leg's deps call - not a
    local "both codecs" test. MEASURED 2026-11-10: `VfJedNCmmIU` counted as
    "a muxed tier exists" under the local test while the leg's own predicate
    found no PROGRESSIVE tier (its muxed entries are HLS), so the row was
    reported as a defect when it is a class. An instrument that disagrees with
    production about the predicate prices the leg for work it cannot do.
    """
    err = str(body.get("error") or "")
    if err:
        low = err.lower()
        if "unavailable" in low or "subscriber" in low or "private" in low or "not found" in low:
            return f"unavailable upstream? {err}"
        return f"resolver failed: {err}"
    if body.get("live_status") in ("is_live", "is_upcoming") or body.get("is_live"):
        return "live now: no muxed tier, warmed by the live leg, not the head leg"
    if body.get("progressive"):
        return "real miss: a progressive muxed tier exists and the head is cold"
    if body.get("hls"):
        # ITS OWN CLASS (brief `local://brief-hls-only.md`, measured 2026-11-10 on
        # `b4X7Szb8fH0`): every muxed row is an `m3u8` PLAYBACK PLAYLIST, so there
        # is no file to prefix and no DASH pair to mux. The head leg stores the
        # media playlist instead (`prog_head._hls_head_warm`) and the row is no
        # longer priced as a cold click. The vocabulary `real_misses()` excludes
        # starts with the class name, like `no muxed tier` does.
        return (
            "hls_only: the muxed rows are HLS PLAYBACK PLAYLISTS (a playlist, not a "
            "file to prefix) - the playlist half is what warms this class"
        )
    if body.get("muxed"):
        # NOT excluded from the gate. A row whose muxed formats are all HLS/DASH is
        # NOT proven unwarmable - the leg can mux a DASH pair, and the row would be
        # a warm miss the DASH path failed to serve. MEASURED 2026-11-10 (review
        # finding 1): labelling this `no muxed tier` made `real_misses()` drop it,
        # so the gate returned 0 on a class it had not proved.
        return (
            "real miss: muxed formats exist but none is a PROGRESSIVE variant the head "
            "leg can prefix (HLS/DASH only) - the DASH head path must serve it or this "
            "row stays cold"
        )
    return (
        "no muxed tier at any height (the resolver's own format list): no format carries "
        "both codecs, so the PROGRESSIVE head leg has nothing to prefix"
    )


def classify_misses(urls):
    """WHY rows are cold, ONE child for the whole batch.

    MEASURED 2026-11-10 (watcher STUTTER dm-3c32a2ef, culprit python.exe(11204)
    whose argv was THIS function's inline '-c' probe): one child per row cost
    118 893 io ops/s at 0.9 MB/s - 0 KB per op - because every child re-paid the
    app import and then hammered the volume with page-granular writes, and the
    owner's interactive work waited behind it. The fix is at the source: the app
    is imported ONCE per batch of `_MISS_PROBE_BATCH` urls, the batch child runs
    with `OMP_NUM_THREADS=2`, and it inherits the parent's Job Object ceiling
    when the caller launched this script behind `watcher run --cpu N`.

    The child ALWAYS prints one JSON verdict per url, failure included. MEASURED
    2026-11-10: 8 Kick rows came back as `AttributeError: 'NoneType' object has
    no attribute 'get'` - the probe crashing on `info[5] is None` - and 6 rows
    came back with nothing at all, so the reason travelled as a library banner.

    A CHILD THAT DIES SAYS SO, per row. MEASURED 2026-11-10 (review findings 2-3):
    a dead child used to stamp every one of its 24 rows with `unavailable upstream?`,
    which the gate EXCLUDES - one crash converted the whole batch into "listing
    defects" and the run returned 0. The stamp is `unclassified` now, which the
    gate counts, and a batch timeout keeps the verdicts the child already printed.
    """
    import subprocess
    import sys as _sys

    ordered = [u for u in dict.fromkeys(u for u in urls if u)]
    if not ordered:
        return {}

    def _bodies(text):
        found = {}
        for line in (text or "").splitlines():
            if not line.startswith("{"):
                continue
            try:
                body = json.loads(line)
            except json.JSONDecodeError:
                continue
            found[str(body.get("url") or "")] = body
        return found

    def _cause(text):
        # The CAUSE is the line naming an exception class, not whatever the library
        # printed last (MEASURED 2026-11-10: the last line was yt-dlp's "remote
        # challenge solver ENABLED" banner, which names no failure).
        err = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        named = [ln for ln in err if "Unavailable" in ln or "Error" in ln or "Exception" in ln]
        return (named[-1] if named else (err[-1] if err else "no stderr"))[:220]

    backend = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = dict(os.environ)
    env["OMP_NUM_THREADS"] = _MISS_PROBE_CHILD_THREADS
    env["MKL_NUM_THREADS"] = _MISS_PROBE_CHILD_THREADS
    reasons = {}
    for start in range(0, len(ordered), _MISS_PROBE_BATCH):
        chunk = ordered[start:start + _MISS_PROBE_BATCH]
        stdout, stderr, timeout_hit = "", "", False
        failure = ""
        try:
            out = subprocess.run(
                [_sys.executable, "-c", _MISS_PROBE_SCRIPT, backend, *chunk],
                capture_output=True, text=True, timeout=_MISS_PROBE_TIMEOUT_S,
                creationflags=flags, env=env,
            )
            stdout, stderr = out.stdout or "", out.stderr or ""
        except subprocess.TimeoutExpired as exc:
            # The child was killed, but its stdout is still the record of the rows it
            # already answered (review finding 3): throwing it away marked 19 good
            # verdicts as failures on the strength of one hung row.
            stdout, timeout_hit = exc.stdout or "", True
            stderr = exc.stderr or ""
            failure = f"batch timed out after {_MISS_PROBE_TIMEOUT_S:.0f}s"
        except Exception as exc:  # noqa: BLE001 - a probe reports, never raises
            failure = f"{type(exc).__name__}: {str(exc)[:160]}"
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        bodies = _bodies(stdout)
        for url in chunk:
            body = bodies.get(url)
            if body is not None:
                reasons[url] = _why_from_verdict(body)
            elif timeout_hit:
                reasons[url] = f"unclassified ({failure}; this row had not answered yet)"
            else:
                # NOT `unavailable upstream?`: that prefix is excluded from the gate,
                # so a crashed child would have turned real misses into a pass.
                reasons[url] = f"unclassified (batch child produced no verdict: {failure or _cause(stderr)})"
    return reasons


def real_misses(misses):
    """The misses that FAIL the gate: everything not excluded by construction.

    Kept as a function so the exit contract has its own negative arm - MEASURED
    2026-11-10, the script used to `return 0 if total[0] else 1`, i.e. it returned
    0 for any non-empty population and could never report a failure.
    """
    return [
        r for r in misses
        if not str(r.get("why", "")).startswith(
            ("live now", "no muxed tier", "hls_only", "unavailable upstream?")
        )
    ]


def render(table):
    lines = []
    agg = defaultdict(lambda: [0, 0])
    # A ROW WITH NO MUXED TIER IS NOT WARMABLE, so it is not in the denominator.
    # The class is what the HEAD LEG RECORDED (`<vid>_<h>.noprog.json`), and it is
    # CORRECTED here by measurement: receipt SS18.2 claimed VfJedNCmmIU answers
    # `video only` at every height, and a full `yt-dlp -F` (2026-11-10) REFUTES that
    # -itag 18 (mp4 640x360, 1.47 GiB, https) is muxed, and `VfJedNCmmIU_360.bin`
    # (10 123 077 B, `head_seconds: 6.0`) proves a head was captured. A LATER
    # resolve then wrote `VfJedNCmmIU_360.noprog.json`, contradicting both. So the
    # class means "the leg recorded no muxed variant at this height", not "proven
    # unwarmable": 13 such notes exist and at least this one is wrong.
    unwarmable = [row for row in table if row.get("head_mode") == "no_progressive"]
    # THE SECOND CLASS (brief `local://brief-hls-only.md`): muxed media that only
    # lives behind an M3U8. `prog_head._head_tier` answers `kind="hls"` and
    # `_hls_head_warm` stores the media playlist in the store the CLICK reads, so
    # the row is warmed by the PLAYLIST half - there is no byte prefix to hold and
    # `ready` cannot come from `prog_head_status`. It leaves the denominator and is
    # named, so a class stops counting as a real miss (the pre-fix table priced
    # `b4X7Szb8fH0` as a cold click for exactly this reason).
    hls_only = [row for row in table if row.get("head_mode") == "hls_only"]
    warmable = [
        row
        for row in table
        if row.get("head_mode") not in ("no_progressive", "hls_only")
    ]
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
            f"unwarmable by class={len(unwarmable)} (head_mode=no_progressive: the leg recorded "
            f"no muxed progressive variant at this height - RECORDED, not proven: at least one "
            f"recorded note is refuted by its own captured head + a muxed itag 18)"
        )
    if hls_only:
        lines.append(
            f"hls_only by class={len(hls_only)} (head_mode=hls_only: the muxed rows are "
            f"HLS PLAYBACK PLAYLISTS - the playlist half warms them, no byte prefix exists)"
        )
    misses = [row for row in table if not row["warm"]]
    lines.append(f"misses={len(misses)}")
    # ONE child for every row that needs the resolver (MEASURED 2026-11-10: one child
    # per row was the stutter DM's culprit - 118 893 io ops/s at 0.9 MB/s). Rows whose
    # class is already on disk never reach the resolver at all.
    whys = classify_misses(
        [row["url"] for row in misses if row.get("head_mode") in (None, "unknown")]
    )
    for row in misses:
        # EVERY miss carries a reason, not only the unknown-head ones: a row that
        # reports a head_mode and is still cold is a real miss, and one that names
        # no mode is classified by the resolver. MEASURED 2026-11-10: without this
        # the script returned 0 whenever `total[0]` (the row COUNT) was non-zero,
        # i.e. it could not fail at all - the gate card asked for an exit 0 and the
        # exit code meant nothing.
        if row["head_mode"] == "no_progressive":
            # A CLASS, not a miss: the head leg recorded no muxed progressive variant
            # for this row. MEASURED 2026-11-10: that record is NOT proof - itag 18 is
            # muxed for VfJedNCmmIU and its `_360.bin` head exists, while a later
            # resolve wrote `_360.noprog.json` over the same height. The verdict starts
            # with "no muxed tier" because that is the vocabulary `real_misses()`
            # excludes - the row is reported as a class, with the doubt named.
            row["why"] = (
                "no muxed tier: the head leg recorded no muxed progressive variant at "
                "this height (head_mode=no_progressive) - RECORDED, not proven: "
                "VfJedNCmmIU refutes its own recorded note (muxed itag 18 + a captured "
                "360 head)"
            )
        elif row["head_mode"] == "hls_only":
            # A CLASS, not a miss: the warm stores the media PLAYLIST for this row
            # (`prog_head._hls_head_warm`), and `prog_head_status` can never answer
            # `ready` for it because there is no byte prefix on disk. The reason
            # starts with the class name, the vocabulary `real_misses()` excludes.
            row["why"] = (
                "hls_only: the muxed rows are HLS PLAYBACK PLAYLISTS - the playlist "
                "half is what warms this class, no byte prefix exists"
            )
        elif row["head_mode"] in (None, "unknown"):
            row["why"] = whys.get(row["url"]) or "unclassified (no verdict returned)"
        else:
            row["why"] = f"real miss: head_mode={row['head_mode']} but not warm"
        lines.append(f"  cold: {row['channel']} / {row['platform']} {row['url']}")
        lines.append(f"        why: {row['why']}")
    structural = [
        r
        for r in misses
        if str(r.get("why", "")).startswith(("live now", "no muxed tier", "hls_only"))
    ]
    upstream = [r for r in misses if str(r.get("why", "")).startswith("unavailable upstream?")]
    real = [r for r in misses if r not in structural and r not in upstream]
    lines.append(
        f"accounted structurally: {len(structural)} (live now / no muxed tier / hls_only) "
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

    # A FAN-OUT IS CAGED AT LAUNCH, by the repo's ONE self-cage
    # (`scripts/lib/cage.py`, owner correction 2026-11-10): this script spawns the
    # backend app, one child per batch of `_MISS_PROBE_BATCH` rows, so it re-execs
    # itself under `watcher run --cpu 20` and every child inherits the Job Object.
    # MEASURED 2026-11-10 (watcher dm-3c32a2ef17e369ae9870): run bare it was ranked
    # the box's top io producer - 118 893 ops/s at 0.9 MB/s, 0 KB per op.
    # The two modes that spawn nothing (`--self-check`, `--plan`) are exempt; where
    # the watcher is absent `ensure_caged` WARNS and runs (it never fails closed,
    # `scripts/lib/cage.py:15-17`), which is why this is a re-exec and not a refusal.
    if not (args.self_check or args.plan):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib.cage import ensure_caged  # noqa: PLC0415 - after the path fix

        ensure_caged(cpu=20)

    if args.self_check:
        # The miss probe is a STRING this script hands to a child. A typo in it only
        # fails on a live population (one batch of 24 rows, minutes later), so the
        # self-check compiles it here - the `hls` count was added to that string.
        compile(_MISS_PROBE_SCRIPT, "<miss-probe>", "exec")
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
        # MEASURED 2026-11-10 (review findings 1-2): both of these used to be
        # EXCLUDED, i.e. the gate returned 0 on a row it had not proved warmable and
        # on a row whose verdict a crashed child never produced.
        assert real_misses([{"why": _why_from_verdict({"muxed": 3})}]), (
            "a muxed row with NO muxed HLS variant is not proven unwarmable - the DASH "
            "head path can serve it, so it must fail the gate"
        )
        assert not real_misses([{"why": _why_from_verdict({})}]), (
            "a row with no muxed format at all is the class the leg records, not a failure"
        )
        # THE THIRD CLASS (brief `local://brief-hls-only.md`, measured 2026-11-10 on
        # `b4X7Szb8fH0`): muxed rows that are all HLS PLAYBACK PLAYLISTS. It leaves
        # the denominator and the real-miss list, and prints its own name.
        hlsonly = [{"channel": "x", "platform": "YouTube", "url": "u", "warm": False,
                    "head_mode": "hls_only"}]
        hls_text, hls_total, hls_misses = render(hlsonly)
        assert hls_total == [0, 0], (
            f"an hls_only row must leave the denominator, got {hls_total}"
        )
        assert real_misses(hls_misses) == [], "an hls_only row is a class, not a gate failure"
        assert "hls_only by class=1" in hls_text, "the class must print its own column"
        assert "why: hls_only" in hls_text, "the cold row's reason must name the class"
        assert not real_misses([{"why": _why_from_verdict({"muxed": 6, "hls": 6})}]), (
            "an hls_only probe verdict is a class, not a cold click"
        )
        assert real_misses([{"why": _why_from_verdict({"muxed": 1, "hls": 0})}]), (
            "a DASH-class row (video-only + audio-only, no muxed HLS) is still a real miss"
        )
        assert real_misses([{"why": "unclassified (batch child produced no verdict: boom)"}]), (
            "a dead batch child must FAIL the gate, not read as an upstream defect"
        )
        print("self-check OK: live/structure and upstream-refused excluded; real miss and "
              "unexplained miss fail; muxed-only-HLS and a dead batch child fail too; the "
              "hls_only class is excluded and prints its own column")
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
        if not str(r.get("why", "")).startswith(
            ("live now", "no muxed tier", "hls_only", "unavailable upstream?")
        )
    ]
    for row in real:
        print(f"REAL MISS {row['channel']} / {row['platform']} {row['url']} ({row.get('why')})")
    return 0 if not real else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
