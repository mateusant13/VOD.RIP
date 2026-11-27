"""YouTube progressive-head cache: `ftyp`+`moov`+opening media on disk.

The progressive preview points a `<video>` at googlevideo and the first thing the
browser needs is the container index (`moov`). On a multi-hour VOD that index
ends at 8.4 MB (measured 2026-10-21, `k3gYX1c0wKI`), so the warm downloads the
head once and every later click answers `loadedmetadata` from disk. This module
owns that cache end to end:

* where the heads live and how they are named (`_prog_head_dir`,
  `_prog_head_paths`), their TTL and their disk budget (`_prog_head_lookup`,
  `_prog_head_enforce_budget`);
* the box walk that decides how much of the head is worth keeping
  (`_prog_head_target`) and the `Range` arithmetic that serves it
  (`_prog_head_range`);
* the warm itself (`kickoff_youtube_prog_head_warm` / `_youtube_prog_head_warm`);
* the DASH head for videos that have NO muxed progressive tier, where the head
  is muxed locally (`needs_dash_head` / `dash_pair` / `_dash_head_warm`);
* the `hls_only` class for videos whose ONLY muxed rows are HLS PLAYBACK
  PLAYLISTS: there is no file to prefix, so the warm stores the media playlist
  in the store the CLICK reads (`_head_tier` -> `kind="hls"` -> `_hls_head_warm`);
* the response that splices the cached head into the live upstream
  (`_try_prog_head_proxy`).

DASH HEAD CEILINGS (owner 2026-11-10, "assume the box is 10x weaker than it
looks"), declared BEFORE the run and measured ON it:

* seconds of media: `_DASH_HEAD_SEC` = 7 s (inside the 6-8 s contract band);
* upstream streams per row: TWO (one video-only, one audio-only), fed through ONE
  ffmpeg - never a second resolve and never a whole-video download;
* bytes per head: `_DASH_HEAD_MAX_BYTES` = 12 MiB, floor `_DASH_HEAD_MIN_BYTES` =
  32 KiB. MEASURED 2026-11-10 (`VfJedNCmmIU`, real ladder): 127 457 B for 7.03 s
  muxed from the 144p H.264 tier + itag-140 audio - 1 % of the ceiling;
* wall clock per row: `_DASH_HEAD_DEADLINE_S` = 60 s. MEASURED 2026-11-10: the
  whole production step was 1.61 s (range fetch 0.83 s + 0.09 s, ffmpeg mux
  1.08 s), so the ceiling only fires on a link that has stopped moving.

`_budget_allows` / `_enforce_dir_budget` / `_make_room` own the disk ceiling
exactly as they do for the progressive head.

The dependency is one-way: `session.py` imports this module, never the reverse
(`PreviewSession` is a TYPE_CHECKING import only). What the moving code needed
from the session layer — the format/variant pickers, the cookie merge, the
upstream opener, the active-height probe — arrives as the frozen
`ProgHeadDeps` bundle built by `session._prog_head_deps()`. `preview_root` comes
from `_state`, and `_prog_head_dir` / `_PROG_HEAD_MAX_BYTES` are read here, so
tests that pin the root or the budget patch THIS module.

Extracted verbatim from `services/preview/session.py` (report.md #7).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from services.disk_hygiene import CACHE_MIN_FREE_BYTES, cache_free_deficit
from services.preview._state import (
    _YOUTUBE_WARM_INFLIGHT,
    _YOUTUBE_WARM_LOCK,
    preview_root,
)
from services import hidden_spawn

if TYPE_CHECKING:  # session.py imports this module; never the other way round.
    from services.preview.session import PreviewSession

logger = logging.getLogger(__name__)


def _bot_gate_paused() -> bool:
    """Is the YouTube bot-gate pause armed RIGHT NOW?

    The pause lives in `services.preview.warm` and is a monotonic timestamp that
    `warm` arms and clears as it learns. Importing it by value froze this module's
    copy at import time — MEASURED 2026-11-12: every one of 24 planned rows in the
    leg answered `gate` while `warm`'s own pool answered `paused=0` and captured
    normally, because `prog_head` was still reading the value it snapshotted hours
    earlier. One read of the live attribute, or the pause is a coin flip.
    """
    from services.preview import warm as _warm

    return time.monotonic() < float(getattr(_warm, "_warm_bot_gate_pause_until", 0.0))


def _note_soft_neg(exc: BaseException) -> None:
    """Feed this row's failure into `warm`'s ONE bot-gate policy.

    Not a local pause: `_note_soft_neg_failure` counts consecutive gate-like
    soft-negatives and arms the shared flag on the third, exactly as the warm
    passes do. A single row's soft-negative is not a bot gate.
    """
    from services.preview.warm import _note_soft_neg_failure

    _note_soft_neg_failure(exc)


@dataclass(frozen=True)
class ProgHeadDeps:
    """The session-layer callables the warm and proxy paths borrow.

    Every one of these lives in `session.py` above this module's place in the
    import order, so they are injected instead of imported: the only alternative
    would be `import services.preview.session` from here, which is the cycle
    this extraction exists to avoid.
    """

    resolve_stream_info: Callable[..., Tuple]
    progressive_variants: Callable[[dict], List[dict]]
    pick_variant_by_height: Callable[[List[Tuple[int, str]], int], Optional[str]]
    merge_cookies: Callable[[dict, str], dict]
    total_from_content_range: Callable[[str], Optional[int]]
    open_upstream: Callable[..., object]
    active_height: Callable[["PreviewSession"], int]


def _prog_head_dir() -> Path:
    return preview_root() / "prog_head"


# --- the head directory's listing, shared by every probe ---------------------
# Same defect and same fix as vod_head._vod_head_names (measured 2026-11-10,
# watcher dm-d861d47dcd1f2ffea712): this dir held 547 entries and every
# `warm/status` probe globbed it, so one YouTube probe cost 278 disk operations
# in 8 ms — the client asks before every click. One listing serves every probe
# inside the window; a write in this process invalidates it so a fresh head is
# visible on the next probe, and the TTL only bounds a cross-process writer.
#
# THE TTL IS A CROSS-PROCESS BOUND, SO IT MUST SURVIVE ONE WARM PASS, NOT ONE
# PROBE. MEASURED 2026-11-16 (watcher dm-af56d83727176c82fcdc): the directory
# held 1 415 entries and one `scandir` costs 1.5-2.3 ms on this box, while a
# `vod warm refresh` pass runs 45-121 s and probes one row at a time through
# `age() -> prog_head_status -> _best_prog_head -> _prog_head_matching`. At 2 s
# that is 22-60 re-listings of 1 415 names per pass, every 5 minutes, for a
# window in which nothing but this process writes. Every head-write path calls
# `invalidate_prog_head_index()` (the TODO that the docstring above promised),
# so the freshness the 2 s bought is already guaranteed in-process.
_PROG_INDEX_TTL_SEC = 30.0
_prog_index_lock = threading.Lock()
_prog_index_cache: dict = {"at": 0.0, "dir": None, "names": (), "match": {}}


def invalidate_prog_head_index() -> None:
    """Forget the cached listing; the next probe re-reads the directory."""
    with _prog_index_lock:
        _prog_index_cache["at"] = 0.0
        _prog_index_cache["match"] = {}


def _prog_head_names() -> tuple:
    """The directory's entry NAMES (no glob, no stat), from a short index.

    Keyed by the directory PATH, not just by time: a re-pointed root (a test
    fixture, a second profile) must never read the previous root's names — that
    made `_best_prog_head` answer None for a head that was on disk.
    """
    directory = _prog_head_dir()
    key = str(directory)
    with _prog_index_lock:
        if (
            _prog_index_cache["names"]
            and _prog_index_cache.get("dir") == key
            and time.time() - float(_prog_index_cache["at"]) < _PROG_INDEX_TTL_SEC
        ):
            return _prog_index_cache["names"]
    try:
        with os.scandir(directory) as it:
            names = tuple(e.name for e in it)
    except OSError:
        names = ()
    with _prog_index_lock:
        _prog_index_cache.update(at=time.time(), names=names, dir=key, match={})
    return names


def _prog_head_matching(prefix: str, suffix: str) -> list:
    """Names starting with *prefix* and ending with *suffix* (no stat).

    The filtered set is memoised for the life of ONE listing: a warm pass probes
    624 rows against a 1 415-entry directory, and each row asks for the same
    prefixes with different suffixes (`.json` in `_best_prog_head`, `.noprog.json`
    and `.hls.json` in the verdict probes). Without the memo every row re-walked
    all 1 415 names once per suffix. The value is bound to the listing TUPLE by
    identity, so a refresh (or `invalidate_prog_head_index`) drops it with the
    names it was derived from.
    """
    names = _prog_head_names()
    key = (prefix, suffix)
    with _prog_index_lock:
        cached = _prog_index_cache["match"].get(key)
        if cached is not None and cached[0] is names:
            return list(cached[1])
    matched = tuple(n for n in names if n.startswith(prefix) and n.endswith(suffix))
    with _prog_index_lock:
        if _prog_index_cache["names"] is names:
            _prog_index_cache["match"][key] = (names, matched)
    return list(matched)

# A 2 MiB head is ~20-35 s of 360p: enough for instant start + early playback.
# It is NOT enough to answer `loadedmetadata`, which is the number the person
# actually feels - see _PROG_HEAD_MAX_FILE_BYTES.
_PROG_HEAD_BYTES = 2 * 1024 * 1024
# Ceiling while chasing a leading `moov`. Measured 2026-10-21 on a 7.5 h YouTube
# VOD (k3gYX1c0wKI): ftyp 24 B, then `moov` 8,407,304 B ending at 8,407,328 —
# so a browser pointed at the raw stream cannot answer `loadedmetadata` before
# it has pulled 8.4 MB, which is 8.0 s at the 1.9 MB/s this box got through the
# app's own proxy. The fixed 2 MiB head therefore cut off 6.4 MB short of the
# index it exists to deliver, and every progressive preview paid that 8 s.
# The cap stays bounded because a `moov` in a trailer (mdat first) must NOT be
# chased: that would download the whole VOD to reach the index. In that case the
# box walk below decides immediately and the 2 MiB playback head is kept.
_PROG_HEAD_MAX_FILE_BYTES = 64 * 1024 * 1024
# How many SECONDS of media the head must cover. The owner's contract is
# "first 5-8 seconds play instantly"; 6 s sits in the middle, so a bitrate
# estimate that is 20 % off still lands inside [5, 8]. The byte target is
# derived from the resolved variant (`_head_bytes_target`), not guessed.
_HEAD_TARGET_SEC = 6.0
# Global sanity bound (owner decision 2026-11-08): no head may cover more than
# 30 s of media. A mis-derived byte target (a bogus duration, a broken
# Content-Range) then fails to reach the playback floor and the warm refuses,
# instead of caching a minute of the VOD.
_HEAD_MAX_SEC = 30.0
# Below this the head is useless for instant start; derived so a future
# _PROG_HEAD_BYTES reduction can't silently self-delete every warm. It is also
# the FLOOR of the byte target, which is why it is 256 KiB and not 2 MiB: at a
# 512 kbit/s 360p tier the 6 s target is ~384 KB, and a 512 KiB floor would
# have stretched the head to 8.2 s — outside the [5, 8] contract.
_PROG_HEAD_MIN_BYTES = _PROG_HEAD_BYTES // 8
# A DASH head is a COMPLETE muxed file (`ftyp`+`moov`+`_DASH_HEAD_SEC` of
# video+audio), not a byte-slice of a multi-hour progressive file, so the 256 KiB
# progressive floor measures nothing about it. MEASURED 2026-11-10
# (`VfJedNCmmIU`, avc1 ladder + itag-140 audio, 7 s): a 360p head is 142 669 B
# and a 480p one 155 334 B — both were dropped by the progressive floor before
# this constant existed. 32 KiB still rejects a truncated or empty mux (ffmpeg's
# empty MP4 output is ~1 KB) while letting the smallest real head through.
_DASH_HEAD_MIN_BYTES = 32 * 1024


def _head_min_bytes(meta: dict) -> int:
    """The size floor that applies to ONE head, decided by what wrote it."""
    return _DASH_HEAD_MIN_BYTES if meta.get("dash_mux") else _PROG_HEAD_MIN_BYTES

# Sized for ONE FLEET PASS, not a demo. The order is 45 channels x 3 platforms x
# 8 newest = up to 1 080 heads, of which THIS tier holds the YouTube share: the
# 360 YouTube heads (45 x 8). Twitch/Kick heads live in `vod_head`
# (`_VOD_HEAD_MAX_BYTES`), some ~360 KB each. Measured 2026-11-08 on this box's
# tier: 74 heads / 277.1 MB -> mean 3.74 MB (median 2.11, p75 7.02, max 13.4 —
# the moov chase is what pulls the tail up). 360 heads at the mean = 1.35 GB,
# at p75 = 2.53 GB, and every one of them at the observed max = 4.82 GB.
# 6 GiB covers the p75 pass 2.4x over and the all-max pass 1.25x over, so a
# fleet pass does not evict itself; the worst case is still 47 GB clear of the
# volume floor (H: 53.7 GB free, `CACHE_MIN_FREE_BYTES` 2 GB), and the
# free-space shrink inside `_budget_limit` remains the real guard when the disk
# is tighter than that. LRU eviction (`_make_room`) keeps the newest-8 of the
# channel in view landing when the tier IS full, instead of refusing them.
_PROG_HEAD_MAX_BYTES = 6 * 1024 * 1024 * 1024
# SERVING validity — NOT a refresh clock. A cached head is the byte prefix of ONE
# uploaded file, and that file's `clen`/`lmt` are stable for as long as the video
# exists; `_prog_head_stale_reason` re-checks BOTH against the live entry on every
# splice and drops the head when they disagree, so an old head that still matches
# its incarnation plays from disk and an old head that does not is never served.
# MEASURED 2026-11-12 with this at 86 400 s: 146 of the 337 heads on this box
# (511.7 MB) had aged out of `_prog_head_lookup` while their own meta still read
# `head_seconds: 6.0`, so `/api/preview/warm/status` answered `ready=false` for
# rows whose click serves from disk — YouTube's newest-8 read 31/80 (39 %) by the
# park's own gate against 64/105 on the plan's universe, and every pass re-queued
# the same 34 rows. The REFRESH clock is `YOUTUBE_HEAD_REFRESH_AFTER_SEC` in
# `warm_refresher`; this number only bounds how long an unmatched head may sit in
# the tier before the LRU eviction owns it.
_PROG_HEAD_TTL_SEC = 7 * 86400
_PROG_HEAD_MIN_EVICT_AGE_SEC = 180
# Floor of the SECOND eviction pass — the one that runs only when the grace
# window cannot free enough. Measured 2026-11-08 on this box: a tier whose every
# head was younger than the 180 s grace window (i.e. one fleet pass in flight)
# answered `_budget_allows(need=3MB)` = False with 277.1 MB of perfectly
# evictable heads on disk, and the fresh head was refused with
# `reason="budget"`. One pass over 1 080 heads takes ~45 min, so a pass fresh
# enough to hit that state is a pass still filling the tier — refusing there is
# exactly backwards. A cached head is read ONCE, off local disk, when a player
# starts: a few MB, well under 2 s. 30 s is 15x that, so a head this old is not
# being read by anyone and the oldest of them may die for the newest one. Younger
# than that is a `.part` rename in progress, never a candidate.
_PROG_HEAD_HARD_EVICT_AGE_SEC = 30
# Wall-clock cap for ONE head download. The per-read timeout (10, 30) only
# bounds a single recv — a CDN trickle (0.00B/s crawling, observed on this
# IP) delivers bytes often enough to never trip it and pins one of the 2
# GESTURE_WARM_EXECUTOR workers for 27+ min. The head can now be as large as a
# leading moov (8.4 MB measured) instead of a fixed 2 MiB, and the ceiling is
# 64 MB: at the 1.9 MB/s this box measured through its own proxy that is 34 s,
# with 90 s leaving room for a link ten times slower. Exceeded = the warm gives
# up (worker freed, cache miss) rather than download for minutes.
_PROG_HEAD_STALL_S = 90.0
# How long the head stream waits for a splice opened in parallel with it. The
# head itself is small (8 MB measured) and the open is a HEAD-ish round trip, so
# a splice that has not opened by then is not coming; failing beats hanging a
# response that the player is already buffering.
_PROG_HEAD_SPLICE_JOIN_S = 30.0
# Top-level boxes that may precede a leading `moov` without meaning "the index
# is a trailer". Anything else (mdat in particular) settles the question at once.
_PROG_HEAD_PRELUDE_BOXES = (b"ftyp", b"styp", b"free", b"skip", b"wide")


def _prog_head_target(buf: bytes) -> Tuple[Optional[int], bool]:
    """How many leading bytes a browser needs before it can answer `loadedmetadata`.

    Returns ``(end_of_leading_moov, decided)``:

    * ``(N, True)``  — the leading boxes end with a complete `moov` at byte N.
      Everything before N is what the player must have before first frame.
    * ``(None, True)`` — a box other than the prelude appears first (`mdat`), so
      the index is a trailer. Chasing it would mean downloading the whole VOD,
      so the caller stops at the small playback head instead.
    * ``(None, False)`` — the prefix is still inside a box; read more.

    Pure on purpose: the warm loop below makes a network decision from it, and a
    wrong answer here either truncates the index it exists to deliver (the bug
    measured on 2026-10-21) or downloads gigabytes to reach a trailer.
    """
    off = 0
    while True:
        if off + 8 > len(buf):
            return None, False
        size = int.from_bytes(buf[off : off + 4], "big")
        box = buf[off + 4 : off + 8]
        header = 8
        if size == 1:
            if off + 16 > len(buf):
                return None, False
            size = int.from_bytes(buf[off + 8 : off + 16], "big")
            header = 16
        elif size == 0:
            # "box runs to EOF" - no usable index to bound the head with.
            return None, True
        if size < header:
            return None, True
        end = off + size
        if box == b"moov":
            if end > len(buf):
                return None, False
            return end, True
        if box not in _PROG_HEAD_PRELUDE_BOXES:
            return None, True
        if end > len(buf):
            return None, False
        off = end


def _head_bytes_per_sec(fmt: dict, total_bytes: int, duration_sec: float) -> float:
    """Media bytes per second of the picked variant — the head's yardstick.

    `total/duration` wins when both are known: it is the stream's own size, so
    it carries no unit ambiguity. Otherwise the variant's declared rate is
    used, with the two encodings it appears in (`bitrate`/`bandwidth` in bit/s,
    yt-dlp's `tbr` in kbit/s). 0.0 means "unknown" and the caller falls back to
    the historical fixed head.
    """
    total = int(total_bytes or 0)
    duration = float(duration_sec or 0)
    if total > 0 and duration > 0:
        return total / duration
    for key in ("bitrate", "average_bitrate", "bandwidth"):
        try:
            rate = float(fmt.get(key) or 0)
        except (TypeError, ValueError):
            rate = 0.0
        if rate > 0:
            return rate / 8.0
    try:
        tbr = float(fmt.get("tbr") or 0) * 1000.0  # yt-dlp reports kbit/s
    except (TypeError, ValueError):
        tbr = 0.0
    return tbr / 8.0 if tbr > 0 else 0.0


def _head_bytes_target(index_end: int, bytes_per_sec: float) -> int:
    """Bytes to keep: the container index plus `_HEAD_TARGET_SEC` of media.

    Clamped to `[_PROG_HEAD_MIN_BYTES, _PROG_HEAD_MAX_FILE_BYTES]`. The floor is
    a playback minimum, the ceiling is the same per-file bound the moov chase
    already had; `index_end` is never truncated (an incomplete index is what
    this cache exists to avoid).
    """
    extra = int(bytes_per_sec * _HEAD_TARGET_SEC) if bytes_per_sec > 0 else _PROG_HEAD_BYTES
    need = max(0, int(index_end)) + extra
    need = max(_PROG_HEAD_MIN_BYTES, min(_PROG_HEAD_MAX_FILE_BYTES, need))
    if bytes_per_sec > 0:
        # `seconds <= _HEAD_MAX_SEC` beats the playback floor: a floor-sized head
        # that would cover more than the sanity bound is not a head at all, and
        # the warm's own minimum check then refuses it.
        need = min(need, max(0, int(index_end)) + int(bytes_per_sec * _HEAD_MAX_SEC))
    return need
assert _head_bytes_target(0, 62500.0) == int(62500.0 * _HEAD_TARGET_SEC)
assert _head_bytes_target(0, 0.0) == _PROG_HEAD_BYTES  # unknown rate → old fixed head
assert _head_bytes_target(9_000_000, 62500.0) == 9_000_000 + int(62500.0 * 6)
assert _head_bytes_target(0, 1e-3) == 0  # 30 s bound: nothing worth caching
assert _head_bytes_target(9_000_000, 1e-3) == 9_000_000  # the index is never cut
assert _head_bytes_target(0, 1e9) == _PROG_HEAD_MAX_FILE_BYTES  # ceiling wins


def _prog_head_paths(video_id: str, height: int) -> Tuple[Path, Path]:
    base = _prog_head_dir() / f"{video_id}_{height}"
    return base.with_suffix(".bin"), base.with_suffix(".json")


#: How long a "this video has no progressive tier" verdict is trusted. Six hours
#: matches the warm dead-mark TTL: long enough that a leg does not re-resolve the
#: same HLS-only row every pass, short enough that a re-upload is noticed same day.
_NO_PROGRESSIVE_TTL_SEC = 6 * 3600.0


def _no_prog_path(video_id: str, height: int) -> Path:
    return _prog_head_dir() / f"{video_id}_{int(height or 0)}.noprog.json"


def note_no_progressive_tier(video_id: str, height: int) -> None:
    """Record that *video_id* resolved with no MUXED progressive variant.

    MEASURED 2026-11-09 (`gaveta`, rows `KpkSfVkmZ7Y`/`4GqMGQx8_mk`): the resolve
    answered 8 formats and not one of them muxed, so ``progressive_variants`` was
    empty and the warm logged `no muxed tier` and returned. Nothing was written, so
    the next pass resolved the row again and the warm-status route kept saying
    `ready=False` - a row that can NEVER be head-warmed was indistinguishable from a
    row that had simply not been warmed yet, and the leg re-queued it forever.
    """
    try:
        # A VERDICT MUST NEVER CONTRADICT BYTES. MEASURED 2026-11-10 (Main): the
        # live tier carried `VfJedNCmmIU_360.bin` (10,123,077 B, 6.0 s, captured
        # 2026-11-09 16:15) and a later resolve wrote `VfJedNCmmIU_360.noprog.json`
        # at 16:41 — from then on the row read as a class its own head disproves,
        # and the leg stopped warming a video it had already warmed. A "nothing to
        # capture" verdict on a (video, height) that holds a usable head is not a
        # class, it is a contradiction; refuse to write it.
        height_key = int(height or 0) or 360
        if _prog_head_lookup(video_id, height_key) or _prog_head_status(video_id):
            logger.debug(
                "prog head: not recording a no-progressive verdict for %s h=%d — "
                "a head is on disk", video_id, height_key,
            )
            return
        path = _no_prog_path(video_id, height)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"ts": time.time(), "reason": "no_muxed_progressive"}),
            encoding="utf-8",
        )
    except OSError:
        logger.debug("prog head: could not record no-progressive verdict", exc_info=True)


def no_progressive_tier(video_id: str, height: int) -> bool:
    """True when a recent resolve found no muxed progressive tier for this video."""
    try:
        path = _no_prog_path(video_id, height)
        if not path.is_file():
            return False
        body = json.loads(path.read_text(encoding="utf-8"))
        age = time.time() - float(body.get("ts") or 0)
        if age >= _NO_PROGRESSIVE_TTL_SEC:
            path.unlink(missing_ok=True)
            return False
        return True
    except Exception:  # noqa: BLE001 - a predicate must never raise
        return False


# --- the `hls_only` class: muxed media that only lives behind an M3U8 -------
#
# WHY (brief `local://brief-hls-only.md`): a YouTube VOD can answer MUXED rows that
# are all `m3u8` PLAYBACK PLAYLISTS. `progressive_variants` is then empty BY
# CONSTRUCTION (a manifest is not a file to range-read) and `dash_pair` is None (no
# video-only + audio-only HTTPS pair), so the row was written off as
# `no_progressive` although muxed media EXISTS.
#
# That verdict is TRUE - "no progressive FILE at this height" - and still WRONG
# AS A CLASS: it is the file `warm_youtube_rows` reads to skip the row for six
# hours, and it makes a row that CAN be warmed read as unwarmable.
#
# MEASURED 2026-11-11 (this box, live resolve at h=360, `tmp/redwatch/
# measure_hls_class.py`): `wdMArdE7vtA` - a FINISHED 34 742 s VOD (`is_live:false`,
# the row §180 measured while it was still live) - answers 7 formats, SIX muxed
# HLS rows at 144-1080 and no HTTPS pair. Pre-fix `_head_tier` answered None and
# wrote `noprog` at 360 and 720; post-fix it answers `hls`, and the warm stored
# `prefetch/youtube/wdMArdE7vtA/pl_13dc2f4dfd47cfc6.m3u8` (3 474 522 B, ENDLIST)
# in 468 ms, with the second warm a 0.0 ms cache hit. `b4X7Szb8fH0` (the row §180
# measured) resolves a MUXED PROGRESSIVE row today, so it no longer lands here.
#
# The class is its own file, read on the same TTL-on-read discipline as the
# verdict below.
_HLS_ONLY_TTL_SEC = _NO_PROGRESSIVE_TTL_SEC


def _hls_class_path(video_id: str, height: int) -> Path:
    """Class file for (video, height). A FALSEY HEIGHT MEANS 360, not `_0`.

    Same defect `head_mode`'s docstring records for the verdict files: the
    status route forwards its own `prefer_height` (default 0), so writing `_0`
    while the reader asks `_360` makes the class invisible on the default path.
    """
    return _prog_head_dir() / f"{video_id}_{int(height or 0) or 360}.hls.json"


def note_hls_only_tier(video_id: str, height: int, variant: str = "") -> None:
    """Record that this row's muxed rows are HLS PLAYBACK PLAYLISTS, not files."""
    try:
        path = _hls_class_path(video_id, height)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_text(
            json.dumps(
                {"ts": time.time(), "reason": "hls_only", "variant": str(variant or "")}
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        invalidate_prog_head_index()
        # The no-progressive verdict the same resolve would otherwise leave is
        # TRUE and is the wrong class: a row carrying both reads as a class the
        # plan gives up on. Cleared at EVERY height of the video, not just the
        # one this warm was keyed by: MEASURED 2026-11-11 on `wdMArdE7vtA`, the
        # pre-fix classifier left `noprog` at BOTH 360 and 720, and clearing only
        # the asked height left `head_mode(url, 720)` answering `no_progressive`
        # for a video whose playlist was already warm on disk.
        try:
            for name in _prog_head_matching(f"{video_id}_", ".noprog.json"):
                (path.parent / name).unlink(missing_ok=True)
        except OSError:
            logger.debug(
                "prog head: could not clear no-progressive verdict", exc_info=True
            )
    except OSError:
        logger.debug("prog head: could not record hls-only class", exc_info=True)


def hls_only_tier(video_id: str, height: int) -> Optional[dict]:
    """The fresh `hls_only` class body for (video, height), else None.

    TTL ON READ, exactly like `no_progressive_tier`: a class older than
    `_HLS_ONLY_TTL_SEC` is deleted here and answers None, so a re-encoded or
    re-uploaded answer is noticed without a second expiry clock.

    ANY HEIGHT OF THE VIDEO ANSWERS. The class is a fact about the ROW (its muxed
    rows are playlists), not about one rung, and the two readers ask for different
    heights: the leg asks 360 (`warm_refresher.warm_youtube_rows`) while the status
    route forwards the CLIENT's `prefer_height`. MEASURED 2026-11-11 on
    `wdMArdE7vtA`: the class was written at 360 and `head_mode(url, 720)` answered
    `unknown` because only the exact file was read.
    """
    try:
        fresh: Optional[dict] = None
        now = time.time()
        paths = [_hls_class_path(video_id, height)]
        paths += [
            _prog_head_dir() / name
            for name in _prog_head_matching(f"{video_id}_", ".hls.json")
        ]
        seen: set = set()
        for path in paths:
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            body = json.loads(path.read_text(encoding="utf-8"))
            if now - float(body.get("ts") or 0) >= _HLS_ONLY_TTL_SEC:
                path.unlink(missing_ok=True)
                invalidate_prog_head_index()
                continue
            if fresh is None or float(body.get("ts") or 0) > float(
                fresh.get("ts") or 0
            ):
                fresh = body
        return fresh
    except Exception as _swallowed:  # noqa: BLE001 - a predicate must never raise
        logger.debug("head predicate raised: %s", _swallowed)
        return None


def head_mode(url: str, height: int = 360) -> str:
    """`progressive` | `hls_only` | `no_progressive` | `unknown` for the warm-status route.

    A row class, not a warm state: `no_progressive` says the first frame cannot come
    from a progressive head at all (the video has none), which is a different fact
    from "this row is not warm yet" and must not be reported as the same miss.
    `hls_only` is the third class: the video's muxed rows are HLS PLAYBACK
    PLAYLISTS, so there is no file to prefix - the warm stores the media playlist
    instead (`_hls_head_warm`) and the row must not be read as unwarmable.

    A FALSEY HEIGHT MEANS THE DEFAULT, and that is not cosmetic: the status route
    forwards its own `prefer_height`, whose default is 0, so every caller that did
    not ask for a height read `VfJedNCmmIU_0.noprog.json` and answered `unknown`
    while the verdict sat on disk as `_360`. MEASURED 2026-11-10: `/api/preview/
    warm/status?url=https://www.youtube.com/watch?v=VfJedNCmmIU` answered
    `head_mode:"unknown"` for a row whose `VfJedNCmmIU_360.noprog.json` was 111
    minutes old, i.e. the class was invisible on the default path.
    """
    from services.youtube_innertube import extract_video_id

    height = int(height or 0) or 360
    vid = extract_video_id((url or "").strip())
    if not vid:
        return "unknown"
    # A HEAD ON DISK OUTRANKS A VERDICT. A DASH head is written only after its
    # mux succeeded, and its write clears the verdict; reading the head first
    # closes the window where a writer died between the two and the row would
    # otherwise keep reporting `no_progressive` with bytes ready on disk.
    if _prog_head_status(vid):
        if no_progressive_tier(vid, height):
            try:
                _no_prog_path(vid, height).unlink(missing_ok=True)
            except OSError:
                logger.debug(
                    "prog head: could not clear no-progressive verdict", exc_info=True
                )
        return "progressive"
    # AN HLS-ONLY ROW IS ITS OWN CLASS, and it outranks a verdict the same
    # resolve would write beside it. MEASURED 2026-11-10 (`b4X7Szb8fH0`, 6 muxed
    # HLS rows at 144-1080): the row answers `no_progressive` today, which the
    # plan reads as "give up for six hours" although the warm can store its
    # media playlist (`_hls_head_warm`). The verdict is true and is not the
    # class, so it is deleted here for the same reason a head on disk deletes it.
    if hls_only_tier(vid, height) is not None:
        if no_progressive_tier(vid, height):
            try:
                _no_prog_path(vid, height).unlink(missing_ok=True)
            except OSError:
                logger.debug(
                    "prog head: could not clear no-progressive verdict", exc_info=True
                )
        return "hls_only"
    if no_progressive_tier(vid, height):
        return "no_progressive"
    return "unknown"


# --- DASH head: the first seconds of a video that has no muxed file ---------
#
# WHY (owner 2026-11-10): some YouTube videos offer NO format that carries both
# video and audio. The progressive head can never serve those rows - there is no
# single file to take a prefix from - so the warm wrote `<vid>_<h>.noprog.json`
# and the row was declared unwarmable forever (6 h at a time). The only playable
# artifact for such a video is a LOCAL mux of one video-only stream plus one
# audio-only stream, which is exactly what the preview mux already builds for a
# click (`session._ensure_youtube_preview_mux`). Doing the same thing ahead of
# the click, bounded to the first seconds, is what this section does: the head
# is on disk before the click, and `prog_head_status` answers ready from it.
#
# CEILINGS (measured below, do not raise one without measuring it again):
# 7 s of media, 2 upstream streams, 1 ffmpeg, 12 MiB per head, 60 s wall clock.
_DASH_HEAD_SEC = 7.0
# Per-head byte ceiling. MEASURED 2026-11-10 on `VfJedNCmmIU` (real live
# ladder): 127 457 B for 7.03 s muxed from the 144p H.264 tier + itag-140 audio;
# the 360p/480p H.264 variants of the same video produced 142 669 B / 155 334 B.
# 12 MiB is ~95x the largest of those, so it only fires on a mux that ignored
# `-t` (a bogus duration, a stream that seeks wrong) - it is a guard, not a
# target, and it cannot grow the tier past the 6 GiB budget.
_DASH_HEAD_MAX_BYTES = 12 * 1024 * 1024
# Wall-clock ceiling for ONE row. MEASURED 2026-11-10: the whole production step
# (two range fetches + one ffmpeg) was 1.61 s. 60 s is 37x that, so only a link
# that stopped moving hits it - and then the row is dropped instead of pinning
# one of the GESTURE_WARM_EXECUTOR workers (same shape as `_PROG_HEAD_STALL_S`).
_DASH_HEAD_DEADLINE_S = 60.0
# Protocols that are manifests, not files: a DASH/M3U8 entry cannot be range-read
# into a head, and `_formats_from_adaptive` also emits `hls-master` rows for the
# ladder (which carry no height and are not what this section muxes).
_DASH_NON_FILE_PROTOCOLS = frozenset(
    {"m3u8", "m3u8_native", "m3u8_ffmpeg", "http_dash_segments", "dash", "http_dash"}
)


def _fmt_codec(fmt: dict, key: str) -> str:
    """A codec id, with yt-dlp's ``"none"``/absent both reading as "no stream"."""
    raw = fmt.get(key)
    if not isinstance(raw, str):
        return ""
    value = raw.strip().lower()
    return "" if value in ("", "none") else value


def _is_direct_file(fmt: dict) -> bool:
    """True for a format yt-dlp/youtube hands over as ONE plain HTTPS file."""
    if not isinstance(fmt, dict) or not (fmt.get("url") or "").strip():
        return False
    proto = (fmt.get("protocol") or "").strip().lower()
    return not proto or proto in ("https", "http")


def _is_video_only_file(fmt) -> bool:
    """A direct file that carries a video stream and NO audio stream."""
    return (
        _is_direct_file(fmt)
        and bool(_fmt_codec(fmt, "vcodec"))
        and not _fmt_codec(fmt, "acodec")
    )


def _is_audio_only_file(fmt) -> bool:
    """A direct file that carries an audio stream and NO video stream."""
    return (
        _is_direct_file(fmt)
        and bool(_fmt_codec(fmt, "acodec"))
        and not _fmt_codec(fmt, "vcodec")
    )


def needs_dash_head(formats, audio: Optional[dict] = None) -> bool:
    """True when the only playable file is video-only + audio-only, muxed.

    Pure: no I/O, no resolve — a predicate over the format list a resolve already
    returned, so it can be tested (and law-mirrored) without a network.

    *audio* is the resolve's own audio-only format when it lives OUTSIDE
    ``formats`` (`yt_info["_preview_audio_format"]`): `_formats_from_adaptive`
    keeps video and manifest rows only, so a DASH-only video commonly arrives as
    N video-only rows plus one tagged audio stream. MEASURED 2026-11-10:
    `wdMArdE7vtA` answered 6 formats, all video-only, and the tagged
    `audio-140` was the audio half — reading `formats` alone would still have
    said "nothing to mux".

    FALSE the moment ONE format carries both codecs: that file can be
    head-captured by the progressive path, and muxing a second one would double
    the upstream cost for a row that is already warmable.
    """
    video_only = False
    audio_only = _is_audio_only_file(audio)
    for fmt in formats or ():
        if not _is_direct_file(fmt):
            continue
        vcodec = _fmt_codec(fmt, "vcodec")
        acodec = _fmt_codec(fmt, "acodec")
        if vcodec and acodec:
            return False
        if vcodec:
            video_only = True
        elif acodec:
            audio_only = True
    return video_only and audio_only


def _dash_height(videos: list, prefer_height: int) -> int:
    """The SMALLEST video-only height at or below *prefer_height*.

    Smallest, not nearest: the head covers seconds, not a watch, and the cheapest
    tier of a 6-hour VOD is the one that costs the least to fetch and mux on a box
    the owner tells us to assume is 10x weaker than it looks. Above the request
    only when the video offers nothing below it.
    """
    heights = sorted({int(f.get("height") or 0) for f in videos if int(f.get("height") or 0) > 0})
    if not heights:
        return 0
    at_or_below = [h for h in heights if not prefer_height or h <= prefer_height]
    return at_or_below[0] if at_or_below else heights[0]


def dash_pair(
    formats, prefer_height: int, audio: Optional[dict] = None
) -> Optional[Tuple[dict, dict, int]]:
    """`(video_only_fmt, audio_only_fmt, height)` to mux, or None.

    Pure. *audio* is the resolve's own proven-serving audio format
    (`yt_info["_preview_audio_format"]`, see `_resolve_youtube_preview_audio`);
    it wins over a guessed one because a mux of a 403ing audio URL is the mux
    that made the cold click 8 s of `wait_mux`.

    MP4/H.264 + M4A/AAC is preferred because `-c copy` then lands both streams in
    an MP4 with no re-encode; a VP9/AV1-only video still works (ffmpeg re-encodes
    it, bounded to 7 s) but only when that is the only family on offer.

    INSIDE one height, H.264 WINS OVER ANY OTHER CODEC EVEN WHEN IT IS NOT THE
    SMALLEST. MEASURED 2026-11-10 (`VfJedNCmmIU`, ANDROID_VR answer): the 144p
    tier on that ladder is AV1 (itag 394, 112 kbit/s), the byte-range slice of it
    muxed into a file with no readable `moov` ("moov atom not found", 3.4 s
    wasted), while the very next H.264 tier (itag 134, 360p) muxed in 484 ms with
    no re-encode. Picking by size alone is what bought that failure.
    """
    videos = [f for f in (formats or ()) if _is_video_only_file(f)]
    if not videos:
        return None
    audios = (
        [audio]
        if _is_audio_only_file(audio)
        else [f for f in (formats or ()) if _is_audio_only_file(f)]
    )
    if not audios:
        return None
    mp4_videos = [f for f in videos if (f.get("ext") or "").strip().lower() == "mp4"]
    m4a_audios = [
        f
        for f in audios
        if (f.get("ext") or "").strip().lower() in ("m4a", "mp4")
        or _fmt_codec(f, "acodec").startswith("mp4a")
    ]
    pool_v = mp4_videos or videos
    # A m4a track next to a webm video would need a re-encode on the audio side
    # too; only take the mismatch when the video side has no mp4 at all.
    pool_a = m4a_audios or audios

    # The HEIGHT is chosen over the H.264 rows first: a height that only offers
    # AV1/VP9 is a height whose head needs a re-encode (or, measured above, muxes
    # into an unreadable container), and one tier up in H.264 is a few hundred KB
    # more, not a class change. `avc1`-only ladders and codec-homogeneous ones
    # behave exactly as before.
    avc_videos = [f for f in pool_v if _fmt_codec(f, "vcodec").startswith("avc1")]
    height = _dash_height(avc_videos or pool_v, prefer_height)
    candidates = [f for f in pool_v if int(f.get("height") or 0) == height] or pool_v

    def _rate(fmt: dict) -> float:
        try:
            return float(fmt.get("tbr") or 0) or 0.0
        except (TypeError, ValueError):
            return 0.0

    def _pair_key(fmt: dict) -> tuple:
        return (0 if _fmt_codec(fmt, "vcodec").startswith("avc1") else 1, _rate(fmt))

    return min(candidates, key=_pair_key), min(pool_a, key=_rate), height


def _probe_head_seconds(path: Path) -> float:
    """The muxed head's real duration in seconds, 0.0 when ffprobe cannot say.

    Measured, not derived: `head_seconds` is what `warm/status` reports to the
    click, and `-t` truncates on the container's own timestamps (a head that
    asked for 7 s can land at 6.8). One ffprobe on a local file is ~50 ms; a
    probe that fails must not fail the head, so the caller falls back to the
    planned seconds.
    """
    try:
        from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe, _resolve_ffprobe_exe

        ffprobe = _resolve_ffprobe_exe(_resolve_ffmpeg_exe())
        if not ffprobe:
            return 0.0
        out = hidden_spawn.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        if out.returncode != 0:
            return 0.0
        return max(0.0, float((out.stdout or "").strip() or 0.0))
    except Exception:  # noqa: BLE001 - a measurement must never fail the head
        return 0.0


def _register_dash_head(
    vid: str,
    height: int,
    produced: Path,
    *,
    muxed_height: int = 0,
    planned_seconds: float = _DASH_HEAD_SEC,
) -> bool:
    """Move a freshly muxed head into the store and record what it covers.

    Split from the producer so the store contract (size floor, meta keys, verdict
    clearing, budget) is testable without ffmpeg and without a network.

    `total` is the HEAD's OWN size: a muxed MP4 is a complete file, not a prefix
    of an upstream one, so the byte offsets in its `moov` index only ever describe
    it. That is also why `_try_prog_head_proxy` refuses to splice one (see the
    `dash_mux` guard there) - mixing it with bytes from another file is the
    `MEDIA_ERR_DECODE` failure `_prog_head_stale_reason` exists to prevent.
    """
    try:
        written = produced.stat().st_size
    except OSError:
        return False
    if written < _DASH_HEAD_MIN_BYTES or written > _DASH_HEAD_MAX_BYTES:
        logger.info(
            "dash head warm: %s produced %d B (outside [%d, %d]) — dropped",
            vid, written, _DASH_HEAD_MIN_BYTES, _DASH_HEAD_MAX_BYTES,
        )
        produced.unlink(missing_ok=True)
        return False
    seconds = _probe_head_seconds(produced)
    if seconds <= 0.0:
        # ffprobe could not read the container: the `-t` we asked for is the
        # honest upper bound, and `_DASH_HEAD_SEC` is never above the contract.
        seconds = max(0.0, min(_DASH_HEAD_SEC, float(planned_seconds or _DASH_HEAD_SEC)))
    bin_path, meta_path = _prog_head_paths(vid, int(height or 0))
    try:
        _prog_head_dir().mkdir(parents=True, exist_ok=True)
        os.replace(produced, bin_path)
        meta = {
            "total": written,
            "ts": time.time(),
            "bytes": written,
            "head_seconds": round(float(seconds), 2),
            # Both keys `_prog_head_index_complete` demands: without them every
            # pass would re-mux a head that is already on disk.
            "index_end": 0,
            "dash_mux": True,
            "dash_height": int(muxed_height or 0),
        }
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
    except OSError:
        logger.info("dash head warm: %s could not be stored", vid, exc_info=True)
        produced.unlink(missing_ok=True)
        return False
    invalidate_prog_head_index()
    # THE VERDICT IS NOT THE FINAL WORD. `note_no_progressive_tier` said "no
    # MUXED progressive variant", which is still true - but the row is no longer
    # unwarmable, so the class must stop being reported (and the refresher must
    # stop skipping the row, since a head exists now).
    try:
        _no_prog_path(vid, int(height or 0)).unlink(missing_ok=True)
    except OSError:
        logger.debug("prog head: could not clear no-progressive verdict", exc_info=True)
    _clear_budget_refusal(vid)
    _prog_head_enforce_budget()
    return True


def dash_head_path(video_id: str, height: int = 0) -> Optional[Path]:
    """Path of a usable DASH head for *video_id*, or None — DISK ONLY.

    The consumer is the session's own preview mux (`session._ensure_youtube_preview_mux`),
    which today runs a two-stream ffmpeg on the click: a DASH head is a COMPLETE
    file of `_DASH_HEAD_SEC` seconds, so that mux can seed/copy it instead of
    repeating the same ffmpeg with the player waiting. `height=0` means "any tier"
    (the click's active height is not known when the player opens).

    It is NEVER spliced into an upstream: `_try_prog_head_proxy` refuses a
    `dash_mux` head for exactly that reason, since its `moov` indexes this file and
    not googlevideo's `entry_url`.
    """
    found = (
        _prog_head_lookup(video_id, int(height or 0))
        if height
        else _best_prog_head(video_id)
    )
    if not found:
        return None
    path, _total, meta = found
    return path if (meta or {}).get("dash_mux") else None


def _dash_head_warm(
    vid: str,
    video_fmt: dict,
    audio_fmt: dict,
    height: int,
    duration: float,
    headers: dict,
) -> bool:
    """Mux the first `_DASH_HEAD_SEC` of a DASH-only video into the head store.

    ONE ffmpeg, TWO upstream streams, bounded seconds, bounded bytes, bounded
    wall clock. Reuses `ytdlp_hls._download_muxed_dash_clip` - the same mux the
    click's own preview path runs - so the head is not a second convention for
    "video+audio into MP4 with a faststart moov".
    """
    planned = _head_bytes_target(
        0,
        _head_bytes_per_sec(video_fmt, 0, duration)
        + _head_bytes_per_sec(audio_fmt, 0, duration),
    )
    planned = max(_DASH_HEAD_MIN_BYTES, min(_DASH_HEAD_MAX_BYTES, planned))
    if not _budget_allows(_prog_head_dir(), _PROG_HEAD_MAX_BYTES, "prog head", planned):
        _note_budget_refusal(vid)
        logger.warning(
            "dash head warm: refusing to grow the cache — budget full for %s "
            "h=%d (%d B needed)",
            vid, height, planned,
        )
        return False
    bin_path, _meta_path = _prog_head_paths(vid, height)
    # ffmpeg picks its muxer from the EXTENSION, so a bare `.part` would be an
    # unknown output format. Same directory as the final file: `os.replace` must
    # not cross volumes.
    tmp = bin_path.with_suffix(".part.mp4")
    try:
        # The head directory may not exist yet (a fresh install, an evicted tier):
        # ffmpeg fails on a missing output directory, and the failure would look
        # like a mux error.
        _prog_head_dir().mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.info("dash head warm: %s head dir is not writable", vid, exc_info=True)
        return False
    cancel = threading.Event()
    box: dict = {}

    def _produce() -> None:
        try:
            from services.ytdlp_hls import _download_muxed_dash_clip

            _download_muxed_dash_clip(
                video_fmt.get("url") or "",
                audio_fmt.get("url") or "",
                str(tmp),
                0.0,
                _DASH_HEAD_SEC,
                headers=headers,
                mp4_faststart=True,
                video_fmt=video_fmt,
                vod_duration=float(duration or 0),
                # THE BYTE-RANGE PATH NEEDS A LENGTH. `_googlevideo_byte_range`
                # turns [0, 7 s] into bytes only when it can learn the stream's
                # duration; a resolve answer that carries no `lengthSeconds` (and
                # a URL with no `clen`) yielded "requires local range fetch" and
                # the DASH head could never be produced for that row. MEASURED
                # 2026-11-10 (`b4X7Szb8fH0`, ANDROID_VR answer): 6 video-only
                # adaptive rows, duration 0 -> instant refusal; with the remote
                # input the same pair muxed. ffmpeg still stops at `-t
                # _DASH_HEAD_SEC`, so the read stays bounded either way.
                use_byte_range=float(duration or 0) > 0,
                allow_remote_retry=False,
                cancel_event=cancel,
            )
            box["ok"] = True
        except BaseException as exc:  # noqa: BLE001 - surfaced below, never raised
            box["error"] = exc

    started = time.monotonic()
    worker = threading.Thread(target=_produce, name=f"dash-head-{vid[:8]}", daemon=True)
    worker.start()
    worker.join(_DASH_HEAD_DEADLINE_S)
    mux_seconds = time.monotonic() - started
    if worker.is_alive():
        # The cancel event kills the fetch and the ffmpeg child; the thread then
        # unwinds on its own. We do NOT wait for it - the row's ceiling is the
        # deadline, and this worker belongs to a predictor the click is waiting on.
        cancel.set()
        logger.info(
            "dash head warm: %s gave up after %.0fs (h=%d)", vid, mux_seconds, height
        )
        return False
    error = box.get("error")
    if error is not None or not box.get("ok"):
        from services.ytdlp_ffmpeg import _ffmpeg_error_text

        raw = getattr(error, "stderr", None) or b""
        detail = _ffmpeg_error_text(raw) if raw else str(error or "no output")
        logger.info(
            "dash head warm: %s mux failed in %.1fs (h=%d): %s",
            vid, mux_seconds, height, detail,
        )
        tmp.unlink(missing_ok=True)
        return False
    ok = _register_dash_head(
        vid,
        height,
        tmp,
        muxed_height=height,
        planned_seconds=min(_DASH_HEAD_SEC, float(duration or _DASH_HEAD_SEC)),
    )
    if ok:
        logger.info(
            "dash head warm: %s h=%d mux=%.2fs file=%d B",
            vid, height, mux_seconds, bin_path.stat().st_size
            if bin_path.is_file() else 0,
        )
    return ok


def _prog_head_index_complete(video_id: str, height: int) -> bool:
    """True when the cached head carries the verdict on where the index ends.

    A head written before the box walk existed has no ``index_end`` key: it was
    truncated at a fixed 2 MiB and cannot be told apart from a complete one by
    size alone. Those heads are re-warmed instead of trusted, which is how the
    already-cached (and already-truncated) set upgrades itself instead of asking
    every click to wait for the TTL to expire.

    ``head_seconds`` is in the same upgrade set: a head warmed before the byte
    target was derived from the bitrate has no covered-seconds record, and the
    warm-status route must never report "ready, 0 s". BOTH keys are required.
    """
    _bin_path, meta_path = _prog_head_paths(video_id, height)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    return "index_end" in meta and "head_seconds" in meta


def _prog_head_lookup(video_id: str, height: int) -> Optional[Tuple[Path, int, dict]]:
    bin_path, meta_path = _prog_head_paths(video_id, height)
    try:
        if not bin_path.is_file() or not meta_path.is_file():
            return None
        if time.time() - bin_path.stat().st_mtime > _PROG_HEAD_TTL_SEC:
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        total = int(meta.get("total") or 0)
        if total <= 0 or bin_path.stat().st_size < _head_min_bytes(meta):
            return None
        return bin_path, total, meta
    except Exception as _swallowed:
        logger.debug("head bin unusable: %s", _swallowed)
        return None


def _entry_media_identity(entry_url: str) -> Tuple[Optional[int], Optional[str]]:
    """`(clen, lmt)` of the media file an upstream URL points at, when it says.

    googlevideo spells the size and the modification time of the file it serves
    in the URL itself. Both are part of what the head cache must match: a head
    caches the `moov` of ONE incarnation of the file, and its `stco`/`stsz` byte
    offsets only index THAT incarnation.
    """
    query: dict = {}
    try:
        for part in urlsplit(entry_url or "").query.split("&"):
            key, _, value = part.partition("=")
            if key and value:
                query[key] = value
    except ValueError:
        return None, None
    clen = query.get("clen", "")
    return (int(clen) if clen.isdigit() else None), (query.get("lmt") or None)


def _prog_head_stale_reason(entry_url: str, total: int, meta: dict) -> str:
    """Why a cached head must NOT be spliced into *entry_url* ('' = it may).

    The splice serves `[0, head_len)` from disk and everything past it from the
    session's live upstream. When those two are different incarnations of the
    media file — YouTube re-encodes a VOD and `clen`/`lmt` change — the browser's
    byte offsets come from the cached `moov` and land in the middle of unrelated
    samples: measured 2026-11-08 (PQAsERaqRs4, head 265 591 187 B, upstream
    292 959 226 B) every seek raised `MEDIA_ERR_DECODE` (code 3) and never
    landed, and playback stalled at the end of the cached head. The head is dead
    weight at that point, so the caller drops it and the next warm rebuilds it
    from the file that is actually being served.
    """
    clen, lmt = _entry_media_identity(entry_url)
    if clen is not None and clen != total:
        return f"head total {total} != upstream clen {clen}"
    recorded_lmt = str(meta.get("lmt") or "")
    if lmt and recorded_lmt and lmt != recorded_lmt:
        return f"head lmt {recorded_lmt} != upstream lmt {lmt}"
    return ""


def _best_prog_head(video_id: str) -> Optional[Tuple[Path, int, dict]]:
    """The freshest usable tier covering the most seconds — disk only.

    Heights are part of the cache key, and a caller that has no resolved tier
    yet (a YouTube session registered before its resolve lands) cannot name
    one. The head's own tier is then the only truth: its `total` and `lmt`
    describe the incarnation it was captured from, and that is exactly the
    file the player is handed.
    """
    best: Optional[Tuple[Path, int, dict]] = None
    best_sec = -1.0
    try:
        directory = _prog_head_dir()
        paths = [directory / n for n in _prog_head_matching(f"{video_id}_", ".json")]
    except OSError:
        return None
    now = time.time()
    for meta_path in paths:
        try:
            bin_path = meta_path.with_suffix(".bin")
            if not bin_path.is_file():
                continue
            if now - bin_path.stat().st_mtime > _PROG_HEAD_TTL_SEC:
                continue
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if bin_path.stat().st_size < _head_min_bytes(meta):
                continue
            total = int(meta.get("total") or 0)
            if total <= 0:
                continue
            seconds = float(meta.get("head_seconds") or 0.0)
        except Exception as _swallowed:
            logger.debug("head meta unparsable, skipping bin: %s", _swallowed)
            continue
        if seconds > best_sec:
            best, best_sec = (bin_path, total, meta), seconds
    return best


def _prog_head_status(video_id: str) -> Optional[dict]:
    """Disk-only view of the best head cached for *video_id* — no network.

    Every tier is considered and the one covering the most seconds wins. A
    missing/expired/undersized head reads as a miss, exactly like
    `_prog_head_lookup` (the floor here is the same `_head_min_bytes`).
    `age_sec` is the head file's own mtime age: `ready` answers "does a click
    play from disk", `age_sec` answers "should the refresher re-capture it",
    and the two are deliberately different clocks.
    """
    found = _best_prog_head(video_id)
    if not found:
        return None
    bin_path, _total, meta = found
    try:
        stat = bin_path.stat()
    except OSError:
        return None
    return {
        "bytes": stat.st_size,
        "seconds": float(meta.get("head_seconds") or 0.0),
        "age_sec": max(0.0, time.time() - stat.st_mtime),
    }


def prog_head_status(url: str) -> dict:
    """`{ready, bytes, seconds, age_sec, platform}` for the warm-status route."""
    from services.youtube_innertube import extract_video_id

    out = {"ready": False, "bytes": 0, "seconds": 0.0, "age_sec": None,
           "platform": "YouTube"}
    vid = extract_video_id((url or "").strip())
    if not vid:
        return out
    found = _prog_head_status(vid)
    if found:
        out.update(
            ready=True,
            bytes=found["bytes"],
            seconds=found["seconds"],
            age_sec=found["age_sec"],
        )
    elif _budget_refused(vid):
        out["reason"] = "budget"
    return out


def _budget_limit(directory: Path, max_bytes: int, label: str) -> int:
    """The tier's effective byte budget: flat cap shrunk by the free-space deficit."""
    deficit = cache_free_deficit(directory)
    if not deficit:
        return max_bytes
    limit = max(0, max_bytes - deficit)
    logger.warning(
        "%s: only %.1fGB free on %s (floor %.1fGB) — shrinking "
        "the warm budget to %.1fMB",
        label,
        (CACHE_MIN_FREE_BYTES - deficit) / 2**30,
        directory.anchor or directory,
        CACHE_MIN_FREE_BYTES / 2**30,
        limit / 1e6,
    )
    return limit


def _dir_usage(directory: Path) -> int:
    """Bytes this tier holds: heads, their meta, and the cached playlists.

    Counting only `*.bin` would let the playlist half (Kick media playlists
    measured at 207 KB) grow the tier past its budget invisibly.

    ONE `os.scandir` pass, and Windows hands the size back from the directory
    entry it already read, so this is authoritative AND cheap: MEASURED
    2026-11-11 on the real tier (659 files, 1 101.95 MB), `scandir` +
    `DirEntry.stat` **1.1 ms** against `glob` + `Path.stat` **50.7 ms** (209 ms
    under load). A memoised variant was tried first and refuted: a positive write
    by any producer inside its window was invisible, so it approved allocations
    past the budget (3 MB onto a 1 MB tier in the owning test). There is nothing
    to memoise - the walk IS the cheap answer.
    """
    total = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if not (
                    name.endswith(".bin")
                    or name.endswith(".json")
                    or name.endswith(".m3u8")
                ):
                    continue
                try:
                    total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _drop_head(bin_path: Path) -> int:
    """Delete ONE cached head with its meta and playlists. Returns bytes freed."""
    freed = 0
    key = bin_path.stem.rsplit("_", 1)[0]
    victims = [bin_path, bin_path.with_suffix(".json")]
    try:
        victims.extend(bin_path.parent.glob(f"{key}_pl_*.m3u8"))
        for p in victims:
            try:
                freed += p.stat().st_size
            except OSError:
                continue
            p.unlink(missing_ok=True)
    except OSError:
        pass
    return freed


def prune_prog_heads(
    keep_ids: set, *, min_age_sec: float = _PROG_HEAD_MIN_EVICT_AGE_SEC
) -> Tuple[int, int]:
    """Delete YouTube head tiers the warm plan no longer names.

    Owner order 2026-11-23: the warm must never grow forever. Only the newest
    eight rendered rows of each channel stay on disk; when a new video is
    detected the ninth head leaves the tier. Its meta and class files go with
    it — orphaned `.json` files were the part the byte budget could not see.
    A file younger than the 180 s in-flight grace survives even when its id is
    unplanned: it may be a rename still in progress.

    Returns (heads, bytes): one head per id that lost a file, and the exact
    bytes unlinked. Never raises.
    """
    keep = set(keep_ids or ())
    cutoff = time.time() - max(0.0, float(min_age_sec))
    heads = 0
    freed = 0
    try:
        victims: dict = {}
        with os.scandir(_prog_head_dir()) as entries:
            for entry in entries:
                name = entry.name
                if name.endswith(".bin"):
                    key = name[:-4].rsplit("_", 1)[0]
                elif name.endswith(".json"):
                    stem = name[:-5]
                    key = (
                        stem.rsplit(".", 1)[0]
                        if stem.endswith((".noprog", ".hls"))
                        else stem
                    ).rsplit("_", 1)[0]
                else:
                    continue
                if not key or key in keep:
                    continue
                victims.setdefault(key, []).append(Path(entry.path))
        for paths in victims.values():
            removed = False
            for path in paths:
                try:
                    st = path.stat()
                    if st.st_mtime > cutoff:
                        continue
                    size = st.st_size
                    path.unlink(missing_ok=True)
                except OSError:
                    continue
                freed += size
                removed = True
            heads += int(removed)
    except Exception:  # noqa: BLE001 - a prune must never break a pass
        logger.debug("prog head: prune failed", exc_info=True)
    if heads:
        invalidate_prog_head_index()
    return heads, freed


def _lru_heads(directory: Path, min_age_sec: float) -> List[Tuple[float, Path]]:
    """Heads of ONE tier at least *min_age_sec* old, oldest first.

    One stat pass: concurrent warms evict their own candidates, so a file can
    vanish between the glob and the sort (measured for real on 2026-11-08:
    FileNotFoundError inside the sort key). A vanished file is simply not a
    candidate any more.
    """
    cutoff = time.time() - min_age_sec
    out: List[Tuple[float, Path]] = []
    for path in directory.glob("*.bin"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime <= cutoff:
            out.append((mtime, path))
    out.sort()
    return out


def _make_room(
    directory: Path, max_bytes: int, label: str, need: int
) -> int:
    """Evict LRU heads until *need* more bytes fit. ``-1`` = it cannot.

    Measured 2026-11-08: the tier sat at 268.4 MB of a 268.4 MB cap, free space
    was fine, and every fresh warm was refused because the old trim only ever
    looked at candidates older than the grace window against a total that also
    counted the fresh ones. The owner's order is the opposite: the NEWEST 8 of
    the channel in view must land, and a day-old entry nobody clicked should die
    for them. So the gate counts the WHOLE tier and evicts LRU until the new head
    fits, in two passes: first the heads past `_PROG_HEAD_MIN_EVICT_AGE_SEC` (the
    "a click may be reading this" grace), then — only if that freed too little —
    the heads past `_PROG_HEAD_HARD_EVICT_AGE_SEC`. One pass of a whole fleet is
    younger than the grace window, so a single-pass rule refused every head that
    pass tried to land; it now refuses only when the head is larger than the
    entire tier or even the hard floor could not free enough.
    """
    need = max(0, int(need))
    limit = _budget_limit(directory, max_bytes, label)
    usage = _dir_usage(directory)
    if usage + need <= limit:
        return 0
    if need > limit:
        return -1
    evicted = 0
    for floor in (_PROG_HEAD_MIN_EVICT_AGE_SEC, _PROG_HEAD_HARD_EVICT_AGE_SEC):
        for _mtime, path in _lru_heads(directory, floor):
            if usage + need <= limit:
                break
            usage -= _drop_head(path)
            evicted += 1
        if usage + need <= limit:
            break
    if usage + need > limit:
        return -1
    if evicted:
        logger.info(
            "%s: budget full — evicted %d LRU head(s) to fit %d B (tier now %.1fMB"
            " of %.1fMB)",
            label, evicted, need, usage / 1e6, limit / 1e6,
        )
    return evicted


def _budget_allows(
    directory: Path, max_bytes: int, label: str, need: int
) -> bool:
    """True when *need* more bytes fit, making room by evicting LRU first.

    This is the pre-fetch gate: a fleet-wide warm must never grow a cache past
    its budget and then discover it, because the bytes are already on the wire
    and on the disk.
    """
    return _make_room(directory, max_bytes, label, need) >= 0


def _enforce_dir_budget(directory: Path, max_bytes: int, label: str) -> None:
    """Trim ONE head tier back to its limit — the same rule as `_make_room`.

    The flat budget cannot see that the data volume is nearly full, so
    `_budget_limit` shrinks it by the free-space deficit (`CACHE_MIN_FREE_BYTES`)
    and this trim reclaims the difference. Shared by prog_head and vod_head, and
    by the gate and the trim, so the two cannot drift into different eviction
    rules (`need=0` = "evict until `_dir_usage` fits").
    """
    try:
        _make_room(directory, max_bytes, label, 0)
    except Exception:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)


def _prog_head_enforce_budget() -> None:
    _enforce_dir_budget(_prog_head_dir(), _PROG_HEAD_MAX_BYTES, "prog head")


# Warm refusals caused by the tier budget, so the status route can say WHY
# nothing landed on disk (and the warm does not retry a known refusal).
_BUDGET_REFUSED: Dict[str, float] = {}
# Short: with eviction-on-demand a refusal means "the head cannot fit this tier
# even after evicting", a condition that changes as soon as an older head ages
# past the grace window - so a fresh attempt must be allowed again soon after.
_BUDGET_REFUSED_TTL_SEC = 300.0
_BUDGET_REFUSED_MAX = 512
_BUDGET_REFUSED_LOCK = threading.Lock()


def _note_budget_refusal(vid: str) -> None:
    with _BUDGET_REFUSED_LOCK:
        if len(_BUDGET_REFUSED) >= _BUDGET_REFUSED_MAX:
            _BUDGET_REFUSED.clear()
        _BUDGET_REFUSED[vid] = time.monotonic()


def _clear_budget_refusal(vid: str) -> None:
    with _BUDGET_REFUSED_LOCK:
        _BUDGET_REFUSED.pop(vid, None)


def _budget_refused(vid: str) -> bool:
    with _BUDGET_REFUSED_LOCK:
        stamp = _BUDGET_REFUSED.get(vid)
    return stamp is not None and time.monotonic() - stamp < _BUDGET_REFUSED_TTL_SEC


def _claim_prog_head_warm(vid: str, prefer_height: int) -> Optional[tuple]:
    """`(key, event)` for a RUN that owns this head now, or None when one does.

    CLAIMED AT RUN START, NOT AT SUBMIT (measured 2026-11-12). The claim used to
    be taken when the job was handed to `GESTURE_WARM_EXECUTOR`, and its only
    release is the `finally` of a run — so a job the 2-worker pool never STARTED
    left its key claimed forever, and every later kickoff for that video returned
    silently. That is how 34 YouTube rows stayed `queued` on every pass for 40
    minutes with no `prog head warm:` line and no capture in the store, while the
    same row captured 934 217 B in 3.0 s from a fresh process. A claim that only
    a RUN can take can only be cleared by one.
    """
    key = f"proghead:{vid}:{prefer_height}"
    with _YOUTUBE_WARM_LOCK:
        if key in _YOUTUBE_WARM_INFLIGHT:
            return None
        done = threading.Event()
        _YOUTUBE_WARM_INFLIGHT[key] = done
        return key, done


def _release_prog_head_warm(claim: tuple) -> None:
    key, done = claim
    with _YOUTUBE_WARM_LOCK:
        _YOUTUBE_WARM_INFLIGHT.pop(key, None)
    done.set()


def warm_prog_head_blocking(
    url: str,
    prefer_height: int = 360,
    *,
    force: bool = False,
) -> str:
    """Capture ONE head in the CALLER'S THREAD and answer what happened.

    Returns ``"warmed"`` | ``"already"`` | ``"failed"`` | ``"budget"`` |
    ``"busy"`` | ``"gate"``.

    WHY A BLOCKING ENTRY EXISTS (measured 2026-11-12): the refresher QUEUED the
    row and never heard back. `GET /api/preview/warm/refresh` read
    `youtube: {"planned":105, "already":57, "queued":34, "dead":14}` on every
    pass for 40 minutes while the `prog_head` store gained no file and this
    module logged no `prog head warm:` line at all — and the SAME row captured
    934 217 B in 3.0 s when the same call was made from a fresh process. Work
    handed to a pool is work nobody owns; the leg pays the capture itself, under
    its own deadline and byte ceiling, and counts the outcome per row.

    ``force`` re-captures even when a complete head is on disk (the refresh
    clock, not the serving clock).
    """
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id((url or "").strip())
    if not vid:
        return "failed"
    if not force and _prog_head_lookup(vid, prefer_height) and (
        _prog_head_index_complete(vid, prefer_height)
    ):
        return "already"
    if _budget_refused(vid):
        return "budget"
    claim = _claim_prog_head_warm(vid, prefer_height)
    if claim is None:
        return "busy"
    try:
        from deps import WARM_WORK_SEMAPHORE

        if _bot_gate_paused():
            logger.info("prog head warm: %s skipped, bot-gate pause armed", vid)
            return "gate"
        from services.preview.session import _prog_head_deps

        with WARM_WORK_SEMAPHORE:
            ok = _youtube_prog_head_warm(
                (url or "").strip(),
                vid,
                prefer_height,
                _prog_head_deps(),
                force=force,
            )
        return "warmed" if ok else "failed"
    except Exception:  # noqa: BLE001 - a warm must never raise into the pass
        logger.info("prog head warm (blocking) raised for %s", vid, exc_info=True)
        return "failed"
    finally:
        _release_prog_head_warm(claim)


def kickoff_youtube_prog_head_warm(
    url: str,
    prefer_height: int,
    deps: ProgHeadDeps,
) -> None:
    """Background: download the head (ftyp+moov+opening media) of the muxed
    progressive tier so the browser's canplay path reads from disk."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id((url or "").strip())
    if not vid:
        return
    if _prog_head_lookup(vid, prefer_height) and _prog_head_index_complete(
        vid, prefer_height
    ):
        return
    if _budget_refused(vid):
        return

    def _run() -> None:
        from deps import WARM_WORK_SEMAPHORE

        claim = _claim_prog_head_warm(vid, prefer_height)
        if claim is None:
            return  # a run owns this head right now
        try:
            if _bot_gate_paused():
                logger.info(
                    "prog head warm: %s skipped, bot-gate pause armed", vid
                )
                return
            with WARM_WORK_SEMAPHORE:
                _youtube_prog_head_warm(
                    url, vid, prefer_height=prefer_height, deps=deps
                )
        finally:
            _release_prog_head_warm(claim)

    from deps import GESTURE_WARM_EXECUTOR

    GESTURE_WARM_EXECUTOR.submit(_run)


#: Protocols that are a PLAYBACK PLAYLIST to be fetched, not a file to range-read.
_HLS_PLAYBACK_PROTOCOLS = frozenset({"m3u8", "m3u8_native", "m3u8_ffmpeg"})


def _muxed_hls_variants(formats) -> List[dict]:
    """MUXED rows served as HLS playback playlists, one per height, tallest first.

    A MUXED HLS row carries both codecs, so the resolver's own answer says the
    media is playable; the reason it is not a head is its PROTOCOL, and this is
    the only place that distinction is made. ``height > 0`` is load-bearing: an
    ``hls-master`` row (height 0) names a MASTER, and the warm would answer a
    rung the player never requests - plus it would cost a second fetch to learn
    which rung the master's own body points at. Excluding it keeps the warm at
    ONE upstream fetch per row.

    NOT `session._deduped_hls_variants` (session.py:4257): that one keeps every
    `m3u8` row, audio-only and `hls-master` included, because its caller only asks
    "does an HLS row exist". This caller asks "can this row be PLAYED" — a warm
    that stored an audio-only playlist would store a body no video click reads —
    and `prog_head` cannot import `session` (session.py imports this module).
    """
    rows = sorted(
        (
            f
            for f in formats or []
            if (f.get("protocol") or "").lower() in _HLS_PLAYBACK_PROTOCOLS
            and (f.get("url") or "")
            and int(f.get("height") or 0) > 0
            and _fmt_codec(f, "vcodec")
            and _fmt_codec(f, "acodec")
        ),
        key=lambda f: (int(f.get("height") or 0), float(f.get("tbr") or 0.0)),
        reverse=True,
    )
    seen: set = set()
    out: List[dict] = []
    for fmt in rows:
        height = int(fmt.get("height") or 0)
        if height in seen:
            continue
        seen.add(height)
        out.append(fmt)
    return out


@dataclass(frozen=True)
class HeadTier:
    """What a row's head is: one file to prefix, or two streams to mux.

    ``kind="progressive"`` — ``url``/``fmt`` name the muxed MP4 the head is a
    prefix of. ``kind="dash"`` — ``url``/``fmt`` name the VIDEO-only stream and
    ``audio`` the audio-only one; both are muxed locally (`_dash_head_warm`).
    ``kind="hls"`` — ``url``/``fmt`` name a muxed HLS row's MEDIA PLAYLIST: there
    is no file to prefix, so the "head" is that playlist stored where the click
    reads it (`_hls_head_warm`).
    """

    kind: str
    url: str = ""
    fmt: Optional[dict] = None
    height: int = 0
    duration: float = 0.0
    headers: Optional[dict] = None
    audio: Optional[dict] = None


def _head_tier(
    url: str, prefer_height: int, deps: ProgHeadDeps, *, force_fresh: bool = False
) -> Optional[HeadTier]:
    """Which head this row can have — resolved ONCE, from one resolve.

    ``progressive`` when a muxed file exists (the old path, unchanged);
    ``dash`` when NO format carries both codecs and a video-only + audio-only
    pair can be muxed; ``hls`` when the ONLY muxed rows are HLS playback
    playlists (a class of its own - the warm stores the playlist); ``None`` when
    none of those exist, and then the no-progressive class is recorded as before.

    ONE resolve, not two: the DASH verdict is made from the SAME format list the
    progressive decision reads, so a DASH-only row does not pay a second
    `resolve_stream_info` (2-6 s on this box) just to learn it has no muxed tier.
    Resolve exceptions propagate: the caller owns the bot-gate bookkeeping.
    """
    _raw, headers, _platform, _variant_formats, _kind, yt_info = (
        deps.resolve_stream_info(
            url, prefer_height=prefer_height, force_fresh=force_fresh
        )
    )
    from services.youtube_innertube import _dedupe_youtube_formats

    raw_formats = (yt_info or {}).get("formats") or []
    merged = _dedupe_youtube_formats(raw_formats)
    muxed = deps.progressive_variants({"formats": merged})
    vid = _vid_of(url)
    info_duration = float((yt_info or {}).get("duration") or 0)
    if bool((yt_info or {}).get("is_live")):
        # THE PREDICATE BELONGS AT THE DOOR, NOT IN A VERDICT (asked by w12:pB,
        # 2026-11-10). MEASURED on this box: `wdMArdE7vtA` and `y6ofjcTl5x0`
        # resolve `is_live:True`, `duration:0`, 7 muxed HLS rows, no HTTPS pair.
        # A stream has no file to prefix, so every branch below would be answering
        # a FILE question about a row the LIVE path warms - and the old code wrote
        # a 6 h "no progressive tier" verdict for it, which the plan then vetoed
        # on. One live row that DOES carry a muxed progressive row (a DVR window)
        # would have been head-warmed, which is the second reason the check is
        # here and unconditional rather than folded into the `not muxed` branch.
        logger.info(
            "prog head warm: %s is LIVE - no file to prefix (formats=%d)",
            vid, len(raw_formats),
        )
        return None
    if not muxed:
        # THE DEDUPE HIDES A MUXED FILE BEHIND AN HLS ROW. `_dedupe_youtube_formats`
        # keeps ONE entry per height and ranks HLS above a muxed progressive row,
        # so a video whose only muxed HTTP file is 360p while its HLS ladder also
        # carries 360p lost that file here and was classified "no muxed tier".
        # MEASURED 2026-11-10 on `VfJedNCmmIU`: the fresh answer listed 8 `hls-*`
        # rows (avc1+mp4a) plus `progressive-18` (avc1+mp4a, https, 530 kbit/s);
        # `merged` kept the HLS row at 360, `progressive_variants` then answered
        # EMPTY, and the row was given a 6 h no-progressive verdict although the
        # muxed file was one direct fetch away. Ask the RAW list before concluding
        # there is nothing to capture.
        muxed = deps.progressive_variants({"formats": raw_formats})
    if not muxed:
        # A DASH-only video has no muxed file to prefix, but its first seconds
        # are still muxable ahead of the click. `yt_info["_preview_audio_format"]`
        # is the resolve's own PROVEN-serving audio URL; it beats any guess,
        # because a mux of a 403ing audio URL is the 8 s cold click.
        from services.ytdlp_hls import _resolve_youtube_audio_format

        audio = _resolve_youtube_audio_format(yt_info or {})
        pair = dash_pair(raw_formats, prefer_height, audio=audio)
        if pair and needs_dash_head(raw_formats, audio):
            # ON DISK, so a DASH mux that FAILS is not re-resolved on every pass.
            # A row with no progressive tier is not a warm miss: it is a class.
            # (Not the final word: `_register_dash_head` clears it the moment the
            # mux succeeds, and `head_mode` reads the head first.)
            note_no_progressive_tier(vid, prefer_height)
            video_fmt, audio_fmt, dash_height = pair
            logger.info(
                "prog head warm: %s DASH-only — muxing h=%d %s + %s",
                vid, dash_height, (video_fmt.get("format_id") or "?"),
                (audio_fmt.get("format_id") or "?"),
            )
            return HeadTier(
                kind="dash",
                url=video_fmt.get("url") or "",
                fmt=video_fmt,
                height=dash_height,
                duration=info_duration,
                headers=headers,
                audio=audio_fmt,
            )
        # AFTER THE DASH PAIR DECLINES, ask the raw list for MUXED HLS rows.
        # MEASURED 2026-11-10 (`b4X7Szb8fH0`, 28 570 s): 6 muxed rows at 144-1080,
        # all `m3u8`, `dash_https = 0`, so both file mechanisms declined and the
        # row got a 6 h no-progressive verdict although muxed media exists. The
        # class is recorded INSTEAD of the verdict (writing both would leave the
        # plan reading the one it vetoes on).
        hls_variants = _muxed_hls_variants(raw_formats)
        if hls_variants:
            hls_url = deps.pick_variant_by_height(
                [(int(f.get("height") or 0), f.get("url") or "") for f in hls_variants],
                prefer_height,
            )
            picked_fmt = next(
                (f for f in hls_variants if (f.get("url") or "") == hls_url), {}
            )
            if hls_url:
                picked_height = int(picked_fmt.get("height") or 0) or prefer_height
                note_hls_only_tier(
                    vid, prefer_height, str(picked_fmt.get("format_id") or "")
                )
                logger.info(
                    "prog head warm: %s HLS-ONLY — muxed PLAYLIST h=%d %s, no file "
                    "to prefix (formats=%d)",
                    vid, picked_height, (picked_fmt.get("format_id") or "?"),
                    len(raw_formats),
                )
                return HeadTier(
                    kind="hls",
                    url=hls_url,
                    fmt=picked_fmt,
                    height=picked_height,
                    duration=info_duration,
                    headers=headers,
                )
        note_no_progressive_tier(vid, prefer_height)
        logger.info(
            "prog head warm: %s no muxed tier and no DASH pair "
            "(info=%s formats=%d)",
            vid, "yes" if yt_info else "no", len(raw_formats),
        )
        return None
    prog_url = deps.pick_variant_by_height(
        [(int(f.get("height") or 0), f.get("url") or "") for f in muxed],
        prefer_height,
    )
    if not prog_url:
        logger.info(
            "prog head warm: %s no prog url at h=%d", vid, prefer_height
        )
        return None
    # Key the cache by the PICKED tier's real height, not the requested one:
    # _try_prog_head_proxy looks up by session_active_height (the tier actually
    # being played). Keying by request (360) while the only muxed tier is 640
    # made every click miss the warm cache and re-fetch the moov upstream (~3s).
    picked_height = next(
        (int(f.get("height") or 0) for f in muxed if (f.get("url") or "") == prog_url),
        prefer_height,
    )
    picked_fmt = next(
        (f for f in muxed if (f.get("url") or "") == prog_url), {}
    )
    # A STALE VERDICT SURVIVES THE BUG THAT WROTE IT. `note_no_progressive_tier`
    # wrote a 6 h "nothing to capture" class from the DEDUPED list, and the raw
    # list was never asked (see the fallback above); MEASURED 2026-11-10 on the
    # 13 verdicts on this box: 9 of 13 classify as `progressive` again with the
    # fix in place, and the refresher vetoes a row carrying the verdict
    # (`warm_refresher.py` `counts["no_progressive"]`) — so those 9 rows could
    # not be warmed or re-planned for up to six hours after the classifier was
    # repaired. A resolve that PROVES a muxed tier disproves the verdict; clear
    # it here so the class dies with its evidence instead of on a timer.
    try:
        _no_prog_path(vid, prefer_height).unlink(missing_ok=True)
        _no_prog_path(vid, picked_height).unlink(missing_ok=True)
    except OSError:
        logger.debug("prog head: could not clear no-progressive verdict", exc_info=True)
    return HeadTier(
        kind="progressive",
        url=prog_url,
        fmt=picked_fmt,
        height=picked_height,
        duration=info_duration,
        headers=headers,
    )


def _upstream_shape(url: str) -> str:
    """Host, expiry and the IP the signature is bound to — for a FAILED fetch.

    MEASURED 2026-11-09: three rows of the newest 8 answered `HTTP 403` on the head
    fetch while the SAME video resolved fine and the same URL answered 206 from a
    standalone curl_cffi call with the app's own headers. A googlevideo URL carries
    `expire=` and `ip=` in its sparams, so a 403 is either "this signature expired"
    or "this signature was minted for another egress"; without those two facts on
    the log line the only report the owner can get is "403", which cannot be acted
    on. Nothing secret is printed: the host, the expiry and the address.
    """
    try:
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(url or "")
        query = parse_qs(parsed.query)
        expire = (query.get("expire") or [""])[0]
        bound_ip = (query.get("ip") or [""])[0]
        return f"host={parsed.netloc} expire={expire or '-'} ip={bound_ip or '-'}"
    except Exception:  # noqa: BLE001 - a log helper must never raise
        return "host=? expire=? ip=?"


def _vid_of(url: str) -> str:
    from services.youtube_innertube import extract_video_id

    return extract_video_id(url or "") or (url or "")[:11]


#: Statuses that mean "the signature on this URL is dead", not "this video has
#: no progressive tier": the SAME video whose session resolve just succeeded can
#: still hand back a progressive URL from a cached resolve whose googlevideo
#: signature expired, and the head then 403s once and is never rebuilt.
_STALE_SIGNATURE_STATUS = frozenset({401, 403, 410})


#: Wall-clock ceiling for ONE row's playlist fetch. MEASURED 2026-11-10 on this
#: box: a Twitch/Kick media playlist cost 250-437 ms upstream, and the largest
#: YouTube body this store may hold is `_MAX_PLAYLIST_CACHE_BYTES` (6 MB, the
#: tree's own playlist cap) - at the 1.9 MB/s this box measures through its own
#: proxy that is ~3 s. 30 s is 10x the worst of those, so only a link that has
#: stopped moving hits it, and then the row is dropped instead of pinning one of
#: the GESTURE_WARM_EXECUTOR workers (same shape as `_PROG_HEAD_STALL_S`).
_HLS_PLAYLIST_DEADLINE_S = 30.0
#: How long a stored playlist body is trusted WITHOUT re-fetching. The click's
#: reader (`prefetch_cache.lookup_prefetched_playlist`) has no expiry of its own,
#: and a googlevideo URL is only stable inside the resolver's window - the store
#: that already ships this constant (`prefetch_cache.PREFETCH_FRESH_SEC`, 1 h)
#: re-fetches on exactly this clock. Same number, one convention.
_HLS_PLAYLIST_TTL_SEC = 3600.0
#: Playlist BODIES kept per video. The store key is the exact signed URL and a
#: googlevideo signature changes with the resolve, so a fresh resolve writes a NEW
#: body rather than replacing the old one: MEASURED 2026-11-11 on `wdMArdE7vtA`,
#: three separate resolves left three playlists (3 448 602 / 3 474 522 / 3 460 122
#: B) in one video dir. TWO covers the rungs one resolve window can serve (the
#: exact-height and the closest-height reuse in `create_session`), and bodies past
#: that are unreachable: `lookup_prefetched_playlist` matches the URL exactly.
_HLS_PLAYLIST_KEEP = 2


def _prune_hls_playlists(directory: Path, keep: int = _HLS_PLAYLIST_KEEP) -> None:
    """Keep the newest *keep* playlist bodies of ONE video; delete the rest."""
    try:
        bodies = sorted(
            (p for p in directory.glob("pl_*.m3u8") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for stale in bodies[max(1, int(keep)):]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            logger.debug("hls head warm: could not prune %s", stale, exc_info=True)


def _fetch_hls_playlist(url: str, headers: dict) -> Optional[str]:  # pragma: no cover
    """ONE playback playlist body, bounded by the tree's own playlist cap.

    A module-level seam on purpose: the warm's arms are measured without a
    network by replacing this callable (`backend/tests/test_prog_head_hls_only.py`),
    exactly like `deps.open_upstream` for the progressive head.
    """
    from services.preview.session import _MAX_PLAYLIST_CACHE_BYTES

    try:
        from curl_cffi import requests as cffi_requests

        resp = cffi_requests.get(
            url, headers=dict(headers or {}), impersonate="chrome", stream=True,
            timeout=(10, 30),
        )
    except Exception:
        logger.info("hls head warm: playlist request failed for %s", url[:60],
                    exc_info=True)
        return None
    deadline = time.monotonic() + _HLS_PLAYLIST_DEADLINE_S
    chunks: List[bytes] = []
    size = 0
    try:
        if resp.status_code not in (200, 206):
            logger.info(
                "hls head warm: playlist HTTP %s (attempt only) %s",
                resp.status_code, _upstream_shape(url),
            )
            return None
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                break
            if time.monotonic() > deadline:
                logger.info(
                    "hls head warm: playlist stalled >%.0fs at %d bytes",
                    _HLS_PLAYLIST_DEADLINE_S, size,
                )
                return None
            chunks.append(chunk)
            size += len(chunk)
            if size > _MAX_PLAYLIST_CACHE_BYTES:
                logger.info(
                    "hls head warm: playlist over the %d B cap - refused",
                    _MAX_PLAYLIST_CACHE_BYTES,
                )
                return None
    finally:
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
    return b"".join(chunks).decode("utf-8", "replace")


def _hls_head_warm(
    url: str, vid: str, tier: HeadTier, prefer_height: int, deps: ProgHeadDeps
) -> bool:
    """Store this row's MEDIA PLAYLIST where the CLICK path reads it.

    THE STORE IS NOT THIS MODULE'S. The click's playlist route is
    `hls._proxy_playlist_fetch` (backend/services/preview/hls.py:2077-2085), which
    asks `prefetch_cache.lookup_prefetched_playlist` (hls.py:2079) after the
    Twitch/Kick-only `vod_head.lookup_playlist`. That lookup keys by
    `_platform_video_id(session)` -> `data_dir()/prefetch/youtube/<vid>/` and the
    exact upstream URL (`prefetch_cache.py:136-138`), so a body written by
    `prefetch_cache._write_playlist` under the SAME URL is what the player's own
    request answers from disk. Writing to `vod_head` instead would be a warm
    nothing reads: `vod_identity` (vod_head.py:183-198) only matches Twitch/Kick.

    A SECOND WARM IS A CACHE HIT: a body younger than `_HLS_PLAYLIST_TTL_SEC` is
    never re-fetched, and the log says `CACHE HIT` with its age.

    CEILINGS: ONE upstream fetch per row, playlist body only (a segment cache is
    the prefetch leg's job, not a second one built here), 6 MB by the tree's
    playlist cap, `_HLS_PLAYLIST_DEADLINE_S` wall clock, `_HLS_PLAYLIST_KEEP`
    bodies per video, one row at a time inside the existing
    `GESTURE_WARM_EXECUTOR` worker.
    """
    from services.prefetch_cache import _playlist_path, _write_playlist

    playlist_url = tier.url or ""
    if not playlist_url:
        return False
    height = int(tier.height or prefer_height or 0)
    cache_path = _playlist_path("youtube", vid, playlist_url)
    try:
        age: Optional[float] = time.time() - cache_path.stat().st_mtime
    except OSError:
        age = None
    if age is not None and age < _HLS_PLAYLIST_TTL_SEC:
        logger.info(
            "hls head warm: %s h=%d playlist CACHE HIT age=%.0fs (%d B) - not "
            "re-fetched",
            vid, height, age, cache_path.stat().st_size,
        )
        return True
    started = time.monotonic()
    text = _fetch_hls_playlist(
        playlist_url, deps.merge_cookies(tier.headers or {}, url)
    )
    if not text or not text.lstrip().startswith("#EXTM3U"):
        logger.info(
            "hls head warm: %s h=%d playlist body missing/not HLS - nothing stored",
            vid, height,
        )
        return False
    if "#EXT-X-ENDLIST" not in text:
        # The click's reader refuses a body without ENDLIST (`lookup_prefetched_
        # playlist`, prefetch_cache.py:353-356), so storing one would be a warm
        # no click can read - and a growing window's body is stale by the time
        # the player asks for it.
        logger.info(
            "hls head warm: %s h=%d playlist is not a COMPLETED VOD - not stored",
            vid, height,
        )
        return False
    _write_playlist("youtube", vid, playlist_url, text)
    stored = cache_path.is_file()
    if stored:
        _prune_hls_playlists(cache_path.parent)
        logger.info(
            "hls head warm: %s h=%d playlist stored bytes=%d store=%s ms=%.0f",
            vid, height, cache_path.stat().st_size, cache_path,
            (time.monotonic() - started) * 1000.0,
        )
    else:
        logger.info("hls head warm: %s h=%d playlist write failed", vid, height)
    return stored


def _youtube_prog_head_warm(
    url: str, vid: str, prefer_height: int, deps: ProgHeadDeps,
    *, force: bool = False,
) -> bool:
    # NOTHING IS REDONE. `kickoff_youtube_prog_head_warm` already skips a
    # complete head, but the refresher calls THIS body directly and used to pay a
    # full resolve (an innertube race, measured 0.6-1.5 s) on every pass for a row
    # that was already warm. A DASH head counts like any other: `index_end` is
    # recorded as 0 because a muxed file has no "index end" to chase.
    # `force` is the REFRESH clock: a head that is served fine but older than the
    # refresher's bound is rebuilt, because the upstream signature inside it is
    # what dies first.
    if not force and _prog_head_lookup(vid, prefer_height) and (
        _prog_head_index_complete(vid, prefer_height)
    ):
        return True
    tier = None
    resp = None
    for attempt in (1, 2):
        try:
            tier = _head_tier(
                url, prefer_height, deps, force_fresh=attempt > 1
            )
        except Exception as exc:
            from services.ytdlp_hls import _youtube_soft_neg_error

            if _youtube_soft_neg_error(exc):
                _note_soft_neg(exc)
            logger.debug("prog head warm resolve failed %s: %s", vid, exc)
            return False
        if tier is None:
            return False
        if tier.kind == "dash":
            # A DASH-only video has no muxed file, so there is no upstream byte
            # prefix to capture: the head itself is produced (two streams, one
            # ffmpeg, `_DASH_HEAD_SEC` of media). Registered under the REQUESTED
            # height, not the muxed one, because `kickoff_youtube_prog_head_warm`
            # decides "already warm" with the requested height - a head keyed by
            # the picked tier would be re-muxed on every pass.
            return _dash_head_warm(
                vid,
                tier.fmt or {},
                tier.audio or {},
                int(prefer_height or 0),
                float(tier.duration or 0),
                deps.merge_cookies(tier.headers or {}, url),
            )
        if tier.kind == "hls":
            # NO BYTE PREFIX TO CAPTURE: the player fetches a PLAYLIST, so the
            # warm is that playlist stored where the click reads it and the fetch
            # is SKIPPED when a fresh body is already on disk (`_hls_head_warm`).
            return _hls_head_warm(url, vid, tier, prefer_height, deps)
        prog_url = tier.url
        picked_fmt = tier.fmt or {}
        picked_height = tier.height
        info_duration = tier.duration
        mux_hdrs = deps.merge_cookies(tier.headers or {}, url)
        # Pre-fetch budget gate. The planned head is known from the picked tier's
        # declared rate (the exact target is recomputed from `total` once the
        # response header arrives), so a full tier refuses BEFORE any byte goes on
        # the wire. Eviction runs first inside `_budget_allows`.
        planned = _head_bytes_target(
            0, _head_bytes_per_sec(picked_fmt, 0, info_duration)
        )
        if not _budget_allows(
            _prog_head_dir(), _PROG_HEAD_MAX_BYTES, "prog head", planned
        ):
            _note_budget_refusal(vid)
            logger.warning(
                "prog head warm: refusing to grow the cache — budget full for %s "
                "h=%d (%d B needed)",
                vid, picked_height or prefer_height, planned,
            )
            return False
        bin_path, meta_path = _prog_head_paths(vid, picked_height or prefer_height)
        tmp = bin_path.with_suffix(".part")
        try:
            from curl_cffi import requests as cffi_requests

            _prog_head_dir().mkdir(parents=True, exist_ok=True)
            # Open-ended range: how much of it we keep is decided by the box walk
            # below, not by a fixed byte count (see _PROG_HEAD_MAX_FILE_BYTES).
            resp = cffi_requests.get(
                prog_url,
                headers={**mux_hdrs, "Range": "bytes=0-"},
                impersonate="chrome",
                stream=True,
                timeout=(10, 30),
            )
        except Exception:
            logger.info(
                "prog head warm: %s upstream request failed (attempt %d of 2)",
                vid, attempt, exc_info=True,
            )
            return False
        if resp.status_code in (200, 206):
            break
        logger.info(
            "prog head warm: %s upstream HTTP %s (attempt %d of 2) %s",
            vid, resp.status_code, attempt, _upstream_shape(prog_url),
        )
        try:
            resp.close()
        except OSError:
            logger.debug("session: swallowed in a best-effort path", exc_info=True)
        # MEASURED 2026-11-09 (`gaveta`, 3 of the newest 8): the session snapshot
        # built fine and the HEAD of the same video answered `upstream HTTP 403`,
        # because the progressive URL came from a cached resolve whose signature
        # had died while the session's own resolve was fresh. One attempt, no
        # retry, so the row stayed `ready=False` for the life of the cache and the
        # gate read it as a cold click. A dead signature is not "no tier": drop
        # every resolve cache layer and try ONCE more with a fresh resolve.
        if attempt == 2 or resp.status_code not in _STALE_SIGNATURE_STATUS:
            return False
        from services.preview.warm import _invalidate_youtube_resolve_caches

        _invalidate_youtube_resolve_caches(url, prefer_height)
        logger.info(
            "prog head warm: %s signature rejected (HTTP %s) — resolve cache "
            "dropped, re-resolving once",
            vid, resp.status_code,
        )
    if resp is None:  # pragma: no cover - the loop returns on every other path
        return False
    try:
        try:
            total = deps.total_from_content_range(
                resp.headers.get("Content-Range", "")
            ) or 0
            # The head's yardstick: 6 s of THIS tier at THIS stream's own rate.
            bytes_per_sec = _head_bytes_per_sec(picked_fmt, total, info_duration)
            written = 0
            # Bytes kept for the box walk. Bounded by the moov end (or by
            # _PROG_HEAD_BYTES once the walk says the index is a trailer), never
            # by the whole response: iter_content is drained only as far as the
            # decision needs.
            head = bytearray()
            target: Optional[int] = None
            need = 0
            decided = False
            stall_deadline = time.monotonic() + _PROG_HEAD_STALL_S
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=262144):
                    if not chunk:
                        break
                    if time.monotonic() > stall_deadline:
                        logger.info(
                            "prog head warm: %s stalled >%.0fs at %d bytes, aborting",
                            vid, _PROG_HEAD_STALL_S, written,
                        )
                        break
                    fh.write(chunk)
                    written += len(chunk)
                    if not decided:
                        head.extend(chunk)
                        target, decided = _prog_head_target(bytes(head))
                        if decided:
                            # Index found (or proven a trailer): keep exactly
                            # `index_end` + _HEAD_TARGET_SEC of media.
                            need = _head_bytes_target(target or 0, bytes_per_sec)
                        if decided and target is None:
                            # Index is a trailer: the media head is the whole
                            # cache, so nothing before it counts against it.
                            head = bytearray()
                    if decided:
                        if written >= need:
                            break
                    elif written >= _PROG_HEAD_MAX_FILE_BYTES:
                        logger.info(
                            "prog head warm: %s no leading moov in %d bytes — "
                            "keeping the playback head",
                            vid, written,
                        )
                        need = _head_bytes_target(0, bytes_per_sec)
                        break
        finally:
            try:
                resp.close()
            except OSError:
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
        # The read is chunked (256 KiB), so `written` overshoots the target by up
        # to one chunk — 2 s of media at a 1 Mbit/s tier. Trim so `head_seconds`
        # describes exactly what is on disk.
        if decided and written > need:
            with open(tmp, "r+b") as fh:
                fh.truncate(need)
            written = need
        if written < _PROG_HEAD_MIN_BYTES or not total:
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, bin_path)
        invalidate_prog_head_index()
        media_bytes = max(0, written - int(target or 0))
        head_seconds = (
            media_bytes / bytes_per_sec if bytes_per_sec > 0 and media_bytes else 0.0
        )
        meta = {
            "total": total,
            "ts": time.time(),
            "bytes": written,
            "head_seconds": round(head_seconds, 2),
        }
        # The incarnation this head describes. `total` alone catches a re-encode
        # that changes the size; `lmt` also catches one that keeps it.
        _clen, _lmt = _entry_media_identity(prog_url)
        if _lmt:
            meta["lmt"] = _lmt
        if decided:
            # The verdict, not just the bytes: `index_end` is the byte after the
            # leading moov (or 0 when the index is a trailer, so the head is the
            # playback head by design). Its ABSENCE means the walk did not
            # finish, and _prog_head_index_complete() re-warms those.
            meta["index_end"] = int(target or 0)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        invalidate_prog_head_index()
        _clear_budget_refusal(vid)
        try:
            _no_prog_path(vid, picked_height or prefer_height).unlink(missing_ok=True)
        except OSError:
            logger.debug(
                "prog head: could not clear no-progressive verdict", exc_info=True
            )
        _prog_head_enforce_budget()
        logger.info(
            "prog head warm: %s h=%d bytes=%d seconds=%.2f%s",
            vid,
            picked_height or prefer_height,
            written,
            head_seconds,
            f" (leading moov ends at {target})" if target else " (playback head only)",
        )
        return True
    except Exception as exc:
        logger.info("prog head warm failed %s: %s", vid, exc)
        tmp.unlink(missing_ok=True)
        return False


def _prog_head_range(
    range_header: Optional[str], head_len: int, total: int
) -> Optional[Tuple[int, int]]:
    """Resolve (start, end) for a head-spliced response, or None when the
    request lies entirely beyond the cached head (plain upstream path)."""
    start = 0
    end = total - 1
    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
        if not m:
            return None
        start = int(m.group(1))
        if m.group(2):
            end = min(end, int(m.group(2)))
    if start >= head_len or end < start:
        return None
    return start, end
assert _prog_head_range(None, 100, 1000) == (0, 999)
assert _prog_head_range("bytes=0-", 100, 1000) == (0, 999)
assert _prog_head_range("bytes=50-149", 100, 1000) == (50, 149)
assert _prog_head_range("bytes=50-5000", 100, 1000) == (50, 999)  # clamp to EOF
assert _prog_head_range("bytes=100-", 100, 1000) is None  # beyond head → upstream
assert _prog_head_range("bytes=500-100", 100, 1000) is None  # empty range
assert _prog_head_range("nonsense", 100, 1000) is None


def _try_prog_head_proxy(
    session: PreviewSession,
    range_header: Optional[str],
    deps: ProgHeadDeps,
) -> Optional[Tuple[Callable[[], object], str, dict, int, Callable[[], None]]]:
    """Serve the request's cached-head portion from disk, splicing the upstream
    for anything beyond. Returns None when no usable head cache exists."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(session.vod_url or "")
    if not vid:
        return None
    height = deps.active_height(session) or int(session.prefer_height or 360)
    found = _prog_head_lookup(vid, height)
    if not found:
        # NO RESOLVE YET MEANS NO ACTIVE TIER, so the head's own tier is the
        # only truth. A YouTube session is registered before its resolve lands
        # (`create_session_pending`), and the click's first bytes arrive in
        # that window: measured 2026-11-09 (`verify-warm-instant.mjs --phase`,
        # youtube row2) — `master.m3u8` answered 503, hls.js retried 1 004 ms
        # later, and the head was on disk the whole time.
        #
        # A RESOLVED SESSION WHOSE ACTIVE TIER IS NOT THE WARMED ONE IS THE SAME
        # CASE (measured 2026-11-09, youtube row1 wqjecNJPAnU): the warm wrote
        # its head at 360 while the click asked for 480, so the lookup at 480
        # missed; this used to give up whenever `entry_url` was set, and
        # `master.m3u8` then proxied a signed media playlist that answered 503
        # four times over 12.4 s (first attempt alone 6.1 s) while the gate's own
        # status probe read `ready=true seconds=6` immediately before and after
        # the click. The frame landed at 13 385 ms. The head is not signed, and
        # `_prog_head_stale_reason` below still refuses to mix it with bytes from
        # another incarnation, so the freshest head of ANY tier is safe to serve
        # as the prefix.
        found = _best_prog_head(vid)
    if not found:
        return None
    if (found[2] or {}).get("dash_mux"):
        # A DASH HEAD IS ITS OWN FILE, never the prefix of `entry_url`. Its
        # `moov` indexes the muxed video+audio file that was produced here; the
        # upstream the splice would continue with is the video-only stream (or a
        # playlist), i.e. a DIFFERENT incarnation. Splicing them is exactly the
        # `MEDIA_ERR_DECODE` failure `_prog_head_stale_reason` guards against, and
        # the `total != clen` test would additionally DELETE a perfectly good head.
        # DASH-only rows are served by the session's own mux (`stream.mp4` ->
        # `_ensure_youtube_preview_mux`), which builds its file for that session.
        return None
    bin_path, total, meta = found
    stale = _prog_head_stale_reason(session.entry_url, total, meta)
    if stale:
        # Never mix the cached `moov` with bytes from another incarnation of the
        # file (see `_prog_head_stale_reason`). Dropping it here is what lets the
        # next warm rebuild it: `kickoff_youtube_prog_head_warm` early-returns on
        # any cached head, so a stale one would otherwise be trusted forever.
        freed = _drop_head(bin_path)
        logger.warning(
            "prog head stale %s h=%d: %s — dropped %d B, serving upstream",
            vid, height, stale, freed,
        )
        return None
    head_len = bin_path.stat().st_size
    bounds = _prog_head_range(range_header, head_len, total)
    if bounds is None:
        return None  # beyond the cached head — plain upstream path
    start, end = bounds
    # A PLAYLIST UPSTREAM IS NOT THE FILE THE HEAD WAS CAPTURED FROM. YouTube's
    # `entry_url` is a media playlist, so splicing "everything past the head"
    # would append that playlist's TEXT to the MP4 head and declare a length the
    # splice can never fill. Serve the cached head alone, as a complete prefix:
    # the first frame never waits on an upstream that has nothing to give, and
    # the session's own resolve/mux answers the rest.
    if end >= head_len and ".m3u8" in (getattr(session, "entry_url", "") or "").lower():
        end = head_len - 1

    def _generate():
        head_end = min(end, head_len - 1)
        remaining = head_end - start + 1
        # Measured 2026-10-21 (VOD k3gYX1c0wKI, 8.02 MB leading moov): the cached
        # head left the disk at 8.0 MB/s, and the FIRST byte past it cost 3.2 s —
        # a fresh mid-file range against googlevideo. The player had been reading
        # ahead, so that open landed inside the buffering window as a freeze
        # right after the cached head. Opening it WHILE the head is streaming
        # costs nothing on the first byte (a thread, not a wait) and removes the
        # stall from the splice point.
        splice_from = head_len if end >= head_len else None
        holder: dict = {}
        opener = None
        cancelled = threading.Event()
        if splice_from is not None:
            def _open_splice() -> None:
                try:
                    resp = deps.open_upstream(
                        session,
                        session.entry_url,
                        f"bytes={splice_from}-{'' if end == total - 1 else end}",
                    )
                    if cancelled.is_set():
                        try:
                            resp.close()
                        except OSError:
                            logger.debug("session: swallowed in a best-effort path", exc_info=True)
                        return
                    holder["resp"] = resp
                except Exception as exc:  # noqa: BLE001 — surfaced at the splice
                    holder["error"] = exc

            opener = threading.Thread(
                target=_open_splice, name="prog-head-splice", daemon=True
            )
            opener.start()
        resp = None
        try:
            with open(bin_path, "rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(262144, remaining))
                    if not chunk:
                        break
                    yield chunk
                    remaining -= len(chunk)
            if splice_from is None:
                return
            from services.preview.hls import (
                _UPSTREAM_SEGMENT_DEADLINE_SEC,
                _iter_upstream_bounded,
            )

            opener.join(timeout=_PROG_HEAD_SPLICE_JOIN_S)
            resp = holder.get("resp")
            if resp is None:
                err = holder.get("error")
                if err is not None:
                    raise err
                raise RuntimeError("preview upstream splice did not open in time")
            # Wall-clock watchdog — same stall bound as segment fetches — AND a
            # BYTE BUDGET. The splice opens an upstream range and forwards what
            # comes back; when the upstream honours the range loosely (or answers
            # 200 with the whole body) the response carried MORE bytes than the
            # Content-Length we declared, and uvicorn raised
            # `RuntimeError: Response content longer than Content-Length`
            # mid-stream - the player then saw a truncated/garbled body (measured
            # 2026-10-31 in the dev stack's own traceback). The declared length is
            # the contract, so the generator enforces it.
            budget = max(0, end - start + 1) - (head_end - start + 1)
            for chunk in _iter_upstream_bounded(
                resp, _UPSTREAM_SEGMENT_DEADLINE_SEC, session.entry_url[:80]
            ):
                if not chunk:
                    continue
                if len(chunk) > budget:
                    chunk = chunk[:budget]
                if chunk:
                    yield chunk
                budget -= len(chunk)
                if budget <= 0:
                    break
        finally:
            if opener is not None:
                cancelled.set()
            if resp is not None:
                try:
                    resp.close()
                except OSError:
                    logger.debug("session: swallowed in a best-effort path", exc_info=True)

    status = 206 if (range_header or start or end < total - 1) else 200
    hdrs = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Range": f"bytes {start}-{end}/{total}",
        "Content-Length": str(end - start + 1),
    }
    if not range_header and start == 0 and end == total - 1:
        status = 200
        hdrs.pop("Content-Range", None)
    return _generate, "video/mp4", hdrs, status, lambda: None
# Import-time self-check: a missing prog-head must read as a miss. The root
# resolver now touches settings/deps (unreachable mid-import) — pin the root
# to the temp dir for the check only.
_orig_preview_root = preview_root
preview_root = lambda: Path(os.environ.get("TEMP") or "/tmp")  # type: ignore[assignment]
try:
    assert _prog_head_lookup("__none__", 360) is None
    assert _prog_head_status("__none__") is None
finally:
    preview_root = _orig_preview_root
