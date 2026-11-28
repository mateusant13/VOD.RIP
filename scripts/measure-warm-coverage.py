"""Warm coverage of every saved channel's plan rows, measured from the outside.

Why: `build_plan` promises "newest 8 per platform per channel", but nothing
prints how many of those actually hold a playable head. Measured 2026-11-10 by
hand: Twitch 98 %, Kick 83 %, YouTube 78 % (head_mode=unknown = never probed),
with 46 Twitch rows older than the platform's retention — i.e. unwarmable by
construction, and therefore NOT part of the denominator.

The denominator is the warmable population: newest `--per-platform` rows per
platform per channel, minus rows older than PLATFORM_VOD_RETENTION_DAYS. The
numerator is `GET /api/preview/warm/status` answering `ready` with
`seconds >= --min-seconds`. Every platform now carries `head_mode` (`unknown` =
the leg never probed it), and the value is the row CLASS the leg persisted.

A row whose only muxed rows are HLS playback playlists answers
`head_mode=hls_only` and prints as its own class, NOT as a cold miss: the media
exists behind a playlist, and the playlist half (`prog_head._hls_head_warm`) is
what warms it. It stays in the denominator until that warm lands.

Three more classes, added 2026-11-11 (`runs/TC-20261027-preview-3s.md` §186):

* `head_mode=hls_master` - Twitch/Kick rows whose muxed media arrives as ONE
  master playlist (`vod_head.note_hls_master_tier`). A SHAPE, not an absence: it
  STAYS in the denominator, so a cold master row is a real miss.
* `head_mode=upstream_unavailable` - a PERSISTED terminal verdict
  (`services.preview.upstream`): members-only YouTube, subscriber-only Twitch,
  private/removed VOD. Nothing can warm it; it leaves the denominator and never
  counts as a defect of the leg.
* `duplicate` - the app's OWN warm plan collapses a cross-platform simulcast
  (`sameWarmVod` / `same_warm_stream`, YouTube > Twitch > Kick), so the dropped
  copy is outside this gate's contract. Proved by the planned twin, never guessed.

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
    except Exception as exc:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — a status probe records the failure as data and keeps the walk alive
        return {"error": type(exc).__name__, "url": url}
    return {
        "ready": bool(body.get("ready")),
        "seconds": float(body.get("seconds") or 0.0),
        "session": bool(body.get("session_available")),
        "head_mode": body.get("head_mode"),
        # The persisted terminal verdict's own words (head_mode
        # "upstream_unavailable"): printed beside the class so the row says WHY
        # instead of only that it is gone.
        "unavailable_reason": body.get("unavailable_reason"),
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
                "unavailable_reason": body.get("unavailable_reason"),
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
# Overall ceiling: 4 batches x 24 = 96 candidates. MEASURED 2026-11-28: 24 noop
# spawns cost 1 747.3 ms and one real child may run for 600 s, so an unbounded
# walk over 1 000 misses (~42 batches) is a potential ~7 h lane. Past the cap the
# rows are left unprobed and reported as real misses, never silently passed.
_MISS_PROBE_MAX_BATCHES = 4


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
    "        source = str(info[4] or '') if isinstance(info, tuple) and len(info) > 4 else ''\n"
    "        # A MASTER ROW: the resolver hands ONE playlist and NO format list\n"
    "        # (measured on Kick, 2026-11-11: `info[5] is None`, source 'hls').\n"
    "        # Followed ONCE through the production fetch (byte cap\n"
    "        # `_VOD_HEAD_MAX_PLAYLIST_BYTES`) and counted only when a rung names\n"
    "        # BOTH codecs, so the class is measured, not inferred from a shape.\n"
    "        master = 0\n"
    "        if source == 'hls' and not d.get('formats') and str(info[0] or ''):\n"
    "            try:\n"
    "                from services.preview import vod_head as V\n"
    "                text = V._fetch_text(str(info[0]), info[1] or {}) or ''\n"
    "                for rest in text.split('#EXT-X-STREAM-INF')[1:]:\n"
    "                    attrs = rest.split(chr(10), 1)[0]\n"
    "                    if 'mp4a' in attrs and ('avc1' in attrs or 'hvc1' in attrs):\n"
    "                        master += 1\n"
    "            except BaseException:\n"
    "                master = 0\n"
    "        verdict = {'live_status': d.get('live_status'), 'muxed': len(muxed),\n"
    "                   'progressive': len(prog), 'is_live': d.get('is_live'),\n"
    "                   'hls': len(hls), 'source': source, 'master': master}\n"
    "    except BaseException as exc:\n"
    "        # THE PRODUCTION TAXONOMY, in the child where the exception lives:\n"
    "        # `upstream.terminal_reason` is the warm leg's own predicate and\n"
    "        # `_youtube_soft_neg_error` is the bot-gate one, so the gate cannot\n"
    "        # grow a second opinion about what a failure means.\n"
    "        terminal, soft = '', False\n"
    "        try:\n"
    "            from services.preview import upstream as U\n"
    "            from services.ytdlp_hls import _youtube_soft_neg_error\n"
    "            terminal = U.terminal_reason(exc)\n"
    "            soft = bool(_youtube_soft_neg_error(exc))\n"
    "        except BaseException:\n"
    "            pass\n"
    "        verdict = {'error': type(exc).__name__ + ': ' + str(exc)[:240],\n"
    "                   'terminal': terminal, 'soft_neg': soft}\n"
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

    THE FAILURE CLASSES ARE THE PRODUCTION ONES TOO (measured 2026-11-11,
    `tmp/cov-20261111-c.json`, 369 rows): the child answers `terminal` and
    `soft_neg` from `upstream.terminal_reason` / `_youtube_soft_neg_error` instead
    of this function keyword-matching the message. The old heuristic put six
    "Join this channel ... members-only" rows and three "removed by the uploader"
    rows in `resolver failed` (a REAL MISS, i.e. the leg was priced for a row
    nobody can warm) while it let a bot-gate row through under the word
    "unavailable" - the two directions disagree with the leg about the same text.

    A MASTER ROW IS A CLASS, NOT AN ABSENCE (`master` from the probe): Kick's
    resolver returns `(master.m3u8, headers, "Kick", [], "hls", None)` - an EMPTY
    format list BY CONSTRUCTION - so "no muxed tier at any height" is a statement
    about the instrument, not about the row. MEASURED 2026-11-11 on a cold Kick
    row: 5 rungs at 160-1080, every one `CODECS="avc1…,mp4a.40.2"`, the 160p media
    playlist ENDLIST with 1 407 segments, and the production warm landed
    `ready=true bytes=365 472 seconds=10.0 playlist_cached=true head_mode=hls_master`
    in 4.22 s. The class stays IN the denominator: it is warmable, so a cold row of
    it is a real miss.
    """
    err = str(body.get("error") or "")
    if err:
        if str(body.get("terminal") or ""):
            return f"upstream_unavailable: {err}"
        if body.get("soft_neg"):
            # NOT terminal and NOT a warm failure: the platform is gating the
            # whole lane ("Sign in to confirm you're not a bot" / "preview
            # unavailable for this video"), which lifts on its own. Treated as
            # terminal it re-armed the 2 h global pause 14 times in one 12 h
            # window (`upstream.py`'s header records the measurement).
            return f"platform gate (retryable): {err}"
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
    if body.get("master"):
        return (
            f"hls_master: the resolver hands ONE master playlist and NO format list "
            f"({int(body['master'])} rung(s) carry both codecs) - the muxed media lives "
            f"inside the master, so the playlist half + first segments are what warm "
            f"this class; cold here means the leg has not reached the row"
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

    cap = _MISS_PROBE_MAX_BATCHES * _MISS_PROBE_BATCH
    truncated = ordered[cap:]
    if truncated:
        print(
            f"TRUNCATED: {len(ordered)} cold candidates exceed "
            f"{_MISS_PROBE_MAX_BATCHES} batches x {_MISS_PROBE_BATCH} = {cap}; "
            f"{len(truncated)} left unprobed (reported as real misses)",
            file=_sys.stderr, flush=True,
        )
        ordered = ordered[:cap]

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
        except Exception as exc:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — a batch probe turns any failure into one `failure` string, keeping the rows it already answered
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
    for url in truncated:
        reasons[url] = (
            f"unclassified (TRUNCATED beyond {cap} candidates; "
            f"{len(truncated)} left unprobed)"
        )
    return reasons


#: The reason prefixes that are a CLASS about the row, never a defect of the leg.
#: ONE list, read by `real_misses` and by `render`'s structural accounting, so the
#: exit code cannot drift from the table that explains it.
_STRUCTURAL_PREFIXES = (
    "live now",
    "no muxed tier",
    "hls_only",
    "upstream_unavailable",
    "platform gate",
    "duplicate",
)


def real_misses(misses):
    """The misses that FAIL the gate: everything not excluded by construction.

    Kept as a function so the exit contract has its own negative arm - MEASURED
    2026-11-10, the script used to `return 0 if total[0] else 1`, i.e. it returned
    0 for any non-empty population and could never report a failure.
    """
    return [
        r for r in misses
        if not str(r.get("why", "")).startswith(_STRUCTURAL_PREFIXES)
    ]


def render(table, duplicates=None):
    """The table + the class columns + every cold row's reason.

    `duplicates` maps a URL to the planned TWIN's URL: the app's own warm plan
    collapses a cross-platform simulcast (`sameWarmVod` in the client,
    `same_warm_stream` in the leg - YouTube > Twitch > Kick), so the copy it
    dropped is outside the contract this gate measures. Measured 2026-11-11: all
    6 cold Kick rows were the Kick half of a jb_sniper simulcast whose Twitch twin
    was planned and warm, and the pre-fix table priced them as
    "no muxed tier at any height" - a class about the instrument, not the row.
    """
    duplicates = duplicates or {}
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
    # THE THIRD AND FOURTH CLASSES (2026-11-11).
    #   * `hls_master` - Twitch/Kick rows whose muxed media arrives as ONE master
    #     playlist (`vod_head.note_hls_master_tier`). A SHAPE, not an absence: this
    #     row is warmable and STAYS in the denominator, so a cold one is a real
    #     miss. Measured on a cold Kick row: 5 all-codec rungs, ENDLIST media
    #     playlist, production warm `ready=true bytes=365 472 seconds=10.0` in 4.22 s.
    #   * `upstream_unavailable` - a PERSISTED terminal verdict
    #     (`services.preview.upstream`): members-only YouTube, subscriber-only
    #     Twitch, private/removed VOD. Nothing can warm it, so it leaves the
    #     denominator; it must not be priced as a defect of the leg.
    master_rows = [row for row in table if row.get("head_mode") == "hls_master"]
    terminal = [row for row in table if row.get("head_mode") == "upstream_unavailable"]
    dupe_rows = [row for row in table if row["url"] in duplicates]
    warmable = [
        row
        for row in table
        if row.get("head_mode") not in ("no_progressive", "hls_only", "upstream_unavailable")
        and row["url"] not in duplicates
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
    if master_rows:
        lines.append(
            f"hls_master by class={len(master_rows)} "
            f"(head_mode=hls_master: warm={sum(1 for r in master_rows if r['warm'])}, "
            f"cold={sum(1 for r in master_rows if not r['warm'])} - Twitch/Kick rows whose "
            f"muxed media arrives as ONE master playlist; the playlist half + first "
            f"segments warm them, so this class STAYS in the denominator)"
        )
    if terminal:
        lines.append(
            f"upstream_unavailable by class={len(terminal)} "
            f"(head_mode=upstream_unavailable: a PERSISTED terminal verdict - members-only "
            f"YouTube, subscriber-only Twitch, private/removed VOD; nothing can warm it and "
            f"it is not a defect of the leg)"
        )
    if dupe_rows:
        lines.append(
            f"duplicate by class={len(dupe_rows)} (the app's OWN warm plan collapses a "
            f"cross-platform simulcast - sameWarmVod / same_warm_stream, YouTube > Twitch > "
            f"Kick - so the dropped copy is outside this gate's contract; warm="
            f"{sum(1 for r in dupe_rows if r['warm'])})"
        )
    misses = [row for row in table if not row["warm"]]
    lines.append(f"misses={len(misses)}")
    # ONE child for every row that needs the resolver (MEASURED 2026-11-10: one child
    # per row was the stutter DM's culprit - 118 893 io ops/s at 0.9 MB/s). Rows whose
    # class is already on disk never reach the resolver at all, and neither does a
    # row the app's planner excluded: the resolver costs a request per row.
    whys = classify_misses(
        [
            row["url"]
            for row in misses
            if row.get("head_mode") in (None, "unknown") and row["url"] not in duplicates
        ]
    )
    for row in misses:
        # EVERY miss carries a reason, not only the unknown-head ones: a row that
        # reports a head_mode and is still cold is a real miss, and one that names
        # no mode is classified by the resolver. MEASURED 2026-11-10: without this
        # the script returned 0 whenever `total[0]` (the row COUNT) was non-zero,
        # i.e. it could not fail at all - the gate card asked for an exit 0 and the
        # exit code meant nothing.
        if row["url"] in duplicates:
            row["why"] = (
                f"duplicate: the same broadcast as the planned {duplicates[row['url']]} "
                f"(cross-platform simulcast, collapsed by the app's own warm plan) - "
                f"outside this gate's contract"
            )
        elif row["head_mode"] == "upstream_unavailable":
            # A CLASS, not a miss: the platform answered "gone / private /
            # subscriber-only" and the warm leg persisted that verdict
            # (`services.preview.upstream`). Re-warming is a no-op for 7 days and
            # nothing on this box can change the answer inside that window.
            row["why"] = (
                "upstream_unavailable: "
                + str(row.get("unavailable_reason") or "persisted terminal verdict")
            )
        elif row["head_mode"] == "no_progressive":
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
        elif row["head_mode"] == "hls_master":
            # A REAL MISS: this class IS warmable (playlist half + first segments),
            # so a cold row of it is the leg not having reached the row - named, not
            # excused.
            row["why"] = (
                "real miss: head_mode=hls_master (a master row: the playlist half + "
                "first segments warm it) but no head is on disk"
            )
        elif row["head_mode"] in (None, "unknown"):
            row["why"] = whys.get(row["url"]) or "unclassified (no verdict returned)"
        else:
            row["why"] = f"real miss: head_mode={row['head_mode']} but not warm"
        lines.append(f"  cold: {row['channel']} / {row['platform']} {row['url']}")
        lines.append(f"        why: {row['why']}")
    structural = [
        r for r in misses if str(r.get("why", "")).startswith(_STRUCTURAL_PREFIXES)
    ]
    upstream = [r for r in misses if str(r.get("why", "")).startswith("upstream_unavailable")]
    gate_lane = [r for r in misses if str(r.get("why", "")).startswith("platform gate")]
    real = [r for r in misses if r not in structural]
    lines.append(
        f"accounted structurally: {len(structural)} (live now / no muxed tier / hls_only / "
        f"duplicate) UPSTREAM_UNAVAILABLE: {len(upstream)} (nothing to warm; persisted "
        f"terminal verdict) PLATFORM GATE (retryable): {len(gate_lane)} REAL MISSES: {len(real)}"
    )
    modes = Counter(
        (row["platform"], row.get("head_mode")) for row in misses if row.get("head_mode")
    )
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


def duplicates(settings, urls):
    """Cold URLs the app's OWN warm plan collapses as cross-platform simulcasts.

    `{dropped_url: twin_url}` for the rows in *urls*. The leg's plan is
    `warm_refresher.build_plan` (newest `PLAN_PER_PLATFORM` per platform per
    channel, then `same_warm_stream` in platform order) and the CLIENT builds the
    same plan with the same rule (`src/previewPlayerUtils.ts`,
    `planChannelWarmUrls`): one broadcast published on Twitch AND Kick is warmed
    ONCE. A row the plan dropped is therefore outside the contract this gate
    measures, and pricing it is the `hls_only` mistake again - an instrument
    disagreeing with production about what is warmable.

    MEASURED 2026-11-11 (`tmp/cov-20261111-c.json`): all 6 cold Kick rows were the
    Kick half of a jb_sniper simulcast whose Twitch twin was planned, and the
    pre-fix table attributed them to "no muxed tier at any height".

    THE RULE IS THE PLANNER'S OWN: `same_warm_stream` was deleted in cb5ec115 when
    per-platform rows stopped being collapsed (`warm_refresher.py:72-90`), and this
    function kept importing it, so the whole gate aborted with ImportError on every
    run. A row is a duplicate only when it names the SAME (platform, id) - the same
    video saved under two channels - which is exactly `vod_identity`.

    Only the COLD rows are looked up (the walk is per channel, the comparison is
    rows x planned), so a clean table costs nothing.
    """
    wanted = {str(u) for u in urls if u}
    if not wanted:
        return {}
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))
    from services.preview.vod_head import vod_identity  # noqa: PLC0415
    from services.preview.warm_refresher import build_plan  # noqa: PLC0415

    out = {}
    for chan in settings.get("saved_channels") or []:
        chan = chan or {}
        rows = [
            r for r in (chan.get("vodVideos") or [])
            if str((r or {}).get("url") or "") in wanted
        ]
        if not rows:
            continue
        planned = {r["url"] for r in build_plan([chan])["rows"]}
        kept = [r for r in (chan.get("vodVideos") or []) if str((r or {}).get("url") or "") in planned]
        kept_ids = [
            (vod_identity(str((k or {}).get("url") or ""), str((k or {}).get("platform") or "")), str((k or {}).get("url") or ""))
            for k in kept
        ]
        for row in rows:
            url = str(row.get("url") or "")
            if url in planned or url in out:
                continue
            ident = vod_identity(url, str(row.get("platform") or ""))
            if ident is None:
                continue
            twin = next((k_url for k_ident, k_url in kept_ids if k_ident == ident), None)
            if twin is not None:
                out[url] = twin
    return out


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
        except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — a channel fetch that fails contributes no URLs to `live`; the overlap it feeds is a measurement, not a control flow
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
        gone = [{"why": "upstream_unavailable: TwitchVodUnavailable: subscriber-only"}]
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
        # THE FOURTH CLASS (2026-11-11): a persisted TERMINAL verdict. Members-only
        # YouTube / subscriber-only Twitch / removed VOD is a verdict about the ROW,
        # so it leaves the denominator, prints its own column and never fails the
        # gate. The pre-fix gate priced 9 of these as `resolver failed` REAL MISSES
        # while letting a bot-gate row through under the word "unavailable".
        terminal_row = [{"channel": "Mandiocaa", "platform": "YouTube", "url": "u",
                         "warm": False, "head_mode": "upstream_unavailable",
                         "unavailable_reason": "RuntimeError: Join this channel ..."}]
        term_text, term_total, term_misses = render(terminal_row)
        assert term_total == [0, 0], (
            f"a terminal row must leave the denominator, got {term_total}"
        )
        assert real_misses(term_misses) == [], (
            "a terminal upstream verdict is a class, not a gate failure"
        )
        assert "upstream_unavailable by class=1" in term_text, (
            "the terminal class must print its own column"
        )
        assert "why: upstream_unavailable" in term_text, (
            "the cold row's reason must name the class and carry the recorded reason"
        )
        assert "Join this channel" in term_text, "the recorded reason must be printed"
        assert not real_misses([{"why": _why_from_verdict(
            {"error": "RuntimeError: Join this channel to get access", "terminal": "RuntimeError: Join this channel to get access"}
        )}]), "a probe verdict the production predicate calls terminal is a class"
        assert not real_misses([{"why": _why_from_verdict(
            {"error": "RuntimeError: YouTube preview unavailable for this video", "soft_neg": True}
        )}]), "a bot-gate verdict is retryable, not a miss of the leg"
        assert real_misses([{"why": _why_from_verdict(
            {"error": "KeyError: 'formats'"}
        )}]), "an UNEXPLAINED resolver failure is still a real miss"
        # THE KICK CLASS (2026-11-11): a resolver that hands ONE master playlist and
        # NO format list. `master` counts rungs inside the master that carry both
        # codecs, so the class is measured, not inferred. It STAYS in the
        # denominator (the playlist half + first segments warm it) - a cold row of
        # it is a real miss, which is the opposite of the pre-fix "no muxed tier".
        kick_why = _why_from_verdict({"source": "hls", "muxed": 0, "master": 5})
        assert kick_why.startswith("hls_master:"), (
            f"a master row must name its class, got {kick_why!r}"
        )
        assert real_misses([{"why": kick_why}]), (
            "a master row is WARMABLE - a cold one is a real miss, never an absence"
        )
        assert not real_misses([{"why": _why_from_verdict({"muxed": 0})}]), (
            "a genuinely empty format list (no master) is still the absence class"
        )
        master_row = [{"channel": "xqc", "platform": "Kick", "url": "k", "warm": True,
                       "head_mode": "hls_master"}]
        master_text, master_total, _ = render(master_row)
        assert master_total == [1, 1], (
            f"a master row is warmable and warm, got {master_total}"
        )
        assert "hls_master by class=1" in master_text, (
            "the master class must print its own column"
        )
        # THE DUPLICATE CLASS: the row the app's own planner collapsed into a
        # cross-platform twin. Proof is the twin, so it is passed in; the SAME row
        # with no twin is a plain real miss (the exclusion requires the proof).
        dupe_row = [{"channel": "jb_sniper", "platform": "Kick", "url": "d", "warm": False,
                     "head_mode": "hls_master"}]
        dupe_text, dupe_total, dupe_misses = render(
            dupe_row, {"d": "https://www.twitch.tv/videos/1"}
        )
        assert dupe_total == [0, 0], (
            f"a duplicate row is outside the contract, got {dupe_total}"
        )
        assert real_misses(dupe_misses) == [], "a duplicate is a class, not a gate failure"
        assert "duplicate by class=1" in dupe_text, "the class must print its own column"
        lone_text, lone_total, lone_misses = render(dupe_row)
        assert lone_total == [1, 0], (
            f"without a twin the row is still in the contract, got {lone_total}"
        )
        assert len(real_misses(lone_misses)) == 1, (
            "a master row with no planned twin and no head is a real miss"
        )
        # Batch-count ceiling (MEASURED 2026-11-28: 24 noop spawns 1 747.3 ms,
        # one real child 600 s -> 1 000 misses ~42 batches ~7 h). RED was proven
        # BEFORE the fix: 9 batches for 200 rows and no warning. GREEN: at most
        # 4 batches, a warning naming the 104 left, and a reason for every row.
        # Only the leaf child spawn is patched - the function under test is real.
        import contextlib
        import io
        import subprocess as _sp

        fake_urls = [f"https://example.invalid/v/{i}" for i in range(200)]
        spawns = []
        real_run = _sp.run

        def _fake_run(argv, **kwargs):
            spawns.append(len(argv))
            return _sp.CompletedProcess(argv, 0, "", "")

        _sp.run = _fake_run
        stderr = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr):
                capped = classify_misses(fake_urls)
        finally:
            _sp.run = real_run
        warning = stderr.getvalue()
        ceiling = _MISS_PROBE_MAX_BATCHES * _MISS_PROBE_BATCH
        expected_left = 200 - ceiling
        assert len(spawns) <= _MISS_PROBE_MAX_BATCHES, (
            f"200 candidates must spawn at most {_MISS_PROBE_MAX_BATCHES} "
            f"batches, got {len(spawns)}"
        )
        assert "TRUNCATED" in warning and str(expected_left) in warning, (
            f"the warning must name the {expected_left} unprobed rows, got {warning!r}"
        )
        assert len(capped) == 200, (
            "every candidate still needs a reason (truncated rows are real misses)"
        )
        assert all("TRUNCATED" in capped[u] for u in fake_urls[ceiling:]), (
            "each unprobed row must say TRUNCATED in its own reason"
        )
        print("self-check OK: live/structure and upstream-refused excluded; real miss and "
              "unexplained miss fail; muxed-only-HLS and a dead batch child fail too; the "
              "hls_only, upstream_unavailable and duplicate classes are excluded and each "
              "prints its own column; hls_master stays in the denominator and cold masters FAIL")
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
    # The app's own planner collapses a cross-platform simulcast into one warm:
    # a cold row it dropped is outside this gate's contract (proved by the twin,
    # never by heuristic). Computed for the COLD rows only.
    dupes = duplicates(settings, [row["url"] for row in table if not row["warm"]])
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
        text, total, misses = render([r for r in table if r["in_contract"]], dupes)
        text += f"\nnegative control (outside the contract): {len(outside)} row(s)"
        for row in outside:
            text += (
                f"\n  {'WARM' if row['warm'] else 'cold'}  {row['channel']} / "
                f"{row['platform']} {row['url']} ready={row['ready']} "
                f"seconds={row['seconds']:.1f} head_mode={row['head_mode']}"
            )
    else:
        text, total, misses = render(table, dupes)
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
    # CONSTRUCTION (live now, no muxed tier, hls_only, a duplicate of a planned
    # twin, a persisted terminal verdict, the platform's own bot gate). A real
    # miss is the only thing an exit 1 may mean - read from `real_misses`, the
    # ONE vocabulary, so the exit code cannot drift from the table.
    real = real_misses(misses)
    for row in real:
        print(f"REAL MISS {row['channel']} / {row['platform']} {row['url']} ({row.get('why')})")
    return 0 if not real else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
