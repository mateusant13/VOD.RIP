"""Continuous VOD-head refresher — keeps the rows a person can click warm.

Owner's order (2026-11-08): for the last 8 videos of EACH platform of EACH saved
channel, the first 5-8 s of media must already be on disk, so the first frame is
instant. Until this module the warmth was GESTURE-driven — hover (`/warm/vod`),
channel open (`/warm/vod?wave=1`), grid load (`/warm/batch`) — so it followed
the mouse and died with the tab. This pass keeps it instead, from the list the
client fetched into `settings.saved_channels[].vodVideos` — refreshed from each
platform first (`refresh_channel_lists`) when that list went stale — on a timer,
and resumes across restarts.

WHY THE LIST IS REFRESHED, NOT JUST READ
----------------------------------------
Measured 2026-11-09: the saved list is whatever the client last fetched, so it
carried 262 expired Twitch VODs (rows dated 2026-08-08 … 2026-11-04, every one
`TwitchVodUnavailable` and holding a slot for an hour of cooldown at a time),
34 of 300 plan rows permanently red — and it MISSED whole platforms: `lubu` had
170 Twitch rows and 0 Kick rows while `GET /api/channel/videos?url=https://kick.com/lubu`
returned 10 Kick VODs in 2026 ms. "Newest 8 per platform per channel" is
unreachable from a list that has no rows for one of the platforms, so the pass
refreshes a stale list from the platform (same `list_channel_videos_sync` the
channel route calls), writes it back for the UI too, and drops rows that are
OLDER than the platform's own retention (`PLATFORM_VOD_RETENTION_DAYS`) instead
of retrying them every hour. Bounded to `LIST_REFRESH_MAX_PER_PASS` channels per
tick, oldest-list-first.

THE PACING, MEASURED ON THIS BOX (2026-11-08)
---------------------------------------------
    | platform | learned ceiling | AUTO refill          | one capture                  | plan rows | captures/h @6 h |
    | Twitch   | 30.0 rpm        | 21.0 rpm (1 / 2.9 s) | 1 GQL resolve (1.5 s cold)   | 269       | 45              |
    | Kick     | 4.0 rpm (FLOOR) | 2.8 rpm (1 / 21.4 s) | 1 API GET (0.4 s) + wait     | 40        | 7               |

`rate_budget` is the pacer and this module invents no second throttle: every
resolve runs with `origin="auto"`, so it draws from the AUTO pool and can never
spend the USER reservation a click draws from. Kick's 21.4 s is not a network
cost — the JSON GET is 390-422 ms — it is the AUTO pool at the learned floor
(`primed ceilings from history: {'kick': 4.0}` => 0.70 x 4 = 2.8 rpm). That is
why the PLAN matters more than the pacer: the Kick plan was 40 rows when only 5
saved channels carried Kick rows in their `vodVideos` (a full Kick sweep ~15 min
of wall clock, 2.5% of a 6 h budget); with the list refresh in place every
channel that HAS a Kick archive contributes up to 8 rows, so the coverage is what
the platform actually offers rather than what the client happened to fetch.

Disk (same measurement): Twitch head 0.68 MB mean / 0.64 median / 4.32 max plus
0.13 MB playlist; Kick 0.36 MB plus 0.19 MB. At the table's rates the refresher
writes ~36 + 4 MB/hour in steady state, inside the 720-head / 1 GiB ceiling.
MEASURED SWEEP (first pass after this module landed, 12:01:27 -> 12:26:43):
+146 heads / +76.2 MB in 25.3 min = 346 heads/h and 181 MB/h while it is filling
a COLD fleet; the tier ended at 348 heads / 209 MB, i.e. 20% of the cap and 48%
of the 720 slots, and the steady-state rate falls to the 6 h bound (52/h). It
only ever warms the OPEN RUNG (the rung a player opens, `_HEAD_LOWEST_HEIGHT`),
never a ladder.

WHY A 6 h AGE BOUND, AND WHY IT IS NOT THE POINT
------------------------------------------------
Stored segment URLs carry no signature (Twitch `d1m7jfoe9zdc1j.cloudfront.net`
path, Kick `stream.kick.com/ivs` path: zero query params in the stored
playlists), and a 5.1 h Twitch / 5.0 h Kick head still answered 206 on a Range
GET. So the bytes do not go stale; the bound is a safety net for a rotated URL.
What the pass is really for is COVERAGE (a row that was never warmed) and
EVICTION (the 1 GiB budget drops the oldest heads), which is why a fresh row is
skipped with ZERO network calls instead of being re-fetched on a timer.

YIELDING TO THE OWNER
---------------------
Every capture is preceded by `wait_until_idle` and the governor's own pacing wait
is taken in 250 ms slices that abort the moment `user_activity` says a person is
active, so a pass stands down instead of racing a click. It also refuses a
platform whose real limit backoff is armed (`rate_budget.in_backoff`) — warming
through a 30 min kick_gate freeze is how a slow warm becomes a dead platform.

PER-PLATFORM ROWS ARE NEVER COLLAPSED (2026-11-12)
-------------------------------------------------
This pass used to collapse a stream published on Twitch AND Kick into ONE row
(the client's `sameWarmVod` rule, `WARM_DEDUPE_*` in `src/previewPlayerUtils.ts`),
claiming Twitch first. A warm is keyed by (platform, id) — `vod_head` stores
`twitch_2926188923` and `kick_b054e4a9-…` as different files — so the collapsed
Kick row was a CLICKABLE grid row that no pass ever warmed. MEASURED on the
owner's own settings: `xqc` had 16 Kick rows and the plan took the 5 NEWEST ones
away from the Kick rank (740b79a4 / c8b334f5 / 6398d731 / 11140899 / 025962f7)
in favour of Twitch twins, so `/api/preview/warm/status` answered 3/8 on that
channel's Kick newest-8 while the Twitch twins were warm; the same shape on
`jb_sniper` (5/8) and `guiven` (7/8) — exactly the plan's `deduped=13`. The
owner's contract is the newest eight of EVERY (channel, platform), so a row is
now only a duplicate when it names the SAME (platform, id): a true copy of one
video across two saved channels.

DISK OBEYS THE PLAN TOO (owner order 2026-11-23)
------------------------------------------------
"Make sure the warm never just grows forever of the previews. The last 8 of
each platform is warm. If a new video is detected, the 8th is removed from the
disk to create a new warm." `_CHANNEL_WARM_SLOTS_MAX` bounded in-memory
snapshots, and the byte budgets only trimmed under pressure, so a channel that
rotated its top-8 left the older heads on disk until the tier filled. Each pass
now prunes both tiers to the identities the plan still names, keeping files
younger than 180 s so an in-flight write is never cut. Every head reader is
disk-only, so a pruned row that is planned again just misses and is re-warmed.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from services.preview._state import preview_root

logger = logging.getLogger(__name__)

# Newest N warmable rows per platform per channel — the owner's number, and the
# same one the client planner uses (`WARM_PER_PLATFORM_LIMIT`).
PLAN_PER_PLATFORM = 8
# Clips fetched per channel per platform, on top of the VOD rows above. The
# owner asked for the top 8 of each channel/platform to be warm and a clip is a
# row a click can land on; 8 is the same number for the same reason, and the
# plan's own per-platform slot budget still decides how many are actually
# captured in a pass (`PLAN_PER_PLATFORM`). Clips are cheap to LIST (one GQL
# page) so fetching more than the pass will capture costs little and lets the
# ranking pick the best 8 instead of the first 8.
CLIP_WARM_PER_CHANNEL = 8
# A head (and its playlist) older than this is re-captured. See the module
# docstring: this is a rotated-URL safety net, not a correctness clock.
HEAD_REFRESH_AFTER_SEC = 6 * 3600.0
# Twitch keeps its resolve in `twitch_gql_service._VOD_PLAYBACK_CACHE` for
# 900 s. Refreshing the NEWEST row of each channel well inside that keeps a
# click's resolve at 0 ms instead of the 1.5 s cold GQL round trip.
RESOLVE_REFRESH_AFTER_SEC = 8 * 60.0
# Bounded per pass (see the pacing table): 20 x 2.9 s = 58 s of governor wait,
# i.e. 4 rpm of Twitch's 21 rpm AUTO, while cycling all 37 channels inside the
# 900 s cache TTL.
RESOLVE_REFRESH_MAX_PER_PASS = 20
# A pass slice. Long enough to finish a Kick row's 21.4 s wait plus its head,
# short enough that a resumed pass never holds the box for long.
PASS_BUDGET_SEC = 420.0

# The YouTube leg's own slice of a pass, taken FIRST (see the phase-0 block in
# `run_pass`). MEASURED 2026-11-11: with the leg last inside the same 420 s
# budget, a 314-row Twitch/Kick walk consumed the whole pass and the leg never
# executed once - 20 minutes after a boot, gaveta's NEWEST YouTube row
# (`019XnNTDFBM`) answered `ready:false head_mode:unknown` and the pass reported
# `youtube: null` at `cursor=288/314`. 150 s is ~8 rows at the measured 12-20 s
# a head capture, which is one rank of the rank-major plan; the walk keeps the
# other 270 s.
YOUTUBE_LEG_BUDGET_SEC = 150.0
TICK_SEC = 300.0
# Boot grace: the app is resolving its own startup wave for the first minute.
START_DELAY_SEC = 90.0
# How long a row that failed (dead VOD, 404, budget refusal) is left alone.
FAILED_COOLDOWN_SEC = 3600.0

# --- channel VOD-list refresh (the plan's INPUT, not its rows) ---------------
# The plan used to be built from whatever list the CLIENT last fetched, so an
# expired row (measured: 262 `TwitchVodUnavailable` captures, rows dated
# 2026-08-08) held a slot for an hour at a time and a channel whose list was
# never refetched on one platform (measured: `lubu` carried 170 Twitch rows and
# 0 Kick rows while the platform returned 10 Kick VODs in 2026 ms) could never
# plan that platform at all. The list is therefore refreshed from the platform.
#
# A list is "stale" 30 min after the last attempt, NOT the 6 h of the head
# clock. The two clocks answer different questions: the head budget asks "would
# a recapture rotate this file", the list asks "does this channel's newest 8
# still name the rows the grid shows". Measured 2026-11-10: with a 6 h TTL the
# stamped ages ran 2.1-5.5 h, and on `xqc` 5 of the 8 Kick rows the platform
# returned were NOT in the plan at all (the old list's 16 rows put a different
# 8 on top), so a click on a visible row paid the cold resolve. The plan can
# only be as fresh as its input, and a busy channel's top-8 rotates in hours.
LIST_REFRESH_AFTER_SEC = 1800.0
# Bounded per pass. The number is not a preference, it is the TTL arithmetic:
# the loop period is TICK_SEC (300 s) PLUS however much of PASS_BUDGET_SEC
# (420 s) the pass spends, so 720 s is the honest period, and covering 45 saved
# channels inside a 1800 s TTL needs `bound >= 45 * 720 / 1800 = 18`. Ten was
# measured short (25 channels per TTL) by the invariant below, which is why it
# now reads 20 (50 per TTL). Measured cost: one channel fetch ~2 s (10 Kick VODs
# in 2026 ms through /api/channel/videos) and a 20-call pass took 119 s on the
# real refresher (`lists=10/20 wrote=6`), i.e. the bound stays inside the pass
# budget. Oldest-list-first, so a channel never refreshed goes before one
# refreshed a minute ago.
LIST_REFRESH_MAX_PER_PASS = 20
# YOUTUBE LIST FETCHES PER CALL. MEASURED 2026-11-10 on a forced pass over 45
# channels: 15 YouTube channels x 2 tabs = 30 extracts inside one pass and the
# platform answered `YouTube rate limit budget still exhausted after waiting 4s`
# for most of them (20 of 103 fetches failed, 1 channel written, and the plan's
# overlap with the owner's contract FELL from 38 to 12 of 103 rows). The limiter
# is global and shared with the click path, so a list refresh must spend a small
# slice of it per pass and let the 30 min TTL carry the rest: the scan is
# oldest-first, so a deferred channel is simply first in line next tick.
YOUTUBE_LIST_REFRESH_MAX_PER_PASS = 4
# Rows asked from the platform: the plan wants PLAN_PER_PLATFORM per platform,
# and the extra headroom absorbs shorts/dedupe drops without a second fetch.
LIST_REFRESH_FETCH_LIMIT = PLAN_PER_PLATFORM * 2
# An IN-PROGRESS VOD — the row the channel is still recording — is what the
# playlist half of the freshness test cannot vouch for: `_store_playlist`
# stores a body without `#EXT-X-ENDLIST` only when the caller certified the row
# as a VOD (`allow_open=True`, which is how a COMPLETED Twitch VOD lands — the
# platform serves it in DVR shape), and `vod_head._playlist_servable` serves
# such a body for at most `_VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC`. A row captured
# while still recording therefore has a FINITE serve window instead of an
# infinite one; the branch at the end of the pass catches the rows whose
# playlist still did not land. Measured 2026-11-09: 4 of the 8 newest Twitch
# rows on one channel were such rows (`2923631744`, title == the channel's live
# title), and a click on one paid `session_resolved` 1328 ms / `canplay`
# 2161 ms. They get this cooldown instead of the dead map's hour, and they do
# NOT hold a slot among the planned 8.
IN_PROGRESS_COOLDOWN_SEC = 1800.0
# Retention each platform applies to its own VODs. Twitch: 60 d for partners,
# less for affiliates/non-partners. Kick: 90 d (its list is the authority, so
# this window is only used to DROP rows that are provably gone — never to add
# any). A row older than this is excluded from the plan instead of being retried
# every hour and marked dead.
PLATFORM_VOD_RETENTION_DAYS: Dict[str, float] = {"Twitch": 60.0, "Kick": 90.0}
# THE RETENTION WINDOW IS ABOUT RECORDED BROADCASTS, NOT ABOUT EVERY "VOD".
# Twitch's 60 d clock applies to `broadcastType=ARCHIVE` — a recorded stream,
# which the platform deletes. A `HIGHLIGHT` (a trimmed edit the broadcaster
# saved) and an `UPLOAD` (a file the broadcaster uploaded) are PERMANENT and
# answer playback years later. The row's `content_kind` says "vod" for all
# three, so the date test alone condemned rows the platform still serves.
#
# MEASURED 2026-11-16, the census's own top-8 population: 64 Twitch rows were
# excluded as `past_retention` and a direct `get_vod_playback_sync` on all 64
# answered **22 PLAYS** / 42 dead. The split is exactly the type: every one of
# the 22 playable rows is `broadcastType=HIGHLIGHT` (ages 141 d to 3 403 d —
# `astrallixs` 623332436 plays at 2 374 d), and every one of the 42 dead rows
# is `ARCHIVE` or answers `TwitchVodUnavailable` from the meta query. Those 22
# rows are inside the owner's top 8 and inside the top-8 contract the moment a
# viewer scrolls to them, and the plan refused to warm them.
#
# An ABSENT type is NOT an exemption: the list fetch used to drop the field, so
# an old saved row carries `None`, and guessing "permanent" for an unknown row
# would plan dead ARCHIVEs forever. Unknown keeps the retention refusal.
PERMANENT_TWITCH_BROADCAST_TYPES: frozenset = frozenset({"HIGHLIGHT", "UPLOAD"})
# The wait between captures yields to the owner rather than blocking on him.
IDLE_QUIET_SEC = 5.0
IDLE_WAIT_SEC = 60.0

# Claimant order for this pass (NOT the client's): Twitch before Kick.
_PLATFORM_ORDER: Tuple[str, ...] = ("Twitch", "Kick")
# THE LIST-REFRESH PLATFORMS: whose VOD LISTS this module keeps fresh. NOT the
# head plan's vocabulary — `build_plan` skips YouTube on purpose (`prog_head`
# owns that cache) — but the list refresh is a different question, and keeping
# YouTube out of it is what starved the leg. MEASURED 2026-11-10: a YouTube list
# was only ever written by the CLIENT, so `plan_youtube_rows` read a snapshot
# that could not hold a video published since the last client fetch. On
# `NecrosOW` the newest row (published 2026-11-10T05:00) was ABSENT from the
# saved list while `/api/channel/videos` served it — a row a viewer can click and
# the leg could never plan — and the plan overlapped the live newest-8 by only
# 38 of 103 rows. That is the whole of YouTube reading 43.7 % ready against
# Twitch's 89.1 % on the same 45 channels.
_LIST_PLATFORMS: Tuple[str, ...] = ("Twitch", "Kick", "YouTube")


def _list_platform(raw: Any) -> Optional[str]:
    """`_platform_name` plus YouTube — the LIST vocabulary, never the plan's.

    `_platform_name` answers None for YouTube deliberately (`build_plan` must not
    take it). The list refresh, the merge and the view note DO need the name, and
    using the plan's vocabulary for them silently dropped every YouTube list row.
    """
    name = _platform_name(raw)
    if name:
        return name
    return "YouTube" if str(raw or "").strip().lower() == "youtube" else None
# A CLIP IS NOT CHEAP ON CLICK, MEASURED 2026-11-15: a cold clip row took
# 3407 ms to playing media on the owner's own tab (create=88 ms, ready=3126 ms,
# media=193 ms) while the same clip warm answered in 15 ms. The earlier filter
# excluded clips on the assumption that they were "cheap or impossible", and the
# one row per channel that missed the head-warm paid the full window mux on the
# click -- the single FAIL arm in an otherwise green run of eleven.
#
# So clips are warmable. Shorts stay out (a Short is a whole video whose mux
# costs the same as its download), and `subscriber_only` stays out for the
# reason above. Same filter as the client's `isWarmablePlanRow`.
_WARMABLE_KINDS = frozenset({"vod", "stream", "video", "clip"})
# The height a warmed CLIP must be stored under, and it is not the VOD warm's
# 720: the click asks the preview route for 360 and `_get_resolved_stream_cached`
# is an EXACT key match (`twclip:<slug>:<height>`), so warming at 720 misses
# every click. 360 is the height `scripts/verify-live-preview-3s.mjs` posts and
# the one the owner's tab opens. Changing this without changing the click's
# default silently turns the warm into a no-op.
_CLIP_WARM_HEIGHT = 360

_STATE_NAME = "vod_warm_refresher.json"

# --- rows the owner OPENED ---------------------------------------------------
# A "recente" is a row the owner already clicked. It is warm BY DEFINITION: the
# click paid the resolve, so the only remaining cost is bytes on disk, and the
# disk half is what a later prune or a rotated top-8 can take away again.
# MEASURED 2026-11-26: the newest Kick VOD of a saved channel opened in
# 3 000 ms cold (resolve 109 ms, master 687 ms, media 625 ms, first segment
# 1 578 ms) while the same row with its head on disk answers create=30-110 ms /
# total 171-250 ms; and 680 of 831 heads a pass had captured were GONE from the
# tier hours later, so "opened" cannot be inferred from disk.
# The map is bounded on BOTH axes so it is a cache, not a leak: 24 h of memory
# and 96 keys (~7 KB of JSON). Beyond that the OLDEST entry leaves; the row is
# still warmable by rank, so nothing is lost that the plan did not already own.
OPENED_TTL_SEC = 24 * 3600.0
OPENED_MAX = 96

_thread: Optional[threading.Thread] = None
_resolve_phase = True
_stop: Optional[threading.Event] = None
_lifecycle_lock = threading.Lock()
_pass_lock = threading.Lock()
_last_pass: Dict[str, Any] = {}
_last_error: str = ""


# --- cross-platform identity (mirror of the client rule) ---------------------

def _started_ts(row: Dict[str, Any]) -> float:
    """Row timestamp in ms, or -inf when absent (missing dates sink)."""
    raw = str((row or {}).get("created_at") or "").strip()
    if not raw:
        return float("-inf")
    try:
        from datetime import datetime

        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000.0
    except Exception:  # noqa: BLE001 - unparseable date sinks, never raises
        return float("-inf")


def _platform_name(raw: Any) -> Optional[str]:
    """'twitch'/'Twitch'/'KICK' -> the label used across the preview layer."""
    text = str(raw or "").strip().lower()
    if text == "twitch":
        return "Twitch"
    if text == "kick":
        return "Kick"
    return None


def _is_warmable_row(row: Dict[str, Any]) -> bool:
    if not str((row or {}).get("url") or "").strip():
        return False
    if str((row or {}).get("availability") or "") == "subscriber_only":
        return False
    kind = str((row or {}).get("content_kind") or "vod").strip().lower()
    return kind in _WARMABLE_KINDS


# --- refreshing a channel's VOD list (network; runs BEFORE planning) ---------

_SLUG_FIELD: Dict[str, str] = {
    "Kick": "kickSlug",
    "Twitch": "twitchSlug",
    "YouTube": "youtubeSlug",
}


def _platform_slug(chan: Dict[str, Any], platform: str) -> str:
    """The slug this channel is known by on `platform`, or "" when unknown.

    Explicit field first (`kickSlug` / `twitchSlug`), then the other platform's
    slug — the same fallback `routers/channels.py::channel_videos` applies to
    every platform (`kick_ch = kick_slug or default_slug`). This is what lets a
    channel saved only by its Twitch login (`lubu`) still discover its Kick
    list, which the measured state had 0 rows for while the platform returned 10.
    """
    explicit = str(chan.get(_SLUG_FIELD.get(platform, "twitchSlug")) or "").strip()
    if explicit:
        return explicit
    if platform == "YouTube":
        # No cross-platform fallback: an @handle never equals a login, and
        # guessing one fetches somebody else's channel.
        return ""
    return str(chan.get("twitchSlug" if platform == "Kick" else "kickSlug") or "").strip()


def _fetch_vod_list(platform: str, slug: str, limit: int) -> Optional[List[dict]]:
    """One platform VOD list, through the SAME service function the channel
    route uses (`routers/channels.py::channel_videos` -> `list_channel_videos_sync`).

    Returns the client-shaped rows, or None when the FETCH failed — an empty
    list means the platform answered and had nothing, which is a different
    fact and must never overwrite a good list with nothing.
    """
    try:
        if platform == "YouTube":
            from services.youtube_service import list_channel_videos_sync as yt_list

            ref = f"https://www.youtube.com/@{slug.lstrip('@')}"
            # BOTH TABS, exactly as `routers/channels.py::channel_videos` does it:
            # the /videos flat playlist never lists a recorded broadcast, so a
            # streamer's channel is mostly on /streams. MEASURED 2026-11-10: the
            # videos-only fetch replaced a client-written list with one that could
            # not see the streams, and the plan's overlap with the live newest-8
            # went 38 -> 28 of 103 rows. A streams-tab failure degrades to the
            # /videos list alone (the route's own contract), never to nothing.
            # `enrich=True` IS PART OF THE CONTRACT, not a nicety: the flat tab
            # returns no upload date at all, and the date is the ONLY ranking
            # that agrees with the grid. MEASURED 2026-11-10 on `gaveta`: the
            # leg's top 8 and the grid's top 8 shared ZERO ids — the merge below
            # put every /streams row first (8 old broadcasts) while the route,
            # which enriches and sorts by date, showed the 8 newest videos.
            vids = yt_list(ref, limit, playlist="videos", enrich=True, source="background")
            streams: list = []
            # The streams extract is the expensive half and it shares the platform's
            # GLOBAL list limiter, so it is only spent after the videos tab answered:
            # a rate-limited first extract means the second is a wasted refusal.
            try:
                streams = yt_list(
                    ref, limit, playlist="streams", enrich=True, source="background"
                )
            except Exception as exc:  # noqa: BLE001 - best effort, like the route
                logger.debug("YouTube streams tab failed for %s: %s", slug, exc)
            # THE ROUTE'S OWN MERGE AND ITS OWN RANK, imported rather than
            # re-implemented: two merges is how the plan and the grid drifted
            # apart in the first place (the local one seeded with /streams, the
            # route's seeds by id and then sorts by date).
            from services.youtube_service import merge_youtube_playlists, rank_youtube_rows

            merged = rank_youtube_rows(merge_youtube_playlists(vids, streams))
            # `_list_order` is then the ROW'S RANK IN THAT ORDER — 1 = newest,
            # which is what every consumer of the key documents.
            return [{
                "id": v["id"],
                "platform": "YouTube",
                "title": v.get("title") or "Untitled",
                "duration": v.get("duration"),
                "duration_string": v.get("duration_string"),
                "created_at": v.get("created_at"),
                "views": v.get("views"),
                "thumbnail_url": v.get("thumbnail_url"),
                "url": v.get("url") or f"https://www.youtube.com/watch?v={v['id']}",
                "channel": v.get("channel") or slug,
                "content_kind": v.get("content_kind") or "video",
                "availability": v.get("availability"),
                "_list_order": index,
            } for index, v in enumerate(merged, start=1)]
        if platform == "Kick":
            from services.kick_api_service import list_channel_videos_sync

            vids = list_channel_videos_sync(
                f"https://kick.com/{slug}/videos", limit, origin="background"
            )
            return [{
                "id": v["id"],
                "platform": "Kick",
                "title": v.get("title") or "Untitled",
                "duration": v.get("duration"),
                "duration_string": v.get("duration_string"),
                "created_at": v.get("created_at"),
                "views": v.get("views"),
                "thumbnail_url": v.get("thumbnail"),
                "url": v.get("url") or f"https://kick.com/{slug}/videos/{v['id']}",
                "channel": v.get("channel") or slug,
                "content_kind": "vod",
            } for v in vids]
        from services.twitch_gql_service import list_channel_videos_sync as twitch_list

        vids = twitch_list(slug, limit, source="background")
        return [{
            "id": v["id"],
            "platform": "Twitch",
            "title": v.get("title") or "Untitled",
            "duration": v.get("duration"),
            "duration_string": v.get("duration_string"),
            "created_at": v.get("created_at"),
            "views": v.get("views"),
            "thumbnail_url": v.get("thumbnail_url"),
            "url": v.get("url") or f"https://www.twitch.tv/videos/{v['id']}",
            "channel": v.get("channel") or slug,
            "content_kind": "vod",
            # ARCHIVE | HIGHLIGHT | UPLOAD, straight from GQL — the same field
            # `routers/channels.py` projects into its rows. DROPPING IT here is
            # what made `_past_retention` condemn a permanent highlight as an
            # expired broadcast: the refreshed list is the list `build_plan`
            # reads, so without this key the planner cannot tell the two apart
            # and keeps the retention refusal for a row Twitch still serves.
            "broadcast_type": v.get("broadcast_type"),
        } for v in vids]
    except Exception as exc:  # noqa: BLE001 - a list refresh must never raise
        logger.info(
            "vod warm refresh: %s list fetch failed for %s: %s", platform, slug, exc
        )
        return None


def _fetch_clip_list(platform: str, slug: str, limit: int) -> List[dict]:
    """The channel's newest clips, shaped like a plan row.

    THE OWNER'S OWN NUMBER: the top 8 of each channel per platform must be warm,
    and a clip is a row the grid shows and a click can land on. It was never in
    the plan at all -- `_fetch_vod_list` lists VODs only -- so every clip on the
    box was cold on the click. Measured 2026-11-15: the one clip that missed the
    head warm was the single FAIL arm of an eleven-arm run (3 435 ms), and the
    same clip answered create=13 ms / ready=3 ms once its resolve was cached.

    Best effort, like the VOD list: a clips fetch that fails returns `[]` and the
    pass still warms the VODs. It never raises.
    """
    if limit <= 0:
        return []
    try:
        if platform == "Kick":
            from services.kick_api_service import list_channel_clips_sync

            clips = list_channel_clips_sync(
                f"https://kick.com/{slug}/clips", limit, origin="background"
            )
        elif platform == "Twitch":
            from services.twitch_gql_service import list_channel_clips_sync

            # `source="auto"`: this IS background work (a warm pass), and it is
            # the one place the governor's pacing belongs. The pool tag is a
            # closed `auto`/`user` allowlist, so "background" would be silently
            # coerced to `auto` anyway — naming the real value keeps the
            # contract readable instead of relying on the coercion.
            clips = list_channel_clips_sync(slug, limit, source="auto")
        else:
            # YouTube has no clip concept; a Short is a video row and is
            # deliberately NOT warmable (its mux costs its download).
            return []
    except Exception as exc:  # noqa: BLE001 - a clip list must never break a pass
        logger.debug("vod warm refresh: %s clips failed for %s: %s", platform, slug, exc)
        return []
    out: List[dict] = []
    for v in clips or []:
        url = str(v.get("url") or "").strip()
        if not url:
            continue
        out.append({
            "id": v.get("id") or url.rsplit("/", 1)[-1],
            "platform": platform,
            "title": v.get("title") or "Untitled",
            "duration": v.get("duration"),
            "duration_string": v.get("duration_string"),
            "created_at": v.get("created_at"),
            "views": v.get("views"),
            "thumbnail_url": v.get("thumbnail") or v.get("thumbnail_url"),
            "url": url,
            "channel": v.get("channel") or slug,
            "content_kind": "clip",
        })
    return out


def _settings_saved_channels() -> List[dict]:
    from deps import settings_mgr

    return list(getattr(settings_mgr.get(), "saved_channels", None) or [])


def _persist_saved_channels(channels: List[dict]) -> None:
    """Write the refreshed lists back so the UI plans from them too.

    Same write the settings route performs: a `get()` snapshot, one field
    replaced, `save()` (CAS merge) — so a concurrent settings edit is not
    clobbered and `saved_channels` stays whole-object last-writer-wins.
    """
    from deps import settings_mgr

    current = settings_mgr.get()
    updated = current.model_copy(update={"saved_channels": channels})
    updated._vodrip_base = current.model_copy(deep=True)
    settings_mgr.save(updated)


_NOTE_LOCK = threading.Lock()
_NOTE_INFLIGHT: set = set()


def note_channel_view(
    platform: str, slug: str, rows: Sequence[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Feed a channel VIEW's own rows into the plan's input list. Never raises.

    The grid shows what the platform answered seconds ago; the refresher's list
    is only as fresh as `LIST_REFRESH_AFTER_SEC`. With a 6 h TTL and a busy
    channel's top-8 rotating hourly (measured 2026-11-10: on `xqc`, 5 of the 8
    Kick rows the platform returned were absent from the plan) a row could be
    VISIBLE in the UI and unplannable at the same moment, so the click on it paid
    the cold resolve. `/api/channel/videos` already holds the freshest list that
    exists — it may as well be the list the plan reads.

    One attempt per (platform, slug) at a time: a burst of channel opens must not
    queue settings writes behind each other. Returns the refresh summary, or None
    when the channel is not a saved one (the plan only plans saved channels).
    """
    plat = "Kick" if str(platform).lower() == "kick" else (
        "Twitch" if str(platform).lower() == "twitch" else "YouTube"
    )
    want = str(slug or "").strip().lower()
    if not want or not rows:
        return None
    key = f"{plat}|{want}"
    with _NOTE_LOCK:
        if key in _NOTE_INFLIGHT:
            return None
        _NOTE_INFLIGHT.add(key)
    try:
        saved = _settings_saved_channels()
        target = [
            ch for ch in saved
            if _platform_slug(ch, plat).strip().lower() == want
        ]
        if not target:
            return None

        def persist(patched: List[dict]) -> None:
            # Re-read before merging: the pass may have written another channel
            # while this route was answering, and `patched` carries ONE channel.
            fresh = _settings_saved_channels()
            by_id = {str(c.get("id") or c.get("displayName") or ""): c for c in patched}
            _persist_saved_channels([
                by_id.get(str(c.get("id") or c.get("displayName") or ""), c) for c in fresh
            ])

        # THE VIEW'S OWN ORDER IS THE PLATFORM'S ORDER. The route projects rows to
        # its client schema, which drops private keys, so a YouTube row learned here
        # arrives without `_list_order` — and the plan would then rank it by
        # `created_at`, which is absent on a fresh upload (measured 2026-11-10: 7 of
        # 8 live rows undated on `NecrosOW`). Stamping the page position keeps the
        # grid's order usable by the plan (1 = newest, the same meaning the list
        # fetch assigns).
        seen = []
        for _index, _row in enumerate(rows, start=1):
            if isinstance(_row, dict) and _row.get("_list_order") is None:
                _row = {**_row, "_list_order": _index}
            seen.append(_row)
        # The page is a PARTIAL list (one page, and only this platform's share of
        # a merged page), while `refresh_channel_lists` replaces a platform's
        # rows with what the fetch returned. Union, don't replace: a view must
        # add rows to the plan's input, never truncate a good list to one page.
        have = [
            row for row in (target[0].get("vodVideos") or [])
            if _list_platform((row or {}).get("platform")) == plat
        ]
        by_url = {str((r or {}).get("url") or ""): r for r in seen}
        for row in have:
            by_url.setdefault(str((row or {}).get("url") or ""), row)
        seen = [r for u, r in by_url.items() if u]
        summary = refresh_channel_lists(
            target,
            # ONLY this platform: the fetch answers None for the others, and a
            # None is recorded as a FAILED attempt — which would stamp the other
            # platform as freshly checked and skip its real refresh for 30 min.
            only_platforms=(plat,),
            fetch=lambda p, s, limit: list(seen) if p == plat else None,
            # A VIEW NOTE MUST NOT FETCH CLIPS. The caller just handed us the
            # platform's rows for this page; asking the platform again would
            # double the request cost of opening a channel AND burn the rate
            # budget that the click's own resolve needs. The note's contract is
            # "write what the view already saw", so the clip seam answers None
            # for the note's platform: the note adds no rows it did not receive.
            clip_fetch=lambda p, s, limit: None,
            persist=persist,
            max_channels=1,
            force=True,
        )
        if summary.get("wrote_channels"):
            logger.info(
                "vod warm refresh: list from the VIEW %s %s -> %d rows written",
                plat, want, len(seen),
            )
        return summary
    except Exception:  # noqa: BLE001 - a view note must never fail a channel load
        logger.debug("vod warm refresh: view note failed for %s/%s", plat, want, exc_info=True)
        return None
    finally:
        with _NOTE_LOCK:
            _NOTE_INFLIGHT.discard(key)


def _merge_order_key(row: Dict[str, Any]) -> tuple:
    """Stored order: grouped by platform, newest first INSIDE each block.

    Groups are what matters — every reader filters by platform — and grouping is
    also what stops one platform's ranking from reordering another's. YouTube is
    ranked by the platform's OWN order (`_list_order`, 1 = newest) rather than by
    `created_at`, because its dates are frequently absent (measured 2026-11-10: 7
    of 8 live rows undated on `NecrosOW`) and an undated row sinks to the bottom,
    i.e. it is stored and still unplannable.
    """
    plat = _list_platform((row or {}).get("platform")) or ""
    if plat == "YouTube":
        try:
            order = float((row or {}).get("_list_order"))
        except (TypeError, ValueError):
            order = float("inf")
        return (plat, order, -_started_ts(row))
    return (plat, 0.0, -_started_ts(row))


def _list_signature(rows: Sequence[dict]) -> tuple:
    """Identity of a `vodVideos` list, for "did the platform tell us anything new".

    Measured: the owner's settings file is 4.81 MB, so a save is not free and
    this pass would otherwise rewrite it on EVERY tick (45 channels cycling
    through a 6 h staleness window means a patch is almost always pending, i.e.
    ~1.4 GB/day of churn for nothing). A channel whose platform answer matches
    the rows already saved is NOT rewritten — the attempt is still stamped, so
    the staleness clock still moves.
    """
    return tuple(
        (
            str((r or {}).get("platform") or ""),
            str((r or {}).get("url") or ""),
            str((r or {}).get("created_at") or ""),
        )
        for r in rows or []
    )


def refresh_channel_lists(
    saved_channels: Optional[Sequence[dict]] = None,
    *,
    fetch: Optional[Callable[[str, str, int], Optional[List[dict]]]] = None,
    clip_fetch: Optional[Callable[[str, str, int], Optional[List[dict]]]] = None,
    persist: Optional[Callable[[List[dict]], None]] = None,
    max_channels: int = LIST_REFRESH_MAX_PER_PASS,
    force: bool = False,
    only_platforms: Optional[Sequence[str]] = None,
    now: Optional[float] = None,
    stop: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Refresh stale channel VOD lists from the platforms. Never raises.

    Bounded to `max_channels` CHANNELS per call (oldest-list-first, so the
    cursor is implicit in the state file and resumable across ticks). Rows for a
    platform are written back only when that platform ANSWERED with at least one
    row: a failed fetch (None) leaves `vodVideos` untouched for that platform,
    and every attempt — success or not — stamps `lists[<channel>|<Platform>]` so
    a channel that keeps failing is retried once per `LIST_REFRESH_AFTER_SEC`
    instead of eating the bound on every tick.

    `saved_channels` injected => the caller owns persistence (no settings
    write) unless `persist` is given; production calls with no arguments.

    `only_platforms` restricts the STALE SCAN to those platforms. The channel-VIEW
    note needs it: it has one platform's rows and answers `None` for the others,
    and a `None` answer is documented as "the fetch failed" — it stamps
    `lists[<channel>|<Platform>]` for a platform nobody asked, which then makes
    the periodic pass skip that platform as FRESH for a whole
    `LIST_REFRESH_AFTER_SEC` while its list was never replaced. Measured by
    review 2026-11-10 (finding 4).
    """
    now = time.time() if now is None else float(now)
    if force:
        # A FORCED pass repairs EVERY list. The bound exists to keep a PERIODIC
        # tick inside its 420 s budget; an operator who asks for a repair is
        # asking for all of it. Measured 2026-11-10: `?force=1` answered
        # `list_bound=20` and left the other 25 channels untouched, so reaching
        # channel 41 took three fires — the opposite of what "force" promises.
        max_channels = 10**6
    fetch = fetch or _fetch_vod_list
    if saved_channels is None:
        saved: List[dict] = _settings_saved_channels()
        default_persist: Optional[Callable[[List[dict]], None]] = _persist_saved_channels
    else:
        saved = [ch for ch in saved_channels if isinstance(ch, dict)]
        default_persist = None
    write_back = persist if persist is not None else default_persist

    attempts = dict((load_state().get("lists") or {}))
    summary: Dict[str, Any] = {
        "channels": 0,
        "fetch_calls": 0,
        "refreshed": [],
        "failed": [],
        "empty": [],
        "skipped_fresh": 0,
        "skipped_bound": 0,
        "no_slug": 0,
        "wrote_channels": 0,
        "unchanged_channels": 0,
        "deferred": [],
        "persisted": False,
    }

    pending: List[Tuple[float, str, Dict[str, Any], List[Tuple[str, str]]]] = []
    for chan in saved:
        cid = str(chan.get("id") or chan.get("displayName") or "").strip()
        if not cid:
            continue
        stale: List[Tuple[str, str]] = []
        for plat in _LIST_PLATFORMS:
            if only_platforms is not None and plat not in only_platforms:
                continue
            slug = _platform_slug(chan, plat)
            if not slug:
                summary["no_slug"] += 1
                continue
            last = float(attempts.get(f"{cid}|{plat}") or 0.0)
            if not force and last and now - last < LIST_REFRESH_AFTER_SEC:
                summary["skipped_fresh"] += 1
                continue
            stale.append((plat, slug))
        if stale:
            oldest = min(float(attempts.get(f"{cid}|{p}") or 0.0) for p, _ in stale)
            pending.append((oldest, cid, chan, stale))

    # A YouTube list costs TWO extracts (videos + streams, see `_fetch_vod_list`)
    # and the platform's list limiter is global, so the platform gets its own
    # per-call ceiling here rather than the channel bound above.
    #
    # OLDEST FIRST, AND *THEN* SPEND THE CEILING. The budget used to be spent in
    # SETTINGS order (the scan above walks `saved` as the file holds it) and the
    # pending list was sorted afterwards, so the four slots went to whichever
    # channels sat first in the file while the channels actually starving were
    # never fetched — and never named. `seeelbr`'s list was 2 days old with an
    # attempt stamp 6 min old: the stamp says "checked", the list says otherwise.
    # With the sort first, a channel the ceiling defers keeps its OLD stamp (a
    # deferral is not an attempt, so nothing is stamped for it), which is exactly
    # what puts it at the front of the next tick.
    pending.sort(key=lambda item: item[0])
    youtube_left = YOUTUBE_LIST_REFRESH_MAX_PER_PASS
    deferred: List[str] = []
    groomed: List[Tuple[float, str, Dict[str, Any], List[Tuple[str, str]]]] = []
    for item in pending:
        stale = []
        for plat, slug in item[3]:
            if plat == "YouTube":
                if youtube_left <= 0:
                    # NAMED, not merely counted: the pass reports which channel
                    # platforms the ceiling pushed to the next tick.
                    summary["skipped_bound"] += 1
                    deferred.append(f"{item[1]}|{plat}")
                    continue
                youtube_left -= 1
            stale.append((plat, slug))
        if stale:
            groomed.append((item[0], item[1], item[2], stale))
    pending = groomed

    bound = max(0, int(max_channels))
    # ADDITIVE: the YouTube ceiling above may already have deferred platforms,
    # and an assignment here would erase that count (measured: the budget arm
    # read skipped_bound=0 while 6 channels had been deferred).
    summary["skipped_bound"] += max(0, len(pending) - bound)
    deferred.extend(
        f"{cid}|{plat}" for _o, cid, _c, stale in pending[bound:] for plat, _s in stale
    )
    summary["deferred"] = deferred
    pending = pending[:bound]

    patched: Dict[str, dict] = {}
    for _oldest, cid, chan, stale in pending:
        if stop is not None and stop.is_set():
            break
        summary["channels"] += 1
        freshened: Dict[str, List[dict]] = {}
        for plat, slug in stale:
            summary["fetch_calls"] += 1
            rows = fetch(plat, slug, LIST_REFRESH_FETCH_LIMIT)
            attempts[f"{cid}|{plat}"] = now
            if rows:
                # CLIPS TRAVEL WITH THE LIST so the plan can see them (see
                # `_fetch_clip_list`): the grid shows them and a click can land
                # on them, and `build_plan` only ever walks `vodVideos`. Merged
                # here rather than in `build_plan` so the UI's own warm scope
                # sees them too — one list, one truth. Best effort: a clips
                # fetch that fails leaves the VOD rows exactly as they were.
                get_clips = clip_fetch or _fetch_clip_list
                freshened[plat] = list(rows) + list(
                    get_clips(plat, slug, CLIP_WARM_PER_CHANNEL) or []
                )
                summary["refreshed"].append(f"{cid}|{plat}")
            elif rows is None:
                summary["failed"].append(f"{cid}|{plat}")
            else:
                # The platform ANSWERED with nothing — not a fetch failure, and
                # still not a reason to delete rows the client already has.
                summary["empty"].append(f"{cid}|{plat}")
        if not freshened:
            # Nothing was written for this channel: `vodVideos` stays exactly as
            # the client left it and no row is marked dead.
            continue
        existing = list(chan.get("vodVideos") or [])
        merged = [
            row for row in existing
            if _list_platform((row or {}).get("platform")) not in freshened
        ]
        for plat in _LIST_PLATFORMS:
            fresh = freshened.get(plat) or []
            merged.extend(fresh)
            if plat != "YouTube" or not fresh:
                continue
            # A YOUTUBE ANSWER ADDS, IT DOES NOT REPLACE. A partial answer (one
            # extract, a 50-row window, a tab that answered and one that refused)
            # must not delete rows the plan already holds: measured 2026-11-10 on
            # a rate-limited forced pass, the replace semantics cost the plan 26 of
            # its 38 contract rows. YouTube never removes a video from its tabs
            # inside the platform's window, so the union is the honest shape; the
            # carried rows are ranked AFTER the fresh answer (the fresh answer is
            # the platform's own newest-first order and owns `_list_order` 1..N).
            have = {str(r.get("url") or "") for r in fresh}
            offset = len(fresh)
            for row in existing:
                if _list_platform((row or {}).get("platform")) != "YouTube":
                    continue
                url = str((row or {}).get("url") or "")
                if not url or url in have:
                    continue
                have.add(url)
                carried = dict(row)
                offset += 1
                carried["_list_order"] = offset
                merged.append(carried)
        if _list_signature(merged) == _list_signature(chan.get("vodVideos") or []):
            # The platform answered with exactly the rows already saved: the
            # attempt stamp above is all this tick needed (see _list_signature).
            summary["unchanged_channels"] += 1
            continue
        new_chan = dict(chan)
        new_chan["vodVideos"] = merged
        # A DISCOVERED PLATFORM MUST BECOME REACHABLE. The stale scan finds a
        # platform through `_platform_slug`'s cross-platform fallback, so a
        # channel saved only by its Twitch login gets Kick rows written into
        # `vodVideos` — and the panel renders rows by the channel's OWN slugs
        # (`App.tsx:1136`: `channelHasKick = Boolean(kickSlug.trim())`), so those
        # rows were unreachable dead data while the warm plan spent its budget on
        # them. Measured 2026-11-10 on `xqc`: 16 Kick rows saved, `kickSlug: ''`,
        # `/api/channel/videos` serving Kick, and the panel rendering Twitch only.
        # Writing the slug the platform actually answered for makes the
        # discovery consequential: the rows become clickable and the arms
        # measurable. Only when the field is EMPTY — an explicit slug is the
        # owner's declaration and is never overwritten.
        for _plat, _slug in stale:
            _key = "kickSlug" if _plat == "Kick" else "twitchSlug"
            if _plat in freshened and not str(new_chan.get(_key) or "").strip() and _slug.strip():
                new_chan[_key] = _slug.strip()
        patched[cid] = new_chan
        summary["wrote_channels"] += 1

    if patched and write_back is not None:
        out: List[dict] = []
        for chan in saved:
            cid = str(chan.get("id") or chan.get("displayName") or "").strip()
            out.append(patched.get(cid, chan))
        try:
            write_back(out)
            summary["persisted"] = True
        except Exception:  # noqa: BLE001 - a settings write must not fail the pass
            logger.info("vod warm refresh: list persist failed", exc_info=True)

    _save_state({"lists": attempts, "updated": now})
    return summary


# --- the YouTube plan's INPUT: the page the grid serves (local; zero network) -
#
# WHY THIS EXISTS. `plan_youtube_rows` ranks `saved_channels[*].vodVideos` by
# `_list_order`, the rank the lister wrote the last time THAT channel's list was
# fetched. The grid, the click and the Warm-8 contract read
# `GET /api/channel/videos`, whose page is drawn from a DIFFERENT universe: the
# channel's rows in the ARCHIVE INDEX, filtered to the route's 14-day window and
# ranked by date. Measured 2026-11-10 side by side (`runs/TC-20261110-
# warm-plan-freshness.md` §17.3): the plan overlapped the route's page-1 by 3 of
# 8 rows on BOTH `seeelbr` (saved list 2 days old; its YouTube tab answering
# HTTP 404, so the list refresh had written nothing) and `gaveta` (saved list
# 2 h old, 261 rows, every undated row ranked below 8 dated ones the 14-day
# window had already excluded). Those unplanned rows are the rows a viewer
# clicks, so they were never warmed: 6 of the 7 REAL MISSES the fleet gate named
# were exactly those.
#
# THE SPLIT IS THE POINT: reading the index and writing settings is I/O and lives
# here; `plan_youtube_rows` stays the pure decision. This block also spends NO
# YouTube list budget — the index is local — so the 4-extract ceiling (which is
# correct: a forced pass over 45 channels burned the shared limiter and the
# overlap FELL from 38 to 12 of 103) is untouched.
#
# The page's two steps are the ROUTE'S OWN, imported rather than re-implemented:
# `utils.filter_videos_recent_or_all_by_platform` and
# `services.youtube_service.rank_youtube_rows` (whose key copies the route's
# `_sort_key`). Applying them to the index reproduced the route's page-1 exactly,
# 8 of 8 on both measured channels.

def _index_youtube_row(row: Dict[str, Any], channel: str) -> Dict[str, Any]:
    """An archive-index row in the `vodVideos` shape the plan reads."""
    vid = str((row or {}).get("video_id") or "")
    return {
        "id": vid,
        "platform": "YouTube",
        "title": (row or {}).get("original_title") or (row or {}).get("title") or "Untitled",
        "duration": (row or {}).get("duration_sec"),
        "duration_string": (row or {}).get("duration_string"),
        "created_at": (row or {}).get("started_at"),
        "views": (row or {}).get("views"),
        "thumbnail_url": (row or {}).get("thumbnail_url"),
        "url": f"https://www.youtube.com/watch?v={vid}",
        "channel": (row or {}).get("channel") or channel,
        "content_kind": (row or {}).get("kind") or "vod",
    }


def youtube_plan_input(
    index_rows: Sequence[dict],
    saved_rows: Sequence[dict] = (),
    *,
    days: int = 0,
    limit: int = 0,
) -> List[dict]:
    """PURE: the rows the grid's page is drawn from, ranked the way it ranks them.

    Union by url of the index rows (the route's store) and the rows already
    saved for this channel (the leg's own fetch, and whatever the client wrote):
    the answer ADDS — a partial answer must never delete a row the other source
    holds. Per url the DATED row wins, because a date is what the rank needs and
    a client row can lose it (measured 2026-11-10: 7 of 8 live rows undated on
    `NecrosOW` while the index held their date).

    `days` defaults to the route's page window (`deps.CHANNEL_DAYS_DEFAULT`);
    `limit` defaults to `LIST_REFRESH_FETCH_LIMIT` (the page plus headroom).
    """
    if days <= 0:
        from deps import CHANNEL_DAYS_DEFAULT

        days = CHANNEL_DAYS_DEFAULT
    if limit <= 0:
        limit = LIST_REFRESH_FETCH_LIMIT
    from services.youtube_service import rank_youtube_rows
    from utils import filter_videos_recent_or_all_by_platform

    merged: Dict[str, dict] = {}
    for row in saved_rows or []:
        if _list_platform((row or {}).get("platform")) != "YouTube":
            continue
        url = str((row or {}).get("url") or "")
        if url:
            merged[url] = dict(row)
    for row in index_rows or []:
        norm = _index_youtube_row(row, str((row or {}).get("channel") or ""))
        have = merged.get(norm["url"])
        if have is None or not str(have.get("created_at") or "").strip():
            merged[norm["url"]] = norm
    kept, _effective = filter_videos_recent_or_all_by_platform(
        list(merged.values()), int(days)
    )
    return [
        {**row, "_list_order": order}
        for order, row in enumerate(rank_youtube_rows(kept)[: max(0, int(limit))], start=1)
    ]


def _youtube_index_groups() -> Dict[str, List[dict]]:
    """Every YouTube row in the archive index, grouped by its STORED channel key.

    ONE read per pass, not one per channel: the table carries no
    `(platform, channel)` index, and a cold per-channel scan measured 18.6 s on
    this box (waiting behind the serving API's writes) where the whole
    platform's rows read in 2.0 s. Keys are compared lowercased because the same
    channel is stored under several — `NecrosOW` (1049 rows) and `necrosow`
    (254), `Mandiocaa` (677) and `mandiocaa` (55) — from calls that passed
    different slug fields to the route.
    """
    from services.archive_db import list_videos

    groups: Dict[str, List[dict]] = {}
    for row in list_videos(platform="youtube"):
        key = str((row or {}).get("channel") or "").strip().lower()
        if key:
            groups.setdefault(key, []).append(row)
    return groups


def _channel_index_keys(chan: Dict[str, Any]) -> List[str]:
    """The stored channel keys this saved channel's YouTube rows live under.

    The route persists rows under `channel = kick_ch or twitch_ch or youtube_ch`
    (routers/channels.py::channel_videos), where the Kick/Twitch slugs are
    lowercased and the YouTube handle is not — so one channel owns rows under all
    three. Case variants are collapsed to lowercase, matching the groups above.
    """
    keys: List[str] = []
    for field in ("youtubeSlug", "kickSlug", "twitchSlug"):
        key = str(chan.get(field) or "").strip().lower()
        if key and key not in keys:
            keys.append(key)
    return keys


def refresh_youtube_plan_inputs(
    saved_channels: Optional[Sequence[dict]] = None,
    *,
    index_rows: Optional[Callable[[Dict[str, Any]], Sequence[dict]]] = None,
    persist: Optional[Callable[[List[dict]], None]] = None,
    days: int = 0,
    limit: int = 0,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Rewrite each YouTube channel's plan input from the route's own universe.

    Local only (no platform request), so it runs EVERY pass over EVERY saved
    channel that carries a YouTube slug — the bounded network refresh above keeps
    growing the source, this makes the plan read it. Never raises.

    `saved_channels` injected => the caller owns persistence (tests); production
    calls with no arguments and writes settings through `_persist_saved_channels`.
    `index_rows` is the injected reader (tests), defaulting to the archive index.
    """
    if saved_channels is None:
        saved: List[dict] = _settings_saved_channels()
        write_back: Optional[Callable[[List[dict]], None]] = (
            persist if persist is not None else _persist_saved_channels
        )
    else:
        saved = [ch for ch in saved_channels if isinstance(ch, dict)]
        write_back = persist
    groups: Dict[str, List[dict]] = {}
    loaded = False

    def _rows_for(chan: Dict[str, Any]) -> List[dict]:
        nonlocal loaded
        if index_rows is not None:
            return list(index_rows(chan) or ())
        if not loaded:
            # ONE scan per pass even when the index answers nothing: an empty
            # grouping must not re-read the table for every channel.
            groups.update(_youtube_index_groups())
            loaded = True
        out: Dict[str, dict] = {}
        for key in _channel_index_keys(chan):
            for row in groups.get(key) or ():
                out.setdefault(str((row or {}).get("video_id") or ""), row)
        return list(out.values())

    summary: Dict[str, Any] = {
        "channels": 0,
        "written": [],
        "unchanged": 0,
        "rows": 0,
        "persisted": False,
    }
    out: List[dict] = []
    for chan in saved:
        slug = _platform_slug(chan, "YouTube")
        if not slug:
            out.append(chan)
            continue
        summary["channels"] += 1
        saved_rows = list(chan.get("vodVideos") or [])
        block = youtube_plan_input(_rows_for(chan), saved_rows, days=days, limit=limit)
        if not block:
            # The index and the saved rows both answered nothing: leave the
            # channel exactly as it is rather than delete a list into emptiness.
            out.append(chan)
            continue
        merged = [
            row for row in saved_rows
            if _list_platform((row or {}).get("platform")) != "YouTube"
        ] + block
        cid = str(chan.get("id") or chan.get("displayName") or "").strip()
        if _list_signature(merged) == _list_signature(saved_rows):
            summary["unchanged"] += 1
            out.append(chan)
            continue
        new_chan = dict(chan)
        new_chan["vodVideos"] = merged
        out.append(new_chan)
        summary["written"].append(cid)
        summary["rows"] += len(block)
    if summary["written"] and write_back is not None:
        try:
            write_back(out)
            summary["persisted"] = True
        except Exception:  # noqa: BLE001 - a settings write must not fail the pass
            logger.info("vod warm refresh: youtube plan-input persist failed", exc_info=True)
    return summary


# --- the plan (zero network) -------------------------------------------------

def _past_retention(row: Dict[str, Any], platform: str, now_s: float) -> bool:
    """True when the platform itself no longer serves this row.

    Pure, no network: a Twitch VOD older than 60 d (or a Kick VOD older than
    90 d) cannot be played, so planning it burns a slot on a row that will be
    marked dead for the next `FAILED_COOLDOWN_SEC` and is retried every hour
    forever. An UNDATED row is never pruned (the platform answered it; the date
    is what is missing, not the row).

    A PERMANENT TWITCH TYPE IS NOT SUBJECT TO THE CLOCK. Twitch's retention
    window deletes recorded broadcasts (`broadcastType=ARCHIVE`); a HIGHLIGHT or
    an UPLOAD is kept until the broadcaster removes it. MEASURED 2026-11-16 on
    this box: of the 64 top-8 Twitch rows the date test excluded, the 22 that
    `get_vod_playback_sync` still resolves are ALL `HIGHLIGHT`, and the 42 that
    answer `TwitchVodUnavailable` are all `ARCHIVE`. See
    `PERMANENT_TWITCH_BROADCAST_TYPES` for why an ABSENT type is not exempt.
    """
    days = PLATFORM_VOD_RETENTION_DAYS.get(platform)
    if not days:
        return False
    if platform == "Twitch":
        btype = str((row or {}).get("broadcast_type") or "").strip().upper()
        if btype in PERMANENT_TWITCH_BROADCAST_TYPES:
            return False
    started_ms = _started_ts(row)
    if started_ms == float("-inf"):
        return False
    return (now_s - started_ms / 1000.0) > days * 86400.0


# EVERY LABEL A PLAN ROW CAN GET. One row, one label, no row twice.
PLAN_OUTCOMES: Tuple[str, ...] = ("warm", "skip", "defer")


def plan_outcome(*, fresh: bool, dead: bool, expired: bool) -> str:
    """The ONE decision a warm-plan row gets: ``warm`` | ``skip`` | ``defer``.

    Pure (three booleans in, one label out) so the decision has one name in
    production AND in a mirror test, instead of being spread over a ladder of
    `continue`s that a reader has to reconstruct:

    * ``defer`` — the platform no longer serves the row (`_past_retention`): it
      is NEVER warmed and NEVER skipped silently. It is counted and re-planned
      on the next pass, so "expired" is an accounted outcome of every pass
      instead of a row that vanishes from the plan for good. MEASURED
      2026-11-12: 120 of the 426 candidate rows on this box took that silent
      `continue`, which is why a pass read `plan_expired=120 captured=0` with no
      way to tell a deferred row from a row that was never seen.
    * ``skip`` — there is nothing to do: the head is already inside the
      freshness bound (`fresh`) or the platform answered "gone" (`dead`).
    * ``warm`` — bytes are missing or stale: the walk captures it.

    The labels are mutually exclusive by construction, and `defer` outranks
    `skip` outranks `warm`: an expired row is never warmed even if its head
    happens to be fresh, and a dead row never costs a capture.
    """
    if expired:
        return "defer"
    if dead:
        return "skip"
    if fresh:
        return "skip"
    return "warm"


def build_plan(
    saved_channels: Optional[Sequence[dict]] = None,
    *,
    now: Optional[float] = None,
    skip_keys: Optional[Sequence[str]] = None,
    opened: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Rows to keep warm: newest `PLAN_PER_PLATFORM` per (channel, platform).

    Reads `settings.saved_channels[].vodVideos` — the rows the CLIENT fetched,
    refreshed first by `refresh_channel_lists` when they went stale — so
    planning costs one settings read and no request at all. Returns
    `{rows, deferred, stats, plan_id}` where each row is
    `{platform, vid, url, key, channel, title, duration, created_at}`.

    ORDER IS RANK-MAJOR: every channel's newest row first, then every channel's
    second, and so on. `run_pass` stops the walk at `PASS_BUDGET_SEC`, and the
    old channel-major order meant the tail of the plan was never reached on a
    busy pass (306 rows at 2-21 s a capture is 15+ min of tokens), so the last
    channels read cold forever. Rank-major spends the pass on the rows the owner
    clicks first and costs every channel its LOWEST ranks — the same fix
    `plan_youtube_rows` already carries, for the same measured reason.

    `skip_keys` are rows the pass knows it cannot warm (`twitch_2923631744` is
    still recording): they are NOT planned AND do not consume one of the
    `PLAN_PER_PLATFORM` slots, so a channel that is live right now still gets its
    8 completed VODs. The argument is a pure parameter (the caller reads it from
    the pass state); this function stays side-effect free.
    """
    now_s = time.time() if now is None else float(now)
    skip = set(skip_keys or ())
    # ROWS THE OWNER ALREADY OPENED. Sorted out of the rank budgets below and
    # emitted first, so a pass spends its first captures on the rows that are
    # one disk read away instead of on a queue of 432 clips above them.
    if opened is None:
        opened = opened_keys(now_s)
    opened = _prune_opened(opened, now_s)
    if saved_channels is None:
        try:
            from deps import settings_mgr

            saved_channels = getattr(settings_mgr.get(), "saved_channels", None) or []
        except Exception:  # noqa: BLE001 - a planner must never break a pass
            logger.debug("vod warm refresh: settings unavailable", exc_info=True)
            saved_channels = []

    rows: List[Dict[str, Any]] = []
    deferred: List[Dict[str, Any]] = []
    stats = {
        "channels": 0,
        "rows": 0,
        "candidates": {"Twitch": 0, "Kick": 0},
        "planned": 0,
        "deduped": 0,
        "skipped": 0,
        "expired": 0,
        "in_progress": 0,
        "unsupported": 0,
        "beyond_rank": 0,
    }
    from services.preview.vod_head import vod_identity

    # (channel name, {platform: [entry, ...] newest first}) in saved order.
    per_channel: List[Tuple[str, Dict[str, List[Dict[str, Any]]]]] = []
    seen_keys: set = set()
    for channel in saved_channels or []:
        chan = channel or {}
        name = str(chan.get("displayName") or chan.get("id") or "").strip()
        by_platform: Dict[str, List[dict]] = {}
        # BOTH LISTS. The client keeps LONG-FORM rows in `vodVideos` and CLIPS in
        # `clipVideos`, and this loop read only the first: MEASURED 2026-11-15 on
        # the owner's saved channels -- 417 clip rows (65 Kick, 352 Twitch, 184
        # YouTube) lived in `clipVideos` and ZERO clips in `vodVideos`, so the
        # plan emitted 0 clip rows while `CLIP_WARM_PER_CHANNEL = 8` slots per
        # channel/platform were reserved for them. Every clip arm was cold by
        # construction: the clip warm code, its law and its negative control were
        # all correct and nothing ever called them.
        for _row in list(chan.get("vodVideos") or []) + list(chan.get("clipVideos") or []):
            row = _row
            plat = _platform_name((row or {}).get("platform"))
            if plat is None:
                continue  # YouTube: `prog_head`'s pass owns that cache
            stats["rows"] += 1
            if not _is_warmable_row(row):
                stats["skipped"] += 1
                continue
            ident = vod_identity(str((row or {}).get("url") or "").strip(), plat)
            if not ident:
                stats["unsupported"] += 1
                continue
            label = plan_outcome(
                fresh=False,
                dead=f"{ident[0].lower()}_{ident[1]}" in skip,
                expired=_past_retention(row, plat, now_s),
            )
            if label == "defer":
                # NOT warmed, and NOT dropped: the row keeps its own name in
                # `deferred` so the next pass re-reads the same decision instead
                # of quietly losing 120 rows out of the plan.
                stats["expired"] += 1
                deferred.append(
                    {
                        "platform": ident[0],
                        "vid": ident[1],
                        "key": f"{ident[0].lower()}_{ident[1]}",
                        "channel": name,
                        "url": str((row or {}).get("url") or "").strip(),
                        "reason": "past_retention",
                        # The number that produced the decision, so the route
                        # does not need the row to re-derive it.
                        "age_days": round(
                            (now_s - _started_ts(row) / 1000.0) / 86400.0, 1
                        ),
                    }
                )
                continue
            if label == "skip":
                stats["in_progress"] += 1
                continue
            by_platform.setdefault(plat, []).append(row)
        if not by_platform:
            continue
        stats["channels"] += 1

        ranked: Dict[str, List[Dict[str, Any]]] = {}
        for plat in _PLATFORM_ORDER:
            chosen: List[Dict[str, Any]] = []
            # CLIPS GET THEIR OWN SLOTS. The owner asked for the top 8 of each
            # channel/platform AND for clips to be warm; sharing one rank budget
            # traded them against each other, and because a clip is usually the
            # NEWEST row it always won — measured 2026-11-15: one refreshing
            # channel planned 7 clips + 1 VOD, so the owner's "top 8 videos"
            # went from 8 to 1 the moment clips became warmable. A SEPARATE
            # budget per kind keeps both promises: the newest 8 long-form rows
            # stay planned, and up to CLIP_WARM_PER_CHANNEL clips ride along.
            # `beyond_rank` still accounts every row neither budget took.
            taken_by_kind: Dict[str, int] = {}
            for row in sorted(
                by_platform.get(plat) or [], key=_started_ts, reverse=True
            ):
                url = str(row.get("url") or "").strip()
                ident = vod_identity(url, plat)
                if not ident:  # pragma: no cover - filtered above, same predicate
                    stats["unsupported"] += 1
                    continue
                key = f"{ident[0].lower()}_{ident[1]}"
                if key in seen_keys:
                    # The SAME video twice in the input (one row saved on two
                    # channels): one head can serve both rows.
                    stats["deduped"] += 1
                    continue
                kind = str(row.get("content_kind") or "vod").strip().lower()
                is_clip = kind == "clip"
                budget = CLIP_WARM_PER_CHANNEL if is_clip else PLAN_PER_PLATFORM
                # AN OPENED ROW IS NEVER RANKED OUT. The owner already clicked
                # it, so the only question is whether its bytes are on disk —
                # `fresh_skipped` answers that in the pass, for free. Letting the
                # rank ceiling drop it is what made a "recente" cold: measured
                # 2026-11-26 on 889 planned rows, 432 clip rows came before the
                # first long-form row, and a pass captures ~19.
                if key not in opened and taken_by_kind.get(kind, 0) >= budget:
                    # Past this kind's own rank ceiling: accounted, never
                    # planned, so the identity below closes.
                    stats["beyond_rank"] += 1
                    continue
                seen_keys.add(key)
                if key not in opened:
                    taken_by_kind[kind] = taken_by_kind.get(kind, 0) + 1
                chosen.append(
                    {
                        "platform": ident[0],
                        "vid": ident[1],
                        "url": url,
                        "key": key,
                        "channel": name,
                        "title": row.get("title"),
                        "duration": row.get("duration"),
                        "created_at": row.get("created_at"),
                        # THE KIND TRAVELS WITH THE ROW, and dropping it here is
                        # what made the clip warm a no-op even after both the
                        # filter and the capture learned about clips: the planner
                        # built its dict WITHOUT this field, so `_capture` read
                        # `None` for every row and sent the clips back down the
                        # VOD leg that cannot warm them. Measured 2026-11-15:
                        # `build_plan` answered 8 planned rows with
                        # `content_kind=None` for all of them while the settings
                        # held 8 clip rows.
                        "content_kind": row.get("content_kind") or "vod",
                    }
                )
            ranked[plat] = chosen
            stats["candidates"][plat] += len(chosen)
        per_channel.append((name, ranked))

    # EVERY CHOSEN ROW IS EMITTED. The loop bound used to be `PLAN_PER_PLATFORM`,
    # which was the whole budget when one rank ceiling served every row; now the
    # clip rows carry their own budget on top, so a fixed bound here would cut
    # them off after the VOD count and silently undo the split above.
    #
    # CLIPS ARE EMITTED BEFORE LONG-FORM ROWS, and the budget is why. A pass stops
    # at `PASS_BUDGET_SEC`, so the tail of this list is the part a busy pass never
    # reaches — measured 2026-11-15: 420 planned rows at ~1.5 s a capture is ten
    # minutes against a seven-minute budget, and the clip arm of the falsifier
    # kept failing at 3 100-3 450 ms on clips the pass had simply not reached
    # (one 150 s pass warmed 82 rows and the falsifier's own list had rotated by
    # then). What a cut costs is therefore not arbitrary: a cold LONG-FORM row
    # costs its playlist wait, while a cold CLIP is the row that measures over
    # 3 000 ms, and a clip is the cheapest possible capture (~0.5-1 s). Spending
    # the budget on the rows that break the limit first, then on the rest, is the
    # ordering that makes a truncated pass still meet the owner's promise.
    widest = max(
        (len(ranked[plat]) for _n, ranked in per_channel for plat in _PLATFORM_ORDER),
        default=0,
    )
    ordered: List[Dict[str, Any]] = []
    for _kind in ("clip", "vod"):
        for rank in range(widest):
            for _name, ranked in per_channel:
                for plat in _PLATFORM_ORDER:
                    if rank < len(ranked[plat]):
                        row = ranked[plat][rank]
                        is_clip = (
                            str(row.get("content_kind") or "").strip().lower()
                            == "clip"
                        )
                        if is_clip == (_kind == "clip"):
                            ordered.append(row)
    # OPENED ROWS GO FIRST, AHEAD OF EVERY KIND. They are the rows the owner
    # clicked, so they are one disk read from instant — the cheapest possible
    # capture and the only ones with a measured deadline of their own. This is
    # the whole fix for "eu testei nos recentes, entao era pra começar deles
    # serem warm": the plan's first slots ARE those rows now, whatever rank and
    # kind they happen to carry.
    rows = [row for row in ordered if row["key"] in opened]
    rows.extend(row for row in ordered if row["key"] not in opened)
    stats["opened"] = sum(1 for row in ordered if row["key"] in opened)

    stats["planned"] = len(rows)
    # EVERY ROW HAS EXACTLY ONE LABEL, so a pass can never lose one silently:
    # the count read from the settings must equal the labels it was sorted into.
    accounted = (
        stats["planned"]
        + stats["expired"]
        + stats["deduped"]
        + stats["in_progress"]
        + stats["unsupported"]
        + stats["skipped"]
        + stats["beyond_rank"]
    )
    if accounted != stats["rows"]:  # pragma: no cover - a planner bug, not a state
        logger.error(
            "vod warm plan: %d rows but %d labels — %s",
            stats["rows"], accounted, stats,
        )
    plan_id = hashlib.sha1(
        "\n".join(r["key"] for r in rows).encode("utf-8")
    ).hexdigest()[:12]
    # The deferred rows in the form the route can show without walking 182
    # dicts: who they are, why, and how far past the platform's own retention.
    by_platform: Dict[str, int] = {}
    by_reason: Dict[str, int] = {}
    for entry in deferred:
        by_platform[entry["platform"]] = by_platform.get(entry["platform"], 0) + 1
        by_reason[entry["reason"]] = by_reason.get(entry["reason"], 0) + 1
    stats["deferred_summary"] = {
        "count": len(deferred),
        "by_platform": by_platform,
        "by_reason": by_reason,
        "age_days": (
            sorted(e["age_days"] for e in deferred)[len(deferred) // 2]
            if deferred else 0.0
        ),
    }
    return {"rows": rows, "deferred": deferred, "stats": stats, "plan_id": plan_id}


# --- resumable pass state ----------------------------------------------------

def _state_path():
    override = str(os.environ.get("VODRIP_VOD_WARM_STATE", "")).strip()
    if override:
        return Path(override)
    return preview_root() / _STATE_NAME


# Every capture states its own cost, in a ledger the acceptance can cite: the
# status endpoint's aggregates cannot answer "was the pass mid-capture when the
# click landed", and the app's log is a terminal, not a file.
_LEDGER_MAX_BYTES = 1 * 1024 * 1024


def _ledger(record: Dict[str, Any]) -> None:
    try:
        path = _state_path().with_name("vod-warm-refresh.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > _LEDGER_MAX_BYTES:
                os.replace(path, path.with_suffix(".jsonl.1"))
        except OSError:
            logger.debug("warm_refresher: ledger rotation skipped", exc_info=True)
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **record}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - a ledger must never fail a pass
        logger.debug("vod warm refresh: ledger write failed", exc_info=True)


def load_state() -> Dict[str, Any]:
    try:
        path = _state_path()
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - a lost state file restarts the pass
        return {}


# Serialises `_save_state`'s read-merge-write across the pass thread and the
# channel-view note pool (see its docstring). Guarded only around the file I/O.
# REENTRANT because `note_preview_resolve` must hold it across ITS OWN
# read-merge-write (two clicks landing together would otherwise lose one entry:
# each would read the map before the other wrote it) and then call
# `_save_state`, which takes the same lock.
_STATE_LOCK = threading.RLock()


def _save_state(state: Dict[str, Any]) -> None:
    """Merge `state` into the on-disk dict (keys given win, absent keys survive).

    The pass writes `done`/`dead` on every capture and the list refresh writes
    `lists`; a wholesale replace would make each writer erase the other's key
    (a refreshed list would be re-fetched every tick, exactly the bound the
    refresh exists to enforce).

    IT NEEDS ITS OWN LOCK, and `_pass_lock` is not it. The channel-view note
    (`note_channel_view`) runs `refresh_channel_lists` on a pool thread that
    takes no pass lock — by design, because a note must never queue behind a
    420 s pass — so a pass write and a note write can interleave on the SAME
    `path.with_suffix(".part")` and on stale `load_state()` snapshots. The
    failure mode is not a lost key: `load_state` swallows a JSON parse error and
    returns `{}`, so a torn write wipes `done`/`dead`/`lists` and the next pass
    re-captures everything. Serialising just the read-merge-write keeps both
    writers honest without putting the note behind the pass.
    """
    try:
        with _STATE_LOCK:
            path = _state_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            merged = load_state()
            merged.update(state)
            tmp = path.with_suffix(".part")
            tmp.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
            import os

            os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - resumability is best effort
        logger.debug("vod warm refresh: state save failed", exc_info=True)


def _prune_dead(dead: Dict[str, float], now: float) -> Dict[str, float]:
    return {
        key: ts for key, ts in (dead or {}).items()
        if isinstance(ts, (int, float)) and now - ts < FAILED_COOLDOWN_SEC
    }


def _prune_in_progress(entries: Dict[str, float], now: float) -> Dict[str, float]:
    """Rows known to be STILL RECORDING, within their (30 min) cooldown."""
    return {
        key: ts for key, ts in (entries or {}).items()
        if isinstance(ts, (int, float)) and now - ts < IN_PROGRESS_COOLDOWN_SEC
    }


# --- freshness (disk only) ---------------------------------------------------

def head_is_fresh(platform: str, vid: str) -> Tuple[bool, Optional[float]]:
    """(fresh, age_s). No network, no resolve — two stats and a small JSON."""
    from services.preview.vod_head import (
        head_age_sec,
        head_is_progressive,
        playlist_age_sec,
    )

    age = head_age_sec(platform, vid)
    if age is None or age >= HEAD_REFRESH_AFTER_SEC:
        return False, age
    # A PROGRESSIVE ROW HAS NO PLAYLIST TO STORE, so demanding one made every
    # such row permanently stale. MEASURED 2026-11-15: Twitch resolves to a
    # direct `index.mp4`, `_warm_progressive` writes the first 6 s and never
    # calls `_store_playlist`, and this test then answered `(False, 0.02)` one
    # millisecond after a successful capture — so the row was re-captured on
    # every pass forever while the pass counted it `captured` (0 of 60 rows
    # fresh, 149 warmable-but-cold, on a box whose head dir already held 449 MB).
    # The head bytes ARE the whole warm for that shape; `head_is_progressive`
    # reads the tier's own `source`, so this is a disk fact, not a guess.
    if head_is_progressive(platform, vid):
        return True, age
    pl_age = playlist_age_sec(platform, vid)
    if pl_age is None or pl_age >= HEAD_REFRESH_AFTER_SEC:
        # The head alone does not make the first frame instant: the open still
        # pays the 250-437 ms upstream playlist fetch without it.
        return False, age
    return True, age


def _prune_opened(opened: Dict[str, float], now: float) -> Dict[str, float]:
    """The opened map, aged out and capped. Both bounds are declared, not hoped."""
    live = {
        str(k): float(ts) for k, ts in (opened or {}).items()
        if isinstance(ts, (int, float)) and now - float(ts) < OPENED_TTL_SEC
    }
    if len(live) > OPENED_MAX:
        newest = sorted(live.items(), key=lambda kv: kv[1], reverse=True)[:OPENED_MAX]
        live = dict(newest)
    return live


def opened_keys(now: Optional[float] = None) -> Dict[str, float]:
    """The rows the owner opened, as `{key: opened_ts}`. Disk only, never raises."""
    now_s = time.time() if now is None else float(now)
    try:
        return _prune_opened(load_state().get("opened") or {}, now_s)
    except Exception:  # noqa: BLE001 - a lost map only costs the ordering
        return {}


def note_preview_resolve(url: str, platform: str = "") -> Optional[str]:
    """THE OWNER OPENED THIS ROW: remember it AND warm its head. Never raises.

    Called from the one place every resolve lands (`_resolve_pending_session`),
    so it sees the click rather than a guess about it. Two effects, both needed:

    * `opened` in the warm state — `build_plan` emits these rows FIRST and
      `_prune_pass_heads` never evicts them, so the row cannot be pushed out of
      the pass by clips (432 clip rows precede every long-form row, measured
      2026-11-26) nor lose its head to the newest-8 prune;
    * a head warm NOW — MEASURED 2026-11-26: the click path called
      `kickoff_vod_head_warm` ZERO times (only the warm routes did), so an
      opened row with no head stayed cold forever: `POST /api/preview/session`
      resolved the URL and left nothing on disk for the next open.
    """
    try:
        from services.preview.vod_head import kickoff_vod_head_warm, vod_identity

        ident = vod_identity(url, platform)
        if not ident:
            return None  # YouTube: `prog_head`'s own leg owns that tier
        key = f"{ident[0].lower()}_{ident[1]}"
        with _STATE_LOCK:
            now = time.time()
            opened = opened_keys(now)
            opened[key] = now
            _save_state({"opened": _prune_opened(opened, now)})
        kickoff_vod_head_warm(str(url or "").strip(), 720, ident[0])
        return key
    except Exception:  # noqa: BLE001 - a note must never break a serve
        logger.debug("vod warm refresh: opened note failed", exc_info=True)
        return None


def _nap(seconds: float, stop: Optional[threading.Event]) -> bool:
    """Sleep in slices, aborting on stop or on the owner becoming active."""
    from services.user_activity import user_is_active

    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        if stop is not None and stop.is_set():
            return False
        if user_is_active(IDLE_QUIET_SEC):
            return False
        left = end - time.monotonic()
        if left <= 0:
            return True
        time.sleep(min(0.25, left))


def _capture_clip(row: Dict[str, Any], started: float) -> Dict[str, Any]:
    """Warm ONE clip row: pre-resolve it AND keep `_HEAD_TARGET_SEC` of bytes.

    Two halves, and the clip needs BOTH:
    * the resolve fills the memo the click reads — `twclip:<slug>:<height>` on
      Twitch, the per-clip-id `kick_api_service` entry on Kick — so the click
      never pays the round trip again (measured 2026-11-15: 0 ms on the Twitch
      key against 1.1-1.7 s cold; 2026-11-23: 0 ms on the Kick clip memo);
    * the HEAD puts `index + 6 s` of the media on disk (`_HEAD_TARGET_SEC`,
      `vod_head._warm_progressive`), which is the owner's "warm for 5 or 8
      seconds until the video is truly loaded cold" — the first frames come off
      local bytes while the real stream opens behind them.

    BOTH PLATFORMS, and the halves differ by what each one HAS:
    * Twitch pre-resolves into `twclip:<slug>:<height>` (the signed GQL variant
      call), because that is the key its click reads;
    * Kick resolves through `kick_api_service.get_clip_info_api`, which memoizes
      the immutable clip by id (measured 2026-11-23: 317-626 ms cold, 0 ms on
      the repeat click), so the warm removes the click's resolve too.
    MEASURED 2026-11-15: 100 saved Kick clip rows were planned by nothing before
    `vod_identity` learned the shape, so this branch had no caller and its
    Twitch-only guard never surfaced. With the identity in place the plan
    carries 94 Kick clip rows and every one of them would answer
    `unsupported_platform` — a slot spent for nothing.
    """
    from services.preview.session import resolve_stream_info

    url = row["url"]
    plat = row["platform"]
    if plat not in ("Twitch", "Kick"):
        return {"ok": False, "error": "unsupported_platform", "ms": 0}
    try:
        from services.preview.vod_head import warm_vod_head_blocking

        # 360 for the Twitch cache: the click asks for 360 and
        # `_get_resolved_stream_cached` is an EXACT key match, so warming at the
        # plan's 720 would miss every click. 360 is what the falsifier measured.
        #
        # `resolve_stream_info` stores `twclip:<slug>:<height>` itself
        # (session.py, the `is_clip_url` branch, `_put_resolved_stream_cache`),
        # so this function must NOT write a second copy: two writers for one key
        # is how the two halves drift. Kick now memoizes by clip id in
        # `kick_api_service`, so it needs no second write either.
        if plat == "Kick":
            # A failed resolve must not fail the head half.
            try:
                resolved = resolve_stream_info(url, prefer_height=_CLIP_WARM_HEIGHT)
            except Exception:  # noqa: BLE001 - the head half is still worth it
                logger.debug("kick clip warm: resolve failed for %s", url[:80], exc_info=True)
                resolved = None
        else:
            resolved = resolve_stream_info(url, prefer_height=_CLIP_WARM_HEIGHT)
        # The head is best-effort and does NOT fail the warm: its absence costs
        # the first frames, the resolve alone already removes the metadata wait.
        head_ok = False
        try:
            head_ok = warm_vod_head_blocking(
                url, _CLIP_WARM_HEIGHT, plat, resolved=resolved
            )
        except Exception:  # noqa: BLE001 - the head is the optional half
            logger.debug("clip warm: head capture failed for %s", url[:80], exc_info=True)
        return {
            "ok": True,
            "head": bool(head_ok),
            "error": "",
            "ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - a warm must never raise
        from services.preview import upstream as _upstream

        return {
            "ok": False,
            "error": type(exc).__name__,
            "terminal": _upstream.terminal_reason(exc),
            "ms": int((time.monotonic() - started) * 1000),
        }


def _capture(row: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve + head for ONE row. Never raises. Counts as ONE network call."""
    from services.preview.vod_head import warm_vod_head_blocking

    plat = row["platform"]
    url = row["url"]
    started = time.monotonic()
    # A CLIP IS WARMED BY PRE-RESOLVING IT, not by capturing a head: the clip
    # resolve writes `twclip:<slug>:<height>` into the SAME RAM cache the click
    # reads, so a warmed clip is a cache hit and the click answers in 13-31 ms
    # with 3 ms to ready (measured 2026-11-15 on the owner's tab, the exact
    # clip that was the only FAIL arm of an eleven-arm run at 3 435 ms).
    #
    # The VOD warm below cannot do this: `get_vod_playback_sync` answers
    # nothing for a clip, and `warm_vod_head_blocking` refuses one
    # (`vod_identity` returns None), so a clip row was planned and then silently
    # warmed by nothing at all -- which is why it stayed cold.
    if str(row.get("content_kind") or "").strip().lower() == "clip":
        return _capture_clip(row, started)
    try:
        if plat == "Twitch":
            from services.twitch_gql_service import get_vod_playback_sync

            master, headers, variants = get_vod_playback_sync(url, origin="auto")
            resolved = (master, headers, "Twitch", variants, "hls")
        else:
            from services.kick_api_service import resolve_kick_stream_api

            info = resolve_kick_stream_api(url, origin="background")
            if not info.m3u8_url:
                return {"ok": False, "error": "no_hls_source", "ms": 0}
            headers = {"referer": info.url or url, "origin": "https://kick.com"}
            resolved = (info.m3u8_url, headers, "Kick", [], "hls")
        ok = warm_vod_head_blocking(url, 720, plat, resolved=resolved)
        return {
            "ok": bool(ok),
            "error": "" if ok else "head_failed",
            "ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - a warm must never raise
        from services.preview import upstream as _upstream

        return {
            "ok": False,
            "error": type(exc).__name__,
            # A VERDICT ABOUT THE ROW, not about this attempt: the platform
            # answered "gone / private / subscriber-only" (see `upstream`), so
            # the pass must persist it instead of re-paying the resolve every
            # hour. Empty for a gate/rate/transport failure, which stays the
            # existing cooldown path.
            "terminal": _upstream.terminal_reason(exc),
            "ms": int((time.monotonic() - started) * 1000),
        }


def _record_terminal(row: Dict[str, Any], result: Dict[str, Any]) -> bool:
    """Persist a capture's TERMINAL verdict about the row. True when it was one.

    WHY (measured 2026-11-11, ledger `kd_preview/vod-warm-refresh.jsonl`, 4 085
    captures): `bc9d7a60-…` was re-captured 84 times in 2.5 days and every attempt
    got the same `KickVideoUnavailable: private upstream`. `run_pass` remembers a
    failure as `dead` for `FAILED_COOLDOWN_SEC` (1 h) and then FORGETS it, so a
    row that can never be warmed paid one resolve per hour forever. A terminal
    verdict is the LONG-lived fact (`upstream.UNAVAILABLE_TTL_SEC`, 7 d) and it
    is what `build_plan`'s `skip_keys` reads, so the row stops being planned AND
    stops consuming one of the `PLAN_PER_PLATFORM` slots a warmable VOD wants.

    Called from the ONE place a capture's answer is read, so the leg and the gate
    never grow a second opinion about what "gone" means (`upstream.terminal_reason`
    is the production predicate: `TwitchVodUnavailable` / `KickVideoUnavailable` /
    `ytdlp_hls._youtube_fatal_extract_error`).
    """
    reason = str((result or {}).get("terminal") or "")
    if not reason:
        return False
    from services.preview import upstream

    upstream.note_unavailable(row.get("platform") or "", row.get("vid") or "", reason)
    logger.info(
        "vod warm refresh: %s %s (%s) is terminal — not retried for %.0f h: %s",
        row.get("platform"), row.get("vid"), row.get("channel"),
        upstream.UNAVAILABLE_TTL_SEC / 3600.0, reason,
    )
    return True


def _refresh_resolve(row: Dict[str, Any]) -> bool:
    """Twitch only: keep `_VOD_PLAYBACK_CACHE` hot for the newest row. 0 or 1 call."""
    from services.twitch_gql_service import (
        get_vod_playback_sync,
        vod_playback_is_cached,
    )

    if vod_playback_is_cached(row["url"]):
        return False  # zero network: the click would already resolve in ~0 ms
    get_vod_playback_sync(row["url"], origin="auto")
    return True


# --- one pass ----------------------------------------------------------------

# THE YOUTUBE LEG — the owner's "each platform" includes YouTube.
#
# Measured 2026-11-09 across five saved channels, newest 8 rows per platform,
# `/api/preview/warm/status` read row by row: Twitch 12/15, Kick 9/20,
# **YouTube 8/27**. The reason is structural, not a bug: `build_plan` deliberately
# skips YouTube (`continue  # YouTube: prog_head's pass owns that cache`) and no
# such pass existed — the only YouTube warm was the client's own batch claim and
# the on-demand kick when a preview opens.
#
# The leg below is bounded twice: PLAN_PER_PLATFORM rows per channel (the owner's
# number, the same one the client planner uses) and YOUTUBE_LEG_MAX_PER_PASS
# rows per pass. It is also GATE-AWARE: with `services.yt_gate` armed every extract
# is answered LOGIN_REQUIRED, so queueing them burns the platform's patience for
# nothing (measured today: three queued warms, three `ready=false` 24 s later).
YOUTUBE_LEG_MAX_PER_PASS = 96

# ...but a cap BELOW full coverage starves a rank, and the owner's contract is
# the NEWEST EIGHT rows of every channel. MEASURED 2026-11-10 on this box's own
# settings: 14 saved channels carry YouTube rows -> 14 x 8 = 112 rows needed
# against a cap of 96, and the last 16 ranks were simply never planned. Warm
# status read row by row over the same data: `nicklink` 1/8 and `gaveta` 6/8,
# and `plan_youtube_rows` reproduced exactly those counts (planned 1/8, 6/8) —
# the leg was not broken, it was 16 rows short. Raising the floor to full
# coverage costs one disk status read per warm row; the hard ceiling keeps a
# pathological settings file from turning one pass into an hour.
YOUTUBE_LEG_HARD_MAX_PER_PASS = 320

# THE REFRESH CLOCK — how old a captured head may be before the leg rebuilds it.
# NOT the serving TTL (`prog_head._PROG_HEAD_TTL_SEC`, 7 d): a head answers a
# click for as long as the `clen`/`lmt` it recorded still match the live file
# (`_prog_head_stale_reason`, checked on every splice), so ageing one out of
# `ready` was a false negative. This number is the only thing that rotates it.
YOUTUBE_HEAD_REFRESH_AFTER_SEC = 86400.0
# THE LEG CAPTURES ON ITS OWN THREAD, under two ceilings, inside
# `YOUTUBE_LEG_BUDGET_SEC` (150 s). Bytes first, rows second: 64 MB is ~30
# median heads (2.1 MB measured on this box), and 24 rows is what 150 s of
# ~3-6 s captures can honestly finish. Everything past either bound is
# `deferred` and re-planned next tick (300 s), so a pass is never a surprise and
# never a promise it cannot keep.
YOUTUBE_LEG_WARM_MAX_ROWS = 24
YOUTUBE_LEG_WARM_MAX_BYTES = 64 * 1024 * 1024
# A capture this close to the leg's deadline is not started: the worst case is
# `_PROG_HEAD_STALL_S` (90 s) against a 150 s leg, and a pass that ends with the
# walk unrun is worse than a row that waits one tick.
YOUTUBE_LEG_WARM_MIN_WINDOW_SEC = 10.0


def youtube_leg_row_cap(channels: Optional[Sequence[dict]]) -> int:
    """Rows one YouTube leg pass may plan: full coverage, bounded by the ceiling.

    Full coverage = PLAN_PER_PLATFORM rows for EVERY channel that actually
    carries a YouTube row (a channel with none contributes nothing, so the cap
    does not grow with channels that will never be planned)."""
    carriers = 0
    for channel in channels or []:
        chan = channel or {}
        if any(
            str((row or {}).get("platform") or "") == "YouTube"
            for row in (chan.get("vodVideos") or [])
        ):
            carriers += 1
    return max(
        YOUTUBE_LEG_MAX_PER_PASS,
        min(YOUTUBE_LEG_HARD_MAX_PER_PASS, PLAN_PER_PLATFORM * carriers),
    )

# EVERY OUTCOME A PLANNED ROW CAN HAVE — `planned` must equal their sum.
#
# Three of these are new, and each one was a number nobody could act on:
#
#   * `deferred` — the walk stops at `PASS_BUDGET_SEC`/`stop`, but the leg
#     reported the whole plan as if it had examined it. Measured 2026-11-10 in
#     the detached worker's log (`backend/logs/background.log`, 00:02:31, its
#     own process — NOT the API's): `planned=96 queued=0 already=0 frozen=0`,
#     i.e. 96 rows planned and 96 rows nobody looked at, with nothing in the
#     line to say so.
#   * `skipped_*` — the warm chain refuses the row at submit (dead mark,
#     bot-gate pause, rate-limit cooldown, already in flight, fast-only lane)
#     and the leg counted it `queued` anyway. Measured 2026-11-10
#     (`tmp/vodrip-devall-api.log` 00:30:12, the SAME process whose answer
#     `/api/preview/warm/refresh` returned): `queued=6` in a pass whose log
#     carries warm attempts for two of those six. The answers come from
#     `services/preview/warm.py::kickoff_youtube_batch_warm`, which returns
#     `YOUTUBE_QUEUE_OUTCOME_COUNTER`'s key.
#   * `failed` — a kickoff that raised (or answered something the chain does
#     not define) used to be swallowed at `logger.debug` and counted nowhere.
_LEG_OUTCOME_KEYS: Tuple[str, ...] = (
    "already",
    "captured",
    "dead",
    "upstream_unavailable",
    "no_progressive",
    "gate_frozen",
    "queued",
    "failed",
    "skipped_paused",
    "skipped_rate_limited",
    "skipped_inflight",
    "skipped_fast_only",
    "deferred",
)


def _yt_id(url: Any) -> str:
    """The 11-char YouTube id, or "" — used only for the ledger row."""
    try:
        from services.youtube_innertube import extract_video_id

        return extract_video_id(str(url or "")) or ""
    except Exception:  # noqa: BLE001 - a planner must never break a pass
        return ""


def _youtube_newest_first(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Newest first, by the platform's own walk order when the row carries it.

    `_list_order` is assigned by the YouTube lister as it walks the tab
    (1 = newest), so it is the ranking that survives an undated row. Rows written
    before that marker existed have no order and are ranked by date after the
    ordered ones — the alternative (one key for both) either pushes a dated row
    above a newer ranked one or sinks the undated row the whole fix is about.
    """
    ranked = [r for r in rows if (r or {}).get("_list_order") is not None]
    dated = [r for r in rows if (r or {}).get("_list_order") is None]
    ranked.sort(
        key=lambda r: float(r["_list_order"])
        if isinstance(r.get("_list_order"), (int, float))
        else float("inf")
    )
    dated.sort(key=_started_ts, reverse=True)
    return ranked + dated


def _youtube_head_unwarmable(url: str) -> bool:
    """True only when the row's OWN head classification says nothing can be captured.

    A predicate, not a source check, so the two facts that outrank a verdict can be
    tested without a plan: a head on disk (the row IS warmable, whatever a stale
    verdict says) beats the verdict, and `head_mode` also deletes the contradiction
    it finds, which is what unsticks a row the buggy classifier vetoed.
    """
    from services.preview.prog_head import head_mode

    return head_mode(url, 360) == "no_progressive"


# The archive records LIVE sessions under the same channel as its VODs
# (`kind='live'`, id `twitch-live-<slug>-<ms>`): those have no video url and no
# head, so a population that counts them invents cold rows no click can reach.
# `videos.kind` is the only spelling that separates them.
#
# `short` IS RENDERABLE AND BELONGS IN THE POPULATION, measured 2026-11-15: this
# box's archive holds 2 664 YouTube shorts across 14 channels, and none of them
# was ever planned, so the one tab the owner browses was the one tab guaranteed
# cold. A cold Short answers `POST /api/preview/session` in p50 17 625 ms and the
# same id as `/watch?v=` in 20 726 ms (`tmp/probe_shorts_vs_watch.py`) — the row
# was never slower, it was never warmed. `youtube_rendered_rows` caps the shorts
# at half of each channel's slots so a shorts-heavy channel (`whindersson` holds
# 932) cannot starve its own videos.
ARCHIVE_RENDERABLE_KINDS = ("vod", "video", "highlight", "clip", "short")


def _archive_youtube_rows() -> List[Dict[str, Any]]:
    """Every renderable YouTube row the archive knows, newest first per channel.

    Read-only and tolerant: no table (a scratch DB in tests), no archive (a box
    that has not run one) and a locked DB all answer `[]`, which makes
    `youtube_rendered_rows` fall back to the settings list — the pre-existing
    behaviour — instead of breaking a pass.
    """
    try:
        from services import archive_db

        db_path = archive_db._db_path()
        # mode=ro: this is a READ of `videos`, so it must never take or hold the
        # write lock. A plain connect() opens a write-capable handle whose busy
        # timeout is the sqlite3 default 5 s (NOT the archive's 15 s); in WAL
        # mode a write-capable reader still writes -shm, so it can contend with
        # the writers it is only reading alongside.
        conn = sqlite3.connect(
            f"{db_path.as_uri()}?mode=ro", uri=True, timeout=15.0
        )
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            rows = conn.execute(
                "select channel, video_id, title, started_at, kind from videos "
                "where platform='youtube' and kind in (" +
                ",".join("?" for _ in ARCHIVE_RENDERABLE_KINDS) + ") "
                "and video_id is not null and video_id != '' "
                "order by channel, started_at desc",
                ARCHIVE_RENDERABLE_KINDS,
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a planner must never die on an archive
        return []
    out: List[Dict[str, Any]] = []
    for channel, vid, title, started, kind in rows:
        ident = str(vid).strip()
        if not ident:
            continue
        out.append(
            {
                "channel": str(channel or "").strip(),
                "platform": "youtube",
                "vid": ident,
                "url": f"https://www.youtube.com/watch?v={ident}",
                "title": title,
                # The KIND travels with the row: `youtube_rendered_rows` splits
                # the Shorts budget on it, and a row that arrives without it is
                # indistinguishable from a video (which is what made every Short
                # look like a long-form row nobody planned).
                "kind": str(kind or "").strip().lower(),
                "started_at": started,
            }
        )
    return out


def _youtube_identity(saved_channels: Optional[Sequence[dict]]) -> Dict[str, bool]:
    """channel (lowercased) -> can the panel ever render a YouTube row for it?

    Identity is the `youtubeSlug` the lister needs, OR any YouTube row already in
    `vodVideos` (the panel renders those whatever the slug says). MEASURED
    2026-11-12: `gaules` carries 52 rows and no `youtubeSlug`; the archive holds 3
    YouTube rows for it that no click can reach, and the refresh can never write
    more (`_platform_slug` -> ""). Those rows are `not_warmable`, not cold.
    """
    out: Dict[str, bool] = {}
    for channel in saved_channels or []:
        chan = channel or {}
        name = str(chan.get("displayName") or chan.get("id") or "").strip().lower()
        if not name:
            continue
        has_rows = any(
            str((row or {}).get("platform") or "").strip().lower() == "youtube"
            and str((row or {}).get("url") or "").startswith("http")
            for row in (chan.get("vodVideos") or [])
        )
        out[name] = bool(str(chan.get("youtubeSlug") or "").strip()) or has_rows
    return out


# A channel's slots, split so Shorts are admitted without starving the videos.
# At most half the slots go to Shorts and unused Shorts slots fall back to
# long-form, the same fairness rule the clip budget states
# (`CLIP_WARM_PER_CHANNEL`: "a separate budget per kind keeps both promises").
# MEASURED 2026-11-15: this box's archive holds 2 664 YouTube shorts over 14
# channels and `whindersson` alone holds 932 — a plain newest-N walk would have
# given that channel eight shorts and zero videos, and its videos are the rows
# with the larger cold cost per click.
YOUTUBE_SHORTS_SLOT_SHARE = 2


def _youtube_row_is_short(row: Dict[str, Any]) -> bool:
    """True for a Short, by the same rule the client uses (`isShortsVideo`)."""
    if str((row or {}).get("kind") or "").strip().lower() == "short":
        return True
    if str((row or {}).get("content_kind") or "").strip().lower() == "short":
        return True
    return "/shorts/" in str((row or {}).get("url") or "").strip().lower()


def _youtube_per_channel_slots(
    group: Sequence[Dict[str, Any]], per_limit: int
) -> List[Dict[str, Any]]:
    """The newest `per_limit` rows of ONE channel, Shorts capped at half.

    `group` MUST be newest-first; each half keeps that order.
    """
    if per_limit <= 0:
        return []
    shorts = [row for row in group if _youtube_row_is_short(row)]
    long_form = [row for row in group if not _youtube_row_is_short(row)]
    if not shorts:
        return long_form[:per_limit]
    short_slots = min(len(shorts), per_limit // YOUTUBE_SHORTS_SLOT_SHARE)
    kept_shorts = shorts[:short_slots]
    return long_form[: per_limit - len(kept_shorts)] + kept_shorts


def youtube_rendered_rows(
    saved_channels: Optional[Sequence[dict]],
    *,
    per_channel: int = PLAN_PER_PLATFORM,
    archive_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """The YouTube rows the PANEL renders, rank-major — plus the unwarmable ones.

    WHY THIS IS THE PLAN'S INPUT. MEASURED 2026-11-12 (`scripts/preview-warm-cold-audit.py`,
    30 channels x 8): 57 of 68 rendered YouTube rows were cold and 57 of 57 were
    `not planned`. The plan read `settings.saved_channels[].vodVideos` and took 8
    rows per channel from THAT list; the panel renders the archive's newest rows
    for the channel, which is a different set with a different order key — inside
    one channel (`necrosow`) the 2 newest rendered rows were warm and the 6 older
    ones had never been planned. One population, walked once: whatever the panel
    renders is either warm or in this list.

    Returns `{"rows": [...], "not_warmable": [{"vid",...,"reason"}]}` where
    `not_warmable` carries the rows of channels with NO YouTube identity (see
    `_youtube_identity`) — never silently dropped, never given a plan slot.
    """
    per_limit = max(0, int(per_channel))
    identity = _youtube_identity(saved_channels)
    source = list(archive_rows) if archive_rows is not None else _archive_youtube_rows()
    by_channel: Dict[str, List[Dict[str, Any]]] = {}
    if source:
        for row in source:
            name = str((row or {}).get("channel") or "").strip().lower()
            vid = str((row or {}).get("vid") or "").strip() or _yt_id(row.get("url"))
            url = str((row or {}).get("url") or "").strip()
            if not name or not vid or not url:
                continue
            by_channel.setdefault(name, []).append(
                {
                    "platform": "YouTube",
                    "vid": vid,
                    "url": url,
                    "channel": str(row.get("channel") or "").strip(),
                    "title": row.get("title"),
                    "kind": str((row or {}).get("kind") or "").strip().lower(),
                }
            )
    else:
        # No archive: the settings list is the best available statement of what
        # the panel shows (a scratch DB in tests, a box with no archive yet).
        for channel in saved_channels or []:
            chan = channel or {}
            name = str(chan.get("displayName") or chan.get("id") or "").strip()
            yt = _youtube_newest_first([
                row for row in (chan.get("vodVideos") or [])
                if str((row or {}).get("platform") or "").strip().lower() == "youtube"
                and str((row or {}).get("url") or "").startswith("http")
            ])
            for row in yt:
                by_channel.setdefault(name.lower(), []).append(
                    {
                        "platform": "YouTube",
                        "vid": _yt_id(row.get("url")),
                        "url": row.get("url"),
                        "channel": name,
                        "title": row.get("title"),
                        "kind": str((row or {}).get("content_kind") or "").strip().lower(),
                    }
                )
    rows: List[Dict[str, Any]] = []
    unwarmable: List[Dict[str, Any]] = []
    per_channel_rows: List[List[Dict[str, Any]]] = []
    for name, group in by_channel.items():
        if not identity.get(name, False):
            for row in group:
                unwarmable.append({**row, "reason": "no_youtube_identity"})
            continue
        per_channel_rows.append(_youtube_per_channel_slots(group, per_limit))
    # Rank-major (see `plan_youtube_rows`): every channel's newest, then seconds.
    rank = 0
    while True:
        added = False
        for group in per_channel_rows:
            if rank < len(group):
                rows.append(group[rank])
                added = True
        if not added:
            break
        rank += 1
    return {"rows": rows, "not_warmable": unwarmable}


def plan_youtube_rows(
    saved_channels: Optional[Sequence[dict]],
    *,
    limit_per_channel: int = PLAN_PER_PLATFORM,
    max_rows: int = YOUTUBE_LEG_MAX_PER_PASS,
) -> List[Dict[str, Any]]:
    """Newest `limit_per_channel` YouTube rows per channel, capped at `max_rows`.

    Pure: reads the list it is given (or settings) and sorts. It never decides
    whether a row CAN be warmed — that is the gate's answer and the caller's.

    ORDER IS RANK-MAJOR, AND THAT IS A DEFECT FIX, NOT A NICETY
    -----------------------------------------------------------
    Measured 2026-11-09 on this box: 14 saved channels carried YouTube rows and
    14 x 8 = 112 exceeded this leg's cap of 96, so the cap had to starve
    something. The walk used to be channel-major and the cap filled with the
    FIRST thirteen channels — `adolfz` was never planned at all, which is not
    "not warm yet", it is "never warm for as long as the saved-channel order
    sits still". Walking rank-major (every channel's newest row, then every
    channel's second row, ...) makes the cap cost each channel its LOWEST ranks
    instead, and it needs no persisted cursor: the same input always yields the
    same plan, and the row a viewer is most likely to click is the one the cap
    can never drop.
    """
    cap = max(0, int(max_rows))
    rendered = youtube_rendered_rows(
        saved_channels, per_channel=max(0, int(limit_per_channel))
    )
    # `rendered["rows"]` is already rank-major over the panel's own population,
    # so the cap can only cost a channel its LOWEST ranks.
    return rendered["rows"][:cap]


def _stale_first(
    rows: Sequence[Dict[str, Any]], status: Callable[[str], Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Plan order for a capture pass: no head first, then stalest head first.

    `status` is `prog_head_status` (disk only, no network). A row whose status
    read raises is treated as having NO head — it needs attention more than any
    row that answered.
    """

    def age(row: Dict[str, Any]):
        url = str(row.get("url") or "")
        if not url:
            return (0, 0.0)
        try:
            head = status(url)
        except Exception:  # noqa: BLE001 - an unreadable head is a missing head
            return (0, 0.0)
        if not head.get("ready"):
            return (0, 0.0)
        return (1, -float(head.get("age_sec") or 0.0))

    return sorted(list(rows), key=age)


def warm_youtube_rows(
    rows: Sequence[Dict[str, Any]],
    *,
    stop: Optional[threading.Event] = None,
    deadline: Optional[float] = None,
) -> Dict[str, int]:
    """CAPTURE a head per row and account for EVERY planned row.

    `captured` means the disk read back `ready` after the capture — not that a
    job was submitted. `planned` is what the pass intended and `examined` what it
    actually looked at, so `planned == examined + deferred`; every examined row
    then lands in exactly one outcome, so `planned == sum(_LEG_OUTCOME_KEYS)`
    holds for every pass: the log line and the `/api/preview/warm/refresh` body
    are an accounting, not a hint.
    """
    counts: Dict[str, int] = {key: 0 for key in _LEG_OUTCOME_KEYS}
    counts["planned"] = len(rows)
    counts["examined"] = 0
    from services.yt_gate import youtube_gate_active

    if youtube_gate_active():
        # The frozen platform is not warmed: an extract now is refused before it
        # can answer (see the leg's header). Reported so the ledger shows why.
        counts["gate_frozen"] = len(rows)
        logger.info(
            "youtube warm leg: bot-gate armed — 0 of %d row(s) queued", len(rows)
        )
        return counts
    from services.preview.prog_head import prog_head_status
    from services.preview.session import warm_session_available
    from services.preview.warm import (
        YOUTUBE_QUEUE_OUTCOME_COUNTER,
        _warm_vid_dead,
        _youtube_warm_inflight_key,
    )
    from services.preview_service import kickoff_youtube_batch_warm
    from services.preview.prog_head import warm_prog_head_blocking

    # Bytes this pass has written to the head tier — the ceiling that keeps a
    # fleet fan-out inside the declared disk budget.
    bytes_written = 0
    # STALE FIRST. The plan is rank-major, so rank 8 of the last channel is
    # always the last row of the walk — and the walk stops on its byte/row
    # ceiling, which means a fixed suffix of the plan would be captured on no
    # pass at all. Ordering by HEAD AGE (no head first, then oldest) makes the
    # ceiling rotate the work instead of starving its tail: whatever the cap
    # loses this pass is the FRESHEST row, and it is first in line next pass.
    order = _stale_first(rows, prog_head_status)
    for index, row in enumerate(order):
        if (stop is not None and stop.is_set()) or (
            deadline is not None and time.monotonic() >= deadline
        ):
            counts["deferred"] += len(rows) - index
            break
        counts["examined"] += 1
        url = str(row.get("url") or "")
        if not url:
            counts["failed"] += 1
            continue
        # A DEAD ROW IS NOT A QUEUED ROW. `kickoff_youtube_batch_warm` refuses a
        # video whose chain already failed (`_warm_vid_dead` holds it for 6 h),
        # and counting it `queued` made a plan report "queued 20" on every pass
        # while nothing was being warmed. MEASURED 2026-11-09: the 20 unwarmed
        # rows of a 96-row YouTube plan were videos yt-dlp itself calls "This
        # video is unavailable" (2cXqQPbZztE, 71c06noLAeM), dead-marked after
        # `extract fail reason=all_fallbacks_exhausted`. Counted here instead,
        # and the chain's own `dead` answer lands in the same bucket below.
        key = ""
        try:
            key = _youtube_warm_inflight_key(url)
            if key and _warm_vid_dead(key):
                counts["dead"] += 1
                continue
        except Exception:  # noqa: BLE001 - a status read must never break the leg
            logger.info(
                "youtube warm leg: dead check failed for %s", url[:60], exc_info=True
            )
        # A PERSISTED TERMINAL VERDICT OUTLIVES THE 6 h DEAD MARK. MEASURED
        # 2026-11-11 (`tmp/cov-20261111-c.json`): 6 members-only rows and 3
        # removed-by-uploader rows were re-resolved on every pass — the dead mark
        # expires and is forgotten, so the row paid a resolve forever. The verdict
        # is 7 d and it is the same production predicate (`upstream.terminal_reason`),
        # so a row that is gone is skipped without touching the platform.
        try:
            from services.preview import upstream as _upstream

            if _upstream.unavailable_reason("YouTube", row.get("vid") or ""):
                counts["upstream_unavailable"] += 1
                continue
        except Exception:  # noqa: BLE001 - a status read must never break the leg
            logger.info(
                "youtube warm leg: terminal check failed for %s", url[:60], exc_info=True
            )
        # A VIDEO WITH NO PROGRESSIVE TIER AND NO DASH PAIR cannot be head-warmed,
        # and the warm says so on disk (see `note_no_progressive_tier`, TTL 6 h).
        # Counting it as `queued` made the leg resolve the same unwarmable row
        # every pass and made the gate read it as a cold click; it is a class, not
        # a miss.
        # THE VETO READS `head_mode`, NOT THE RAW VERDICT. MEASURED 2026-11-10: the
        # verdict was written from the deduped format list while the raw list still
        # carried a muxed file, so 9 of the 13 verdicts on this box named a class
        # their own bytes disprove — and this line skipped those rows, so nothing
        # ever re-warmed them and nothing ever cleared the file. `head_mode` puts a
        # head on disk ABOVE a verdict (and deletes the contradiction), so a row
        # that can be warmed is never vetoed by a stale class again.
        try:
            if key and _youtube_head_unwarmable(url):
                # A DASH-ONLY ROW IS VETOED HERE AND THAT COST EVERY CLICK 14 s.
                #
                # Measured 2026-11-15: a YouTube video with zero HLS formats takes
                # the DASH-window-mux path, and cold its session POST took 13 990 ms
                # / 13 826 ms with the master waiting another ~13 s. Two of two such
                # Shorts did it; two HLS-carrying Shorts answered create=85-88 ms.
                # `head_mode` calls these rows `no_progressive` because there is no
                # progressive FILE to prefix - which is TRUE and is not the same
                # fact as "unwarmable": the click already adopts a warmed preflight
                # mux (`warm.py::_try_adopt_preflight_mux`), so the row CAN be
                # warmed, and the leg was the thing refusing to warm it.
                #
                # So the veto now WARMS instead of skipping: the same
                # `kickoff_youtube_preflight_mux` a paste pays, so the next click
                # in this window joins a mux already on disk. The class is still
                # counted, because the row is genuinely not a progressive head and
                # the numbers must not claim one.
                counts["no_progressive"] += 1
                # A DASH-ONLY ROW IS NOT UNWARMABLE, AND VETOING IT COST 14 s.
                #
                # Measured 2026-11-15: a YouTube video with zero HLS formats takes
                # the DASH-window-mux path and cold its session POST took 13 990 ms
                # / 13 826 ms with the master waiting another ~13 s; two HLS-carrying
                # Shorts answered create=85-88 ms. `head_mode` calls these rows
                # `no_progressive` (no progressive FILE to prefix, which is true)
                # and this veto read that as "give up", so no head was ever
                # captured and EVERY click paid the mux from zero.
                #
                # `warm_prog_head_blocking` DOES work on them: measured on
                # `W7xNzV-oCCU` it answered `warmed` in 7 825 ms and `head_mode`
                # flipped `unknown` -> `progressive`; the click then answered
                # create=15 ms with the first media byte at 17 ms (was 13 990 ms).
                # So the veto warms through the same call the capture branch uses.
                try:
                    from services.preview.prog_head import warm_prog_head_blocking

                    answer = warm_prog_head_blocking(url, 360, force=False)
                    logger.info(
                        "youtube warm leg: no-progressive row %s warmed via its head "
                        "answer=%s (a DASH-only row is warmable, the class is not a veto)",
                        (row.get("vid") or url)[:24],
                        answer,
                    )
                except Exception:  # noqa: BLE001 - a warm never fails the leg
                    logger.debug(
                        "youtube warm leg: preflight warm failed for %s",
                        url[:60],
                        exc_info=True,
                    )
                continue
        except Exception:  # noqa: BLE001 - a status read must never break the leg
            logger.info(
                "youtube warm leg: head-mode check failed for %s", url[:60], exc_info=True
            )
        # THE SAME PREDICATE THE STATUS ROUTE READS, in the same order:
        # `routers/preview.py::preview_warm_status` answers `ready` from
        # `prog_head_status` and `session_available` from `warm_session_available`.
        # `already` is reachable ONLY on the branch where `ready` came back True —
        # written as two branches, not an `and`, because an `and` reads the same
        # today and silently drifts the day either side gains a term, and because
        # a row the status route calls cold must be impossible to count as warm.
        head: Dict[str, Any] = {}
        head_ready = False
        session_ready = False
        stale_head = False
        try:
            head = prog_head_status(url)
            head_ready = bool(head.get("ready"))
            age = head.get("age_sec")
            stale_head = head_ready and age is not None and (
                float(age) >= YOUTUBE_HEAD_REFRESH_AFTER_SEC
            )
            if head_ready:
                session_ready = warm_session_available(url, 360)
        except Exception:  # noqa: BLE001 - a status read must never break the leg
            logger.info(
                "youtube warm leg: status read failed for %s", url[:60], exc_info=True
            )
        if head_ready and session_ready and not stale_head:
            counts["already"] += 1
            continue
        if not head_ready or stale_head:
            # THE LEG CAPTURES THE HEAD ITSELF. MEASURED 2026-11-12: this branch
            # used to hand the row to `kickoff_youtube_batch_warm` and report
            # `queued`. Across 40 minutes and eight passes the leg reported
            # `queued=29..35` on every one while the store gained no file and
            # `prog_head` logged no `prog head warm:` line at all — and the SAME
            # row captured 934 217 B in 3.0 s from a fresh process. A queued row
            # is work nobody owns. The capture now happens here, inside the
            # leg's own ceiling, and `captured` is only counted when the DISK
            # reads back ready afterwards.
            window = (
                float("inf")
                if deadline is None
                else float(deadline) - time.monotonic()
            )
            if (
                counts["captured"] >= YOUTUBE_LEG_WARM_MAX_ROWS
                or bytes_written >= YOUTUBE_LEG_WARM_MAX_BYTES
                or window < YOUTUBE_LEG_WARM_MIN_WINDOW_SEC
            ):
                counts["deferred"] += 1
                continue
            answer = warm_prog_head_blocking(url, 360, force=head_ready)
            after: Dict[str, Any] = {}
            try:
                after = prog_head_status(url)
            except Exception:  # noqa: BLE001 - a status read must never break the leg
                logger.info(
                    "youtube warm leg: post-capture read failed for %s",
                    url[:60], exc_info=True,
                )
            # A HEAD THAT WAS ALREADY THERE IS NOT A CAPTURE. MEASURED
            # 2026-11-12: six rows counted `captured` while `answer=gate` — the
            # `ready` in the post-read was the STALE head (age 35-44 h) that
            # motivated the refresh, so the number was small but it was
            # counting pre-existing bytes as new work. A capture writes the
            # file, so its `age_sec` is seconds; require that.
            after_age = after.get("age_sec")
            freshly_written = after_age is not None and float(after_age) < 300.0
            if after.get("ready") and freshly_written:
                counts["captured"] += 1
                bytes_written += int(after.get("bytes") or 0)
                logger.info(
                    "youtube warm leg: captured %s (%s) head=%s age_before=%s bytes=%d",
                    row.get("vid") or _yt_id(url), row.get("channel"),
                    answer, None if head.get("age_sec") is None else round(
                        float(head["age_sec"]) / 3600.0, 1
                    ),
                    int(after.get("bytes") or 0),
                )
                # The click ALSO needs the session snapshot; that half stays the
                # chain's (it is a resolve, not a head) but it is fired only after
                # a head landed, so no row is both `captured` and `queued`.
                try:
                    kickoff_youtube_batch_warm(url, prefer_height=360)
                except Exception:  # noqa: BLE001 - best effort, head is warmed
                    logger.debug(
                        "youtube warm leg: session warm failed for %s", url[:60]
                    )
            else:
                counts["failed"] += 1
                logger.info(
                    "youtube warm leg: capture failed %s (%s) answer=%s age_after=%s",
                    row.get("vid") or _yt_id(url), row.get("channel"), answer,
                    None if after_age is None else round(float(after_age) / 3600.0, 1),
                )
            continue
        # Head on disk but the snapshot expired (they expire on different clocks:
        # the head lives 7 d, the snapshot's googlevideo signature dies in hours)
        # — measured 2026-11-09 on youtube LSfGpKm0Fr4: `ready=True, seconds=6.0`
        # with `session_available -> False`, i.e. `ready` in the gate's table and
        # a 556-676 ms session POST on every click. QUEUED, and this is the one
        # branch where `queued` is honest: the head answer is already on disk and
        # only the resolve is outstanding.
        try:
            answer = kickoff_youtube_batch_warm(url, prefer_height=360)
        except Exception as exc:  # noqa: BLE001 - best effort
            counts["failed"] += 1
            logger.info("youtube warm leg: queue failed for %s: %s", url[:60], exc)
            continue
        bucket = YOUTUBE_QUEUE_OUTCOME_COUNTER.get(str(answer), "")
        if not bucket:
            # An answer the chain does not define is not "queued": it is a row
            # nobody knows the fate of, and mixing it into `queued` is exactly
            # how this leg reported work that never happened.
            counts["failed"] += 1
            logger.info(
                "youtube warm leg: unknown queue answer %r for %s", answer, url[:60]
            )
            continue
        counts[bucket] += 1

    accounted = sum(counts[outcome] for outcome in _LEG_OUTCOME_KEYS)
    if accounted != counts["planned"]:
        # Cannot happen by construction (the loop assigns exactly one outcome
        # per examined row and `deferred` takes the rest) — if it ever does, the
        # counters are lying and that is worth an ERROR, not a wrong number.
        logger.error(
            "youtube warm leg: counters do not reconcile — planned=%d outcomes=%d %s",
            counts["planned"], accounted, counts,
        )
    logger.info(
        "youtube warm leg: planned=%d examined=%d deferred=%d already=%d "
        "captured=%d bytes=%d queued=%d dead=%d upstream=%d noprog=%d frozen=%d "
        "failed=%d paused=%d rate=%d inflight=%d fastonly=%d",
        counts["planned"], counts["examined"], counts["deferred"],
        counts["already"], counts["captured"], bytes_written,
        counts["queued"], counts["dead"],
        counts["upstream_unavailable"], counts["no_progressive"],
        counts["gate_frozen"], counts["failed"],
        counts["skipped_paused"], counts["skipped_rate_limited"],
        counts["skipped_inflight"], counts["skipped_fast_only"],
    )
    return counts



def _prune_pass_heads(plan_keys, youtube_ids, extra_keys=()) -> Tuple[int, int]:
    """One plan-scoped disk prune per pass, before any capture lands. Never raises.

    Owner order 2026-11-23: the disk must hold the newest eight of each
    (channel, platform), not every head a channel ever had. The keep sets ARE
    the plan: Twitch/Kick keys from `build_plan`, YouTube ids from the panel's
    rendered rows. A row past rank 8, expired or deduped out of the plan loses
    its head on the next pass; every reader of these tiers is disk-only, so a
    row planned again simply misses and is re-warmed.

    `extra_keys` are the rows the owner OPENED. They are exempt from the rank
    rule on purpose: the newest-8 promise is about which rows are warm, and a
    row the owner clicked has already been promoted by him. MEASURED
    2026-11-26: a head captured at 14:17 was gone by 14:50, so an open that
    relied on the plan alone lost exactly the rows it was supposed to keep.
    """
    from services.preview import prog_head, vod_head

    heads = 0
    freed = 0
    for prune, keep in (
        (vod_head.prune_vod_heads, set(plan_keys) | set(extra_keys or ())),
        (prog_head.prune_prog_heads, set(youtube_ids)),
    ):
        try:
            h, b = prune(keep)
            heads += h
            freed += b
        except Exception:  # noqa: BLE001 - one tier's failure is not the pass's
            logger.debug("vod warm refresh: disk prune failed", exc_info=True)
    return heads, freed


def run_pass(
    *,
    stop: Optional[threading.Event] = None,
    budget_s: float = PASS_BUDGET_SEC,
    saved_channels: Optional[Sequence[dict]] = None,
    resolve_phase: Optional[bool] = None,
    max_rows: Optional[int] = None,
    refresh_lists: bool = True,
    force_lists: bool = False,
) -> Dict[str, Any]:
    """One bounded, resumable slice of the refresh. Never raises.

    The channel VOD lists are refreshed FIRST (`refresh_channel_lists`, bounded
    to `LIST_REFRESH_MAX_PER_PASS` channels) because the plan can only be as
    fresh as the list it reads. `saved_channels` injected => the caller owns the
    list (the refresh is skipped; plan that list as given).

    Returns the pass summary (also stored in `_last_pass` and logged as ONE line
    so the pace is observable instead of invisible).
    """
    if not _pass_lock.acquire(blocking=False):
        return {"running": True}
    started = time.monotonic()
    try:
        from services import rate_budget
        from services.preview import upstream as upstream_verdicts
        from services.preview.vod_head import vod_head_status
        from services.user_activity import wait_until_idle

        list_refresh: Dict[str, Any] = {}
        youtube_input: Dict[str, Any] = {}
        if refresh_lists and saved_channels is None:
            list_refresh = refresh_channel_lists(stop=stop, force=force_lists)
            # LOCAL and network-free: rewrite each YouTube channel's plan input
            # from the archive index (the universe the grid's page is drawn
            # from). Runs AFTER the list refresh so the rows that fetch just
            # wrote are part of the union, and for EVERY channel — the bounded
            # refresh above only reaches `YOUTUBE_LIST_REFRESH_MAX_PER_PASS` of
            # them per tick, and a channel it could not reach (seeelbr's tab
            # answers 404) still has a page the viewer can click.
            youtube_input = refresh_youtube_plan_inputs()
        now = time.time()
        state = load_state()
        # Still-recording rows learned by an earlier pass: excluded from the plan
        # AND from the per-platform 8, so a live channel's completed VODs fill
        # the slots (see IN_PROGRESS_COOLDOWN_SEC).
        in_progress = _prune_in_progress(state.get("in_progress") or {}, now)
        # Rows nobody can warm (members-only YouTube, subscriber-only Twitch,
        # private/removed VOD) are OFF the plan, exactly like a still-recording
        # row: `skip_keys` drops them AND they do not spend one of the
        # `PLAN_PER_PLATFORM` slots, so the next warmable VOD fills it instead.
        # MEASURED 2026-11-11 (`tmp/cov-20261111-c.json`, 369 rows): 9 YouTube
        # members-only/removed rows and 17 Twitch subscriber-only rows were being
        # re-resolved every pass and priced as REAL MISSES by the coverage gate.
        terminal_keys = set(upstream_verdicts.unavailable_keys())
        # ONE state read serves both: `opened` is a key of the same file.
        opened = _prune_opened(state.get("opened") or {}, now)
        plan = build_plan(
            saved_channels,
            now=now,
            skip_keys=set(in_progress) | terminal_keys,
            opened=opened,
        )
        rows = plan["rows"]
        done = set(state.get("done") or [])
        dead = _prune_dead(state.get("dead") or {}, now)
        # Platforms whose gate refused DURING this pass: a refusal is the
        # platform's answer, not the row's, so the rest of that platform's rows
        # are skipped without being marked dead (see the row loop).
        gate_closed: set = set()
        stats = {
            "plan": len(rows),
            "plan_id": plan["plan_id"],
            "list_refresh": {
                "channels": list_refresh.get("channels", 0),
                "fetch_calls": list_refresh.get("fetch_calls", 0),
                "wrote_channels": list_refresh.get("wrote_channels", 0),
                "failed": len(list_refresh.get("failed") or []),
                "skipped_bound": list_refresh.get("skipped_bound", 0),
                # NAMED, not just counted: which channel platforms the
                # 4-extract YouTube ceiling pushed to the next tick.
                "deferred": list(list_refresh.get("deferred") or []),
                "persisted": bool(list_refresh.get("persisted")),
            },
            # The plan's YouTube INPUT, rewritten from the archive index this
            # pass (local, no platform request): `written` names the channels
            # whose `vodVideos` now hold the page the grid serves.
            "youtube_input": {
                "channels": youtube_input.get("channels", 0),
                "written": len(youtube_input.get("written") or []),
                "unchanged": youtube_input.get("unchanged", 0),
                "rows": youtube_input.get("rows", 0),
                "persisted": bool(youtube_input.get("persisted")),
            },
            "plan_expired": plan["stats"].get("expired", 0),
            # The SAME 120 rows, named: retention-deferred, never warmed this
            # pass, re-planned on the next one (`plan_outcome` -> "defer").
            "plan_deferred": len(plan.get("deferred") or []),
            "plan_beyond_rank": plan["stats"].get("beyond_rank", 0),
            "plan_opened": plan["stats"].get("opened", 0),
            "plan_in_progress": plan["stats"].get("in_progress", 0),
            "in_progress": 0,
            "in_progress_skipped": 0,
            "fresh_skipped": 0,
            "done_skipped": 0,
            "done_stale": 0,
            "dead_skipped": 0,
            "gate_closed_skipped": 0,
            "deferred": 0,
            "captured": 0,
            "failed": 0,
            "terminal": 0,
            "yielded": 0,
            "backoff_skipped": 0,
            "budget_stopped": 0,
            # head captures only: the number a fresh-head skip must keep at 0
            "network_calls": 0,
            "resolve_calls": 0,
            "resolve_refreshed": 0,
            "bytes": 0,
            # Owner order 2026-11-23: the head tiers must shed the rows the
            # plan dropped, and the pass has to say what it removed.
            "pruned_heads": 0,
            "pruned_bytes": 0,
            "by_platform": {"Twitch": 0, "Kick": 0},
            "ms": 0,
            "resumed_from": len(done),
            "pass_complete": False,
        }
        deadline = started + max(5.0, float(budget_s))
        cursor = 0

        # --- phase 0: the YouTube head FIRST (see YOUTUBE_LEG header) ---
        # WHY FIRST, MEASURED 2026-11-11: this leg used to run AFTER the whole
        # Twitch/Kick walk, inside the SAME `budget_s`. With `plan=314` rows at
        # 2-6 s a capture the walk consumed the pass and the leg got whatever was
        # left - after a boot, 20 minutes in, gaveta's NEWEST YouTube row
        # (`019XnNTDFBM`) still answered `ready:false head_mode:unknown` and
        # `/api/preview/warm/refresh` read `youtube: null` at `cursor=288/314`,
        # i.e. the leg had not executed once. The newest-8 contract measures
        # EVERY platform, so a platform must not queue behind another platform's
        # queue: the leg runs first inside its own declared ceiling and the walk
        # keeps the rest of the pass.
        leg_channels = saved_channels if saved_channels is not None else _settings_saved_channels()
        # ONE archive read: these rendered rows are both the YouTube leg's plan
        # and the YouTube keep set for the disk prune (`plan_youtube_rows` is
        # exactly this list sliced to the leg's row cap).
        rendered = youtube_rendered_rows(leg_channels, per_channel=PLAN_PER_PLATFORM)
        stats["pruned_heads"], stats["pruned_bytes"] = _prune_pass_heads(
            (row["key"] for row in rows),
            (row["vid"] for row in rendered["rows"]),
            extra_keys=set(opened),
        )
        stats["youtube"] = warm_youtube_rows(
            rendered["rows"][: youtube_leg_row_cap(leg_channels)],
            stop=stop,
            deadline=min(deadline, time.monotonic() + YOUTUBE_LEG_BUDGET_SEC),
        )

        for cursor, row in enumerate(rows, start=1):
            if stop is not None and stop.is_set():
                break
            if time.monotonic() >= deadline:
                break
            if max_rows is not None and (cursor - 1) >= max_rows:
                break
            key = row["key"]
            if row["platform"].lower() in gate_closed:
                # MEASURED 2026-11-08: a frozen Kick gate answered EIGHT rows in
                # the same second, each one marked `dead` with a 1 h cooldown and
                # none of them retried -- Kick warm coverage sat at 2/33 (6 %)
                # while the heads on disk aged past the 6 h floor. A gate
                # refusal is the PLATFORM's answer, not the row's, exactly like
                # the disk-budget refusal below: the rows stay retryable.
                stats["gate_closed_skipped"] += 1
                continue
            if key in in_progress:
                # Still recording (measured 2026-11-09: 4 of 8 newest Twitch rows
                # on a live channel). Its head may be on disk but its playlist can
                # never be stored, so a capture here buys nothing and the row is
                # NOT dead -- it becomes warmable the moment the stream ends.
                stats["in_progress_skipped"] += 1
                continue
            fresh, _age = head_is_fresh(row["platform"], row["vid"])
            if key in done and not fresh:
                # `done` IS A CLAIM FROM AN EARLIER PASS AND IT OUTLIVES THE DISK.
                # MEASURED 2026-11-12: the refresher's own pass read
                # `done_skipped: 295, captured: 0, bytes: 0` with `pass_complete:
                # true` while `/api/preview/warm/status?url=` answered the Kick
                # top-8 as 1/8 ready — and one `warm_vod_head_blocking` on a cold
                # Kick row captured 362 088 B in 2.8 s (budget 327 of 1 074 MB, so
                # nothing was refusing it). A head can leave the disk (the budget
                # trim, a data-root move, the 2026-11-04 tier deletion) or age
                # past `HEAD_REFRESH_AFTER_SEC` while the key stays in `done`, and
                # then the row is skipped for the lifetime of the state file: the
                # summary claims coverage the disk does not have. The SAME
                # predicate the fresh skip below uses answers this, so a row the
                # status route calls cold can never be counted as warm.
                done.discard(key)
                stats["done_stale"] += 1
            # ONE DECISION PER ROW. `plan_outcome` is the single door every plan
            # row goes through, so no row can be warmed AND skipped and a
            # retention-deferred row can never be captured by accident.
            label = plan_outcome(
                fresh=fresh, dead=key in dead, expired=bool(row.get("expired"))
            )
            if label == "defer":
                stats["deferred"] += 1
                continue
            if label == "skip":
                if fresh:
                    # The whole point of idempotence: a warm row costs a stat and
                    # a JSON read, never a request. Counted so the log can prove it.
                    stats["done_skipped" if key in done else "fresh_skipped"] += 1
                    done.add(key)
                else:
                    stats["dead_skipped"] += 1
                continue

            platform = row["platform"].lower()
            if rate_budget.in_backoff(platform):
                # A real 429 armed the ladder: warming through it is how a slow
                # warm becomes a 30 min kick_gate freeze.
                stats["backoff_skipped"] += 1
                continue
            wait_s = rate_budget.backoff_seconds(platform, "auto")
            if wait_s > 0 and not _nap(wait_s, stop):
                # A NAP THAT RAN OUT IS NOT THE END OF THE PASS (measured
                # 2026-11-15). This used to `break`, and the effect was total:
                # five days of passes read `yielded=2 captured=0 cursor=0/367`
                # while the disk held 77 of 392 heads — the walk abandoned its
                # whole plan after two rows every 300 s, so the 44 channel/
                # platform pairs whose top-8 were cold had never been reached
                # even once. The wait is a pacifier, not a verdict: move to the
                # NEXT row and let the deadline end the pass, which is what the
                # 420 s budget and the `deadline` check at the top of the loop
                # already do. Only `stop` (shutdown) ends a pass early.
                stats["yielded"] += 1
                if stop is not None and stop.is_set():
                    cursor -= 1
                    break
                continue
            if not wait_until_idle(
                quiet_sec=IDLE_QUIET_SEC, max_wait_s=IDLE_WAIT_SEC, stop=stop
            ):
                # Same correction as the nap above: `wait_until_idle` returning
                # False means the owner stayed busy for IDLE_WAIT_SEC (60 s), not
                # that the remaining rows stop mattering. Skipping the row keeps
                # the pass alive for the ones behind it, and the loop's own
                # deadline check still bounds the pass.
                stats["yielded"] += 1
                if stop is not None and stop.is_set():
                    cursor -= 1
                    break
                continue

            stats["network_calls"] += 1
            result = _capture(row)
            if result["ok"]:
                # Head bytes on disk. The OTHER half of a warm is the playlist.
                # The freshness rule (`vod_head._playlist_servable`) accepts an
                # open DVR-shaped body only when a caller certified the row as a
                # VOD and only inside `_VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC`, so
                # a row captured while STILL RECORDING does not get an infinite
                # warm: its playlist window stops being served once the bound
                # passes. The rows whose playlist still did not land at all give
                # the short in-progress cooldown, do NOT get marked dead, and do
                # NOT enter `done` (it becomes a normal row when the stream ends).
                #
                # A CLIP IS NEVER "STILL RECORDING" (2026-11-15). A clip is a
                # finished artifact: it has a signed variant URL and a fixed byte
                # length, and it has NO playlist segment to store — so
                # `playlist_age_sec` answers None for every clip that will ever
                # exist, and this branch read that None as "the broadcast is
                # still running". The cost was the whole clip warm: measured on
                # this box, 49 of one 120 s pass's rows were counted
                # `in_progress` and only 4 of 127 planned clips ever had a head on
                # disk, which is exactly why a clip click paid 3 439 ms / 3 443 ms
                # against 348 ms for the clips that happened to be warm. The clip
                # capture path (`_capture_clip`) already proved the head lands
                # (`head=True`, 6 of 6 in ~1 s each); what discarded it was
                # reading a VOD-only signal on a clip row.
                from services.preview.vod_head import playlist_age_sec

                is_clip_row = (
                    str(row.get("content_kind") or "").strip().lower() == "clip"
                )
                if not is_clip_row and playlist_age_sec(row["platform"], row["vid"]) is None:
                    stats["in_progress"] += 1
                    in_progress[key] = time.time()
                    _ledger({
                        "event": "capture", "platform": row["platform"],
                        "vid": row["vid"], "channel": row["channel"], "ok": True,
                        "in_progress": True, "ms": result["ms"],
                        "wait_s": round(wait_s, 1),
                    })
                    logger.info(
                        "vod warm refresh: %s %s (%s) is still recording — "
                        "skipped for %.0f min, not dead",
                        row["platform"], row["vid"], row["channel"],
                        IN_PROGRESS_COOLDOWN_SEC / 60.0,
                    )
                    _save_state({
                        "done": sorted(done),
                        "dead": dead,
                        "in_progress": in_progress,
                        "plan_id": plan["plan_id"],
                        "pass_started": state.get("pass_started") or now,
                        "updated": time.time(),
                    })
                    continue
                stats["captured"] += 1
                stats["by_platform"][row["platform"]] += 1
                done.add(key)
                if key in terminal_keys:
                    # The warm just REFUTED the verdict (membership lapsed, the
                    # re-upload landed): drop it now instead of trusting it for
                    # the rest of the week. Only read when the pass started with
                    # that key terminal, so a warm path pays no extra disk read.
                    upstream_verdicts.forget(row["platform"], row["vid"])
                    terminal_keys.discard(key)
                status = vod_head_status(row["url"], row["platform"])
                stats["bytes"] += int(status.get("bytes") or 0)
                _ledger({
                    "event": "capture", "platform": row["platform"],
                    "vid": row["vid"], "channel": row["channel"], "ok": True,
                    "ms": result["ms"], "bytes": int(status.get("bytes") or 0),
                    "wait_s": round(wait_s, 1),
                })
                logger.info(
                    "vod warm refresh: captured %s %s (%s) %d ms bytes=%d",
                    row["platform"], row["vid"], row["channel"],
                    result["ms"], int(status.get("bytes") or 0),
                )
            else:
                # A VERDICT ABOUT THE ROW IS NOT A FAILED ATTEMPT. The platform
                # answered "gone / private / subscriber-only", so the row is
                # persisted as terminal (7 d) instead of `dead` (1 h, then
                # forgotten and re-paid): it leaves the plan AND stops spending a
                # platform slot. Nothing is retried before the TTL expires.
                if _record_terminal(row, result):
                    stats["terminal"] += 1
                    _ledger({
                        "event": "capture", "platform": row["platform"],
                        "vid": row["vid"], "channel": row["channel"], "ok": False,
                        "ms": result.get("ms"), "error": result.get("error"),
                        "terminal": result.get("terminal"),
                        "wait_s": round(wait_s, 1),
                    })
                    _save_state({
                        "done": sorted(done),
                        "dead": dead,
                        "in_progress": in_progress,
                        "plan_id": plan["plan_id"],
                        "pass_started": state.get("pass_started") or now,
                        "updated": time.time(),
                    })
                    continue
                # A BUDGET refusal is the tier's answer, not the row's: the disk
                # has no room (or the free-space deficit shrank the budget), so
                # the pass STOPS instead of spending another token and instead of
                # remembering a cooldown the row does not deserve.
                if vod_head_status(row["url"], row["platform"]).get("reason") == "budget":
                    stats["budget_stopped"] += 1
                    cursor -= 1
                    logger.info(
                        "vod warm refresh: budget refused %s %s — pass stops here",
                        row["platform"], row["vid"],
                    )
                    break
                if str(result.get("error") or "").endswith("GateError"):
                    # A GATE refusal is the PLATFORM's answer, not the row's, for
                    # the same reason the budget refusal above is the tier's.
                    # Measured 2026-11-08 in `vod-warm-refresh.jsonl`: 63 Kick
                    # failures vs 12 successes, eight of them in the SAME second
                    # `KickGateError`, every one marked dead with a 1 h cooldown
                    # and never retried until it expired -- Kick warm coverage
                    # 2/33 (6 %) while the heads on disk aged past the 6 h floor.
                    platform_l = row["platform"].lower()
                    if platform_l not in gate_closed:
                        gate_closed.add(platform_l)
                        logger.info(
                            "vod warm refresh: %s gate closed (%s) — the rest of this "
                            "platform's rows are skipped, none marked dead",
                            row["platform"], result.get("error"),
                        )
                    stats["gate_closed_skipped"] += 1
                    _ledger({
                        "event": "capture", "platform": row["platform"],
                        "vid": row["vid"], "channel": row["channel"], "ok": False,
                        "ms": result["ms"], "error": result.get("error"),
                        "wait_s": round(wait_s, 1),
                    })
                    _save_state({
                        "done": sorted(done),
                        "dead": dead,
                        "in_progress": in_progress,
                        "plan_id": plan["plan_id"],
                        "pass_started": state.get("pass_started") or now,
                        "updated": time.time(),
                    })
                    continue
                stats["failed"] += 1
                dead[key] = time.time()
                _ledger({
                    "event": "capture", "platform": row["platform"],
                    "vid": row["vid"], "channel": row["channel"], "ok": False,
                    "ms": result["ms"], "error": result["error"],
                    "wait_s": round(wait_s, 1),
                })
                logger.info(
                    "vod warm refresh: failed %s %s (%s) %s",
                    row["platform"], row["vid"], row["channel"], result["error"],
                )
            _save_state({
                "done": sorted(done),
                "dead": dead,
                "in_progress": in_progress,
                "plan_id": plan["plan_id"],
                "pass_started": state.get("pass_started") or now,
                "updated": time.time(),
            })

        # Persist the progress even when the slice consumed rows without a
        # capture (fresh/done/dead skips): the next pass, or the next process,
        # resumes instead of re-walking.
        _save_state({
            "done": sorted(done),
            "dead": dead,
            "in_progress": in_progress,
            "plan_id": plan["plan_id"],
            "pass_started": state.get("pass_started") or now,
            "updated": time.time(),
        })

        # --- phase 2: keep the Twitch resolve hot for every planned row ---
        # `resolve_phase` is False in the detached daemon: `_VOD_PLAYBACK_CACHE`
        # is per-process and that process serves no sessions, so a resolve there
        # would be spent on nobody.
        do_resolve = _resolve_phase if resolve_phase is None else bool(resolve_phase)
        if do_resolve and (stop is None or not stop.is_set()) and time.monotonic() < deadline:
            pending = _cold_twitch_rows(rows)
            for row in pending[:RESOLVE_REFRESH_MAX_PER_PASS]:
                if (stop is not None and stop.is_set()) or time.monotonic() >= deadline:
                    break
                if rate_budget.in_backoff("twitch"):
                    break
                wait_s = rate_budget.backoff_seconds("twitch", "auto")
                if wait_s > 0 and not _nap(wait_s, stop):
                    stats["yielded"] += 1
                    break
                if not wait_until_idle(
                    quiet_sec=IDLE_QUIET_SEC, max_wait_s=IDLE_WAIT_SEC, stop=stop
                ):
                    stats["yielded"] += 1
                    break
                try:
                    stats["resolve_calls"] += 1
                    if _refresh_resolve(row):
                        stats["resolve_refreshed"] += 1
                except Exception as exc:  # noqa: BLE001 - best effort
                    logger.debug(
                        "vod warm refresh: resolve refresh failed %s: %s",
                        row["vid"], exc,
                    )

        # --- phase 2 used to end with the YouTube leg here ---
        # It runs FIRST now (phase 0, above): as the LAST phase it never got any
        # of the pass budget. Nothing else moved; `stats["youtube"]` is set in
        # phase 0 so the logged `yt=%s` line keeps its meaning.

        stats["pass_complete"] = cursor >= len(rows)
        if stats["pass_complete"]:
            done.clear()
            _save_state({"done": [], "dead": dead, "in_progress": in_progress,
                         "plan_id": "", "updated": time.time()})
        stats["ms"] = int((time.monotonic() - started) * 1000)
        stats["cursor"] = cursor
        logger.info(
            "vod warm refresh: %.1fs plan=%d (tw=%d kick=%d) floor=%.0fs "
            "lists=%d/%d wrote=%d list_failed=%d list_bound=%d expired=%d deferred=%d "
            "beyond_rank=%d opened=%d in_progress=%d/%d in_progress_skipped=%d fresh_skipped=%d "
            "captured=%d failed=%d "
            "terminal=%d yielded=%d "
            "backoff_skipped=%d budget_stopped=%d gate_closed=%d dead_skipped=%d "
            "done_skipped=%d done_stale=%d "
            "network_calls=%d resolve_calls=%d resolve_refreshed=%d wrote=%.1f MB "
            "pruned=%d/%.1f MB cursor=%d/%d "
            "resumed=%d id=%s yt=%s",
            stats["ms"] / 1000.0, stats["plan"],
            plan["stats"]["candidates"]["Twitch"], plan["stats"]["candidates"]["Kick"],
            HEAD_REFRESH_AFTER_SEC,
            stats["list_refresh"]["channels"], stats["list_refresh"]["fetch_calls"],
            stats["list_refresh"]["wrote_channels"], stats["list_refresh"]["failed"],
            stats["list_refresh"]["skipped_bound"], stats["plan_expired"],
            stats["plan_deferred"], stats["plan_beyond_rank"],
            stats["plan_opened"],
            stats["plan_in_progress"], stats["in_progress"],
            stats["in_progress_skipped"],
            stats["fresh_skipped"], stats["captured"], stats["failed"],
            stats["terminal"],
            stats["yielded"], stats["backoff_skipped"], stats["budget_stopped"],
            stats["gate_closed_skipped"], stats["dead_skipped"],
            stats["done_skipped"], stats["done_stale"],
            stats["network_calls"],
            stats["resolve_calls"], stats["resolve_refreshed"],
            stats["bytes"] / 1e6, stats["pruned_heads"], stats["pruned_bytes"] / 1e6,
            cursor, len(rows),
            stats["resumed_from"], stats["plan_id"],
            stats.get("youtube") or {},
        )
        _last_pass.clear()
        _last_pass.update(stats)
        return stats
    except Exception:  # noqa: BLE001 - the loop must survive any pass
        global _last_error
        _last_error = traceback.format_exc()[-2000:]
        logger.info("vod warm refresh: pass crashed", exc_info=True)
        return {"error": "crash"}
    finally:
        # A pass ENDED, however it ended. This is where the cadence is stamped:
        # a pass that returns early (empty plan, budget stop, crash) still moved
        # the clock, and the loop's interval reads it across boots.
        try:
            _save_state({"last_pass_at": time.time()})
        except Exception:  # noqa: BLE001 - a lost stamp is a cadence reset, not a failure
            logger.debug("vod warm refresh: cadence stamp skipped", exc_info=True)
        _pass_lock.release()


def _cold_twitch_rows(rows: Sequence[dict]) -> List[dict]:
    """Every Twitch plan row whose click would still have to resolve.

    MEASURED 2026-11-12 on this box: of the 77 contract rows answering
    `ready && seconds>=5 == false`, 52 were Twitch rows with a warm HEAD and no
    playback cache. The phase-2 selection (`one row per channel`, then
    `[:RESOLVE_REFRESH_MAX_PER_PASS]`) kept exactly the 20 rows at the front of
    the same list every pass: those 20 were cached, so `_refresh_resolve`
    returned `False` for free, and slot 20 was where the session half of the
    plan stopped existing — ranks 1..7 of every channel were never resolved by
    anything but a click.

    The list is ALL Twitch plan rows in rank order with the CACHED ones removed,
    so a pass spends its `RESOLVE_REFRESH_MAX_PER_PASS` on rows that need a
    resolve, and the set rotates as they land: nothing is re-served and no rank
    is starved.
    """
    from services.twitch_gql_service import vod_playback_is_cached

    order: List[dict] = []
    seen: set = set()
    for row in sorted(rows, key=_started_ts, reverse=True):
        if row["platform"] != "Twitch":
            continue
        url = str(row.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        try:
            if vod_playback_is_cached(url):
                continue
        except Exception as _swallowed:  # noqa: BLE001 - an unreadable cache is a cold cache
            logger.debug("cache probe unreadable, treating as cold: %s", _swallowed)
        order.append(row)
    return order


# --- lifecycle ---------------------------------------------------------------

def _loop(stop: threading.Event) -> None:
    if stop.wait(START_DELAY_SEC):
        return
    last = load_state().get("last_pass_at")
    if isinstance(last, (int, float)):
        left = float(last) + TICK_SEC - time.time()
        if left > 0 and stop.wait(min(left, TICK_SEC)):
            return
    while not stop.is_set():
        try:
            run_pass(stop=stop)
        except Exception:  # noqa: BLE001 - a pass must never kill the loop
            logger.debug("vod warm refresh: pass raised", exc_info=True)
        if stop.wait(TICK_SEC):
            return


def start(resolve_phase: bool = True) -> bool:
    """Start the refresher thread once. True when this call started it.

    Idempotent by design: the app's lifespan and the detached background daemon
    both call it, and only one of them is running at a time.
    """
    global _thread, _stop, _resolve_phase
    with _lifecycle_lock:
        if _thread is not None and _thread.is_alive():
            return False
        _resolve_phase = bool(resolve_phase)
        _stop = threading.Event()
        _thread = threading.Thread(
            target=_loop, args=(_stop,), name="vod-warm-refresher", daemon=True
        )
        _thread.start()
        logger.info("vod warm refresh: started (tick %.0fs)", TICK_SEC)
        return True


def stop(timeout: float = 2.0) -> None:
    """Stop the loop (a capture already in flight finishes on its own thread)."""
    global _thread, _stop
    with _lifecycle_lock:
        thread, stop_event = _thread, _stop
        _thread = None
        _stop = None
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def running() -> bool:
    return bool(_thread is not None and _thread.is_alive())


# How long a queued operator pass waits for the in-flight one before giving up.
# Bounded so a wedged pass cannot leave threads parked forever, long enough to
# outlast a full periodic tick (PASS_BUDGET_SEC 420 + list refresh).
_RUN_NOW_JOIN_SEC = 900.0


def run_now(force: bool = False) -> Dict[str, Any]:
    """Kick one pass on its own thread (the operator/probe entry point).

    `force` re-fetches every channel list instead of trusting the TTL. Without
    it this entry point is a no-op for the thing an operator runs it FOR: a list
    that is 29 minutes old is "fresh" by the 1800 s TTL, so a re-scan triggered
    by hand skipped 9 of 18 lists (measured 2026-11-10) and answered `wrote=0`
    while the caller believed it had refreshed. A forced pass is how a stale
    list is repaired ON DEMAND instead of by waiting out the TTL.
    """
    # NO EARLY REFUSAL. This used to answer `{"running": True, "last": ...}` and
    # return without queueing anything when a pass happened to be in flight —
    # which is exactly when an operator presses the button. The `queued` promise
    # is kept by `_run` below, which waits for the lock instead of asking once.
    def _run() -> None:
        # A QUEUED PASS IS A PROMISE, NOT A WISH. `run_pass` takes the pass lock
        # non-blockingly and returns `{"running": True}` when it cannot — so a
        # pass queued while the periodic tick was mid-flight was DROPPED, and the
        # caller who asked for `?force=1` got `{"queued": true}` and nothing
        # happened. Measured 2026-11-10 11:15Z: the forced pass answered
        # `lists=0/0` because it never ran at all. Wait (bounded) for the lock
        # instead of asking for it once.
        deadline = time.monotonic() + _RUN_NOW_JOIN_SEC
        while time.monotonic() < deadline:
            # The PASS LOCK is what says "a pass is in progress" — `running()`
            # only answers whether the periodic LOOP thread is alive, which is a
            # different question (the loop is idle between ticks while a pass it
            # started is still going).
            if _pass_lock.acquire(blocking=False):
                _pass_lock.release()
                result = run_pass(force_lists=force)
                # A pass that only reported `{"running": True}` did not run: the
                # lock was taken in the window between the probe and the call.
                if not (isinstance(result, dict) and set(result) == {"running"}):
                    return
            time.sleep(1.0)
        logger.info(
            "vod warm refresh: a queued pass gave up after %.0f s (another pass never ended)",
            _RUN_NOW_JOIN_SEC,
        )

    threading.Thread(target=_run, name="vod-warm-refresh-now", daemon=True).start()
    return {"running": True, "queued": True}


def status() -> Dict[str, Any]:
    """Loop state + last pass summary + the current plan's size. No network."""
    plan = build_plan()
    state = load_state()
    return {
        "running": running(),
        "last_pass": dict(_last_pass),
        "last_error": _last_error[-600:] if _last_error else "",
        "pass_pending": len(state.get("done") or []),
        "plan": plan["stats"],
        "plan_id": plan["plan_id"],
        "constants": {
            "plan_per_platform": PLAN_PER_PLATFORM,
            "head_refresh_after_s": HEAD_REFRESH_AFTER_SEC,
            "resolve_refresh_after_s": RESOLVE_REFRESH_AFTER_SEC,
            "resolve_refresh_max_per_pass": RESOLVE_REFRESH_MAX_PER_PASS,
            "tick_s": TICK_SEC,
            "pass_budget_s": PASS_BUDGET_SEC,
            "youtube_head_refresh_after_s": YOUTUBE_HEAD_REFRESH_AFTER_SEC,
            "youtube_leg_warm_max_rows": YOUTUBE_LEG_WARM_MAX_ROWS,
            "youtube_leg_warm_max_bytes": YOUTUBE_LEG_WARM_MAX_BYTES,
            "youtube_leg_warm_min_window_s": YOUTUBE_LEG_WARM_MIN_WINDOW_SEC,
            "failed_cooldown_s": FAILED_COOLDOWN_SEC,
            "in_progress_cooldown_s": IN_PROGRESS_COOLDOWN_SEC,
            "list_refresh_after_s": LIST_REFRESH_AFTER_SEC,
            "list_refresh_max_per_pass": LIST_REFRESH_MAX_PER_PASS,
            "list_refresh_fetch_limit": LIST_REFRESH_FETCH_LIMIT,
            "vod_retention_days": dict(PLATFORM_VOD_RETENTION_DAYS),
            # The opened map's declared caps (openings the plan must respect).
            "opened_ttl_s": OPENED_TTL_SEC,
            "opened_max": OPENED_MAX,
        },
    }


# The pure predicates that used to be asserted HERE at import time live in
# `backend/tests/test_warm_plan_outcome_law.py` now: a module-level assert is a
# test that dies at import and takes the API with it (measured 2026-11-12, a
# half-landed edit answered `NameError: same_warm_stream` and uvicorn could not
# boot for as long as it was on disk).
