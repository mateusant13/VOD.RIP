"""Twitch/Kick VOD-head cache: the first ~6 s of the resolved stream on disk.

`prog_head` covers YouTube, where the playable prefix is a byte range of ONE
muxed MP4 URL. Twitch and Kick VODs are HLS, so the same "first seconds play
instantly" needs a different unit: the EXT-X-MAP init plus the first media
segments of the picked variant. This module keeps that prefix in ONE file
(`<platform>_<vod_id>_<height>.bin`) with a sidecar JSON that records, for every
cached segment, its upstream URL -> (offset, length) inside the file, and the
EXTINF seconds actually covered (`head_seconds`). The URL is indexed exact AND
without its signed query (`_segment_key`), because Twitch/Kick rotate the
signature between resolves and a head that cannot be found is a head that is not
warmed.

Layout, TTL, budget, eviction grace, stall bound and the `Range` arithmetic are
prog_head's — imported, not re-derived, so the two tiers cannot drift.

Two serve paths read it:

* HLS (`proxy.open_segment_proxy`): `lookup_segment` returns the exact bytes the
  CDN would have returned for a cached segment URL, so the first segments of a
  preview come from disk instead of the network.
* progressive (Twitch clips): `try_vod_head_proxy` serves `Range` requests from
  the file and splices the live upstream exactly like `_try_prog_head_proxy`.

The rung is deliberate. `prefetch_cache` (the archive-driven pass over the 8
newest VODs per channel) stores the 720p ladder plus the media-playlist text:
that serves the UP-SWITCH. The player, though, opens on the LOWEST rung
(`session._prewarm_open_rung_url`), so the 720 bytes answer nothing at click
time - measured 2026-11-08 on Twitch 2922748981 and Kick 46d4e928: the open
rung's first segment had 0 prefetch hits and 1 head hit. This module therefore
warms the rung the player opens, at ~360 KB per VOD instead of ~4.3 MB.

Import order: `proxy.py` imports this module lazily at CALL time, and this
module imports the session layer only inside its functions, so no cycle.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from services.preview._state import preview_root
from services.preview import prog_head as _prog_head_budget
from services.preview.prog_head import (
    _HEAD_TARGET_SEC,
    _budget_allows,
    _enforce_dir_budget,
    _head_bytes_per_sec,
    _head_bytes_target,
    _PROG_HEAD_MIN_EVICT_AGE_SEC,
    _prog_head_range,
)

if TYPE_CHECKING:
    from services.preview.session import PreviewSession

logger = logging.getLogger(__name__)

# Same tier rules as prog_head (one convention, not two).
_VOD_HEAD_TTL_SEC = 86400
# Same fleet-pass arithmetic as prog_head: 45 channels x (twitch + kick) x 8
# newest = 720 heads. Measured 2026-11-08: the open-rung head is ~360 KB plus its
# media playlist (Twitch 89 KB, Kick 207 KB) ~= 0.5 MB/head -> 360 MB per pass.
# 1 GiB holds that with room for the 720p rung when a session opens on it,
# and the free-space shrink in `_budget_limit` stays the real guard.
_VOD_HEAD_MAX_BYTES = 1024 * 1024 * 1024
_VOD_HEAD_MIN_BYTES = 64 * 1024
_VOD_HEAD_STALL_S = 90.0
_VOD_HEAD_SPLICE_JOIN_S = 30.0
# HLS segments are 2 s (Twitch/Kick) to 4-6 s: never pull more than this many
# while chasing the target, so a 6 s target cannot become a 10-segment download
# on a playlist that declares long segment durations.
_VOD_HEAD_MAX_SEGMENTS = 8
_VOD_HEAD_MAX_PLAYLIST_BYTES = 4 * 1024 * 1024
# Same lifetime as the head it belongs to (one convention: `_VOD_HEAD_TTL_SEC`).
_VOD_HEAD_PLAYLIST_TTL_SEC = _VOD_HEAD_TTL_SEC
# An OPEN media playlist (no `#EXT-X-ENDLIST`) is served only inside this
# window, and only because the WRITE side stored it for a row whose resolve
# said "VOD" (`_warm_hls` passes `allow_open=True`; Twitch serves completed
# VODs in DVR shape). The risk the old wholesale ENDLIST refusal covered is a
# body captured while the row was still RECORDING: its window is frozen at
# capture time, so serving it later hides the seconds added since. That hazard
# is bounded here instead of refused: 6 h is exactly
# `warm_refresher.HEAD_REFRESH_AFTER_SEC`, the age at which the freshness pass
# re-captures the row anyway - so any open body this rule refuses is one the
# refresher is already replacing, and no open body outlives the capture it came
# from by more than the refresher's own re-capture window.
_VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC = 6 * 3600.0
# Global sanity bound (owner decision 2026-11-08): a head may never cache more
# than 30 s of media, so a mis-derived target cannot turn a warm into "download
# half the VOD". Whole segments may overshoot the 5-8 s window (Twitch/Kick are
# 10 s segments and must not be truncated: a 4 s hole at the splice is a visible
# freeze); the bound only rejects pathological playlists.
_VOD_HEAD_MAX_SEC = 30.0
# The head is warmed at the LOWEST playable rendition: the preview pins HLS to
# the lowest level (`pinHlsToLowestLevel`), and 45 channels x 3 platforms x 8
# videos at 720p would be ~4 GB of instant-play prefixes for the same first
# frame. 0 selects the shortest tier in `_pick_variant_by_height`.
_HEAD_LOWEST_HEIGHT = 0

_VOD_HEAD_INFLIGHT: Dict[str, threading.Event] = {}
_VOD_HEAD_LOCK = threading.Lock()
# (Budget refusals live in prog_head's map - see `_note_budget_refusal` below.)
# Upstream segment URL -> (bin path, offset, length) for the whole cache,
# refreshed per (platform, video) at most this often. Keyed by prefix so a
# player's segment requests do not re-read a JSON per segment.
_SEGMENT_INDEX: Dict[str, Tuple[float, dict]] = {}
_SEGMENT_INDEX_LOCK = threading.Lock()
_SEGMENT_INDEX_TTL_SEC = 60.0
_SEGMENT_INDEX_MAX = 512

_TWITCH_VOD_RE = re.compile(r"twitch\.tv/(?:[^/]+/)?videos/(\d+)", re.I)
_TWITCH_USHER_RE = re.compile(r"usher\.ttvnw\.net/vod/(?:v\d+/)?(\d+)", re.I)
# A CLIP IS A WARMABLE IDENTITY (see `vod_identity`): both spellings the client
# and the channel listing produce. The slug is the id, because it is what the
# signed variant URL and the on-disk head key on.
_TWITCH_CLIP_RE = re.compile(r"twitch\.tv/[^/?#]+/clip/([^/?#]+)", re.I)
_CLIPS_HOST_RE = re.compile(r"clips\.twitch\.tv/([^/?#]+)", re.I)
_KICK_VOD_RE = re.compile(
    r"kick\.com/(?:[^/?#]+/)?videos?/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})",
    re.I,
)
# A KICK CLIP IS AN IDENTITY TOO, and without it 100 saved clips were planned by
# NOTHING. MEASURED 2026-11-15: the saved channels carry 100 `content_kind=clip`
# Kick rows, `_is_warmable_row` says True for every one of them, and
# `vod_identity` answered None for all 100 because the Kick branch only tried the
# VOD spellings — so the row was counted `unsupported` and dropped before the
# plan, while `build_plan`'s kind budgets already reserve 8 clip slots per
# channel. The id is the clip id (`clip_...`), which is what the upstream
# `clips.kick.com` playlist and the on-disk head key on.
_KICK_CLIP_RE = re.compile(r"kick\.com/[^/?#]+/clips?/([^/?#]+)", re.I)
# The new Kick VOD URL shape the client actually sends:
# `https://kick.com/<slug>?video=<uuid>`. `extract_vod_id` (kick_api_service)
# understands it, and so must the cache key or every warm would be a miss.
_KICK_QUERY_VOD_RE = re.compile(
    r"[?&](?:video|video_id)=([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", re.I
)
_INTRO_MAP_RE = re.compile(r'#EXT-X-MAP:URI="([^"]+)"')
_MASTER_STREAM_INF_RE = re.compile(
    r"#EXT-X-STREAM-INF:([^\r\n]*)[\r\n]+([^#\r\n][^\r\n]*)"
)


def _vod_head_dir() -> Path:
    return preview_root() / "vod_head"


# --- the head directory's listing, shared by every probe ---------------------
# Measured 2026-11-10 (watcher dm-d861d47dcd1f2ffea712): the dir held 1 429
# entries and ONE `GET /api/preview/warm/status` globbed it TWICE (the head and
# the playlist), so a single probe cost 278 (youtube) to 613 (kick) disk
# operations in 8-23 ms. The client asks this before every click and the gate
# asks it per row, so a wave of probes made the API the box's top IOPS producer
# - 63 010 ops/s at 13.1 MB/s, against a steady state of 137 ops/s measured on
# the same pid minutes later.
#
# One listing now serves every probe inside the window. A write in THIS process
# invalidates it, so a warm that lands is visible on the very next probe (the
# gate reads status before and after a warm and must see the transition); the
# TTL only bounds how long a listing written by another process can be missed.
_INDEX_TTL_SEC = 2.0
_index_lock = threading.Lock()
_index_cache: dict = {"at": 0.0, "key": None, "names": ()}


def invalidate_head_index() -> None:
    """Forget the cached listing; the next probe re-reads the directory."""
    with _index_lock:
        _index_cache["at"] = 0.0


def _vod_head_names() -> tuple:
    """The directory's entry NAMES (no glob, no stat), from a short index.

    Keyed by the directory PATH as well as the clock: a re-pointed root (test
    fixture, second profile) must never read the previous root's names.
    """
    directory = _vod_head_dir()
    key = str(directory)
    with _index_lock:
        now = time.time()
        if (
            _index_cache["names"]
            and _index_cache.get("dir") == key
            and now - float(_index_cache["at"]) < _INDEX_TTL_SEC
        ):
            return _index_cache["names"]
    try:
        with os.scandir(directory) as it:
            names = tuple(e.name for e in it)
    except OSError:
        names = ()
    with _index_lock:
        _index_cache.update(at=time.time(), names=names, dir=key)
    return names


def _vod_head_matching(prefix: str, suffix: str) -> list:
    """Names starting with *prefix* and ending with *suffix* (no stat)."""
    return [n for n in _vod_head_names() if n.startswith(prefix) and n.endswith(suffix)]


def vod_identity(url: str, platform: str = "") -> Optional[Tuple[str, str]]:
    """Return ("Twitch"|"Kick", vod_id) for a VOD page or resolved URL.

    A TWITCH CLIP IS AN IDENTITY TOO, and it is the thing that let a clip row be
    warmed at all: `_warm_progressive` already carries a documented "Direct MP4
    (Twitch clip)" path (it keeps `index + _HEAD_TARGET_SEC` of bytes), but the
    identity gate answered None for every clip URL, so that path was unreachable
    from the warm — a clip row was planned and then warmed by nothing. Measured
    2026-11-15: the one clip that missed the warm was the only FAIL arm of an
    eleven-arm run at 3 435 ms; with `index + 6 s` of bytes on disk the same row
    answers create=13-31 ms / ready=3 ms.

    The id is the clip SLUG, which is what the upstream URL and the on-disk head
    both key on (`_vod_head_paths` sanitises it). Both spellings are accepted:
    `twitch.tv/<channel>/clip/<slug>` and `clips.twitch.tv/<slug>`. A KICK clip
    (`kick.com/<slug>/clips/<clip_id>`) is an identity for the same reason; its
    platform branch below answers it.
    """
    raw = (url or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if "kick.com" in low or str(platform or "").lower() == "kick":
        m = _KICK_VOD_RE.search(raw) or _KICK_QUERY_VOD_RE.search(raw)
        if m:
            return "Kick", m.group(1).lower()
        m = _KICK_CLIP_RE.search(raw)
        if m:
            return "Kick", m.group(1).lower()
        return None
    m = _TWITCH_VOD_RE.search(raw) or _TWITCH_USHER_RE.search(raw)
    if m:
        return "Twitch", m.group(1)
    m = _TWITCH_CLIP_RE.search(raw) or _CLIPS_HOST_RE.search(raw)
    if m:
        return "Twitch", m.group(1)
    return None


def _vod_head_paths(platform: str, vid: str, height: int) -> Tuple[Path, Path]:
    base = _vod_head_dir() / f"{platform.lower()}_{vid}_{height}"
    return base.with_suffix(".bin"), base.with_suffix(".json")


def _vod_head_meta(platform: str, vid: str, height: int) -> Optional[dict]:
    """Fresh, complete meta for one tier — the on-disk contract, no network."""
    bin_path, meta_path = _vod_head_paths(platform, vid, height)
    try:
        if not bin_path.is_file() or not meta_path.is_file():
            return None
        if time.time() - bin_path.stat().st_mtime > _VOD_HEAD_TTL_SEC:
            return None
        size = bin_path.stat().st_size
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if size < _VOD_HEAD_MIN_BYTES or int(meta.get("bytes") or 0) <= 0:
            return None
        meta["path"] = str(bin_path)
        meta["bin_bytes"] = size
        return meta
    except Exception:  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — a corrupt or unreadable cache entry must read as "not cached"; the caller re-warms instead of failing a click
        return None


def _best_vod_head(platform: str, vid: str) -> Optional[dict]:
    """The tier covering the most seconds among the cached heads for a VOD."""
    best: Optional[dict] = None
    try:
        names = _vod_head_matching(f"{platform.lower()}_{vid}_", ".json")
    except OSError:
        return None
    for meta_path in (Path(n) for n in names):
        try:
            height = int(meta_path.stem.rsplit("_", 1)[1])
        except (IndexError, ValueError):
            continue
        meta = _vod_head_meta(platform, vid, height)
        if not meta:
            continue
        if best is None or float(meta.get("head_seconds") or 0.0) > float(
            best.get("head_seconds") or 0.0
        ):
            best = meta
    return best


def head_age_sec(platform: str, vid: str) -> Optional[float]:
    """Age of the newest USABLE head for a VOD, seconds; None when there is none.

    Disk only (stat + one small JSON per tier). Reuses `_best_vod_head`'s
    on-disk contract — complete meta inside the TTL — so a caller can apply a
    freshness bound STRICTER than `_VOD_HEAD_TTL_SEC` (the refresher does: the
    head bytes do not go stale, but a bound is how a rotated upstream URL is
    re-captured without re-deriving what "usable" means here).
    """
    best = _best_vod_head(platform, vid)
    if not best:
        return None
    try:
        return max(0.0, time.time() - Path(best["path"]).stat().st_mtime)
    except (OSError, KeyError, TypeError):
        return None


def head_is_progressive(platform: str, vid: str) -> bool:
    """True when this row's warmed head is a DIRECT MP4, so it HAS no playlist.

    A PROGRESSIVE ROW IS WHOLE WITHOUT A PLAYLIST, and reading it as half-warm
    is what made every such row cold forever. MEASURED 2026-11-15: Twitch's
    resolver hands back a progressive `index.mp4` (`source:
    .../landscape/h264/360/index.mp4`, `segments: []`, `bytes: 270000`,
    `head_seconds: 6.0`) — the head IS the first 6 s of the file, there is no
    master to follow and `_store_playlist` is never called on this path, because
    `_warm_progressive` has nothing to store. `warm_refresher.head_is_fresh`
    demanded `playlist_age_sec(...) is not None` for EVERY row, so a progressive
    row answered `(False, 0.02)` one millisecond after a successful capture and
    was re-captured on every pass, forever, while `/api/preview/warm` counted it
    `captured`. The 0-of-60 and 149-warmable-but-cold readings on this box are
    that loop, not a slow warm.

    Disk only: the tier's own meta names the source, which is the same fact
    `head_age_sec` already reads (`_best_vod_head`). No network, no resolve.
    """
    best = _best_vod_head(platform, vid)
    if not best:
        return False
    return _is_progressive_url(str(best.get("source") or ""))


def playlist_age_sec(platform: str, vid: str) -> Optional[float]:
    """Age of the newest stored playlist for a VOD, seconds; None when none.

    The other half of the click (see "playlists" above): a head with no
    playlist still pays the 250-437 ms upstream playlist fetch on open, so the
    refresher's freshness test needs both halves and not just the bytes.
    """
    try:
        ages: List[float] = []
        # ONE directory scan serves every row in a pass. `Path.glob` here was
        # the defect: it walks the whole 1 922-entry head directory per CALL,
        # and the refresher calls this once per row per pass (~300 rows), so a
        # single pass paid ~577 k `scandir` entries of directory gets. Measured
        # 2026-11-12 on the live dev API (pid 39588, `py-spy` stack inside
        # `warm_refresher.run_pass` -> `head_is_fresh` -> `playlist_age_sec` ->
        # `pathlib.glob`): **738.9 MB read and 17.58 s CPU in 30 s** while the
        # API served nothing, i.e. the refresher was the busiest reader on the
        # box. `_vod_head_names()` already keeps a 2 s name index for exactly
        # this reason and the sibling `_vod_head_matching` uses it - this call
        # was the one place that bypassed it.
        prefix = f"{(platform or '').lower()}_{vid}_pl_"
        for name in _vod_head_names():
            if not (name.startswith(prefix) and name.endswith(".m3u8")):
                continue
            try:
                ages.append(time.time() - (_vod_head_dir() / name).stat().st_mtime)
            except OSError:
                continue
    except OSError:
        return None
    return min(ages) if ages else None


def _vod_head_enforce_budget() -> None:
    _enforce_dir_budget(_vod_head_dir(), _VOD_HEAD_MAX_BYTES, "vod head")


def prune_vod_heads(
    keep_keys: set, *, min_age_sec: float = _PROG_HEAD_MIN_EVICT_AGE_SEC
) -> Tuple[int, int]:
    """Delete Twitch/Kick head tiers the warm plan no longer names.

    Owner order 2026-11-23: "make sure the warm never just grows forever of the
    previews." Every file of an unplanned identity goes — the tier's `.bin`
    and `.json`, its `_pl_*.m3u8` bodies and its `.hls_master.json` class file.
    Splitting those groups left orphaned playlists and class files behind, and
    the byte budget only trims under pressure, so the tier never shrank back to
    the plan. A file younger than the 180 s in-flight grace survives even when
    its key is unplanned: it may be a write still in progress.

    Returns (heads, bytes): one head per key that lost a file, and the exact
    bytes unlinked. Never raises.
    """
    keep = set(keep_keys or ())
    cutoff = time.time() - max(0.0, float(min_age_sec))
    heads = 0
    freed = 0
    try:
        victims: dict = {}
        with os.scandir(_vod_head_dir()) as entries:
            for entry in entries:
                name = entry.name
                if name.endswith(".m3u8") and "_pl_" in name:
                    key = name.split("_pl_", 1)[0]
                elif name.endswith((".bin", ".json")):
                    stem = name.rsplit(".", 1)[0]
                    key = (
                        stem[: -len(".hls_master")]
                        if stem.endswith(".hls_master")
                        else stem.rsplit("_", 1)[0]
                    )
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
        logger.debug("vod head: prune failed", exc_info=True)
    if heads:
        invalidate_head_index()
    return heads, freed


def _budget_refused_key(platform: str, vid: str) -> str:
    return f"{platform.lower()}_{vid}"


# ONE refusal map for both tiers (prog_head's): the reason a status reads must
# not depend on which module happened to record it.
def _note_budget_refusal(platform: str, vid: str) -> None:
    _prog_head_budget._note_budget_refusal(_budget_refused_key(platform, vid))


def _budget_refused(platform: str, vid: str) -> bool:
    return _prog_head_budget._budget_refused(_budget_refused_key(platform, vid))


def _clear_budget_refusal(platform: str, vid: str) -> None:
    _prog_head_budget._clear_budget_refusal(_budget_refused_key(platform, vid))


def _variant_bytes_per_sec(fmt: dict) -> float:
    """Declared rate of a variant: BANDWIDTH (bit/s) or Twitch's `tbr` (kbit/s)."""
    try:
        bw = float(fmt.get("bandwidth") or 0)
    except (TypeError, ValueError):
        bw = 0.0
    if bw <= 0:
        try:
            tbr = float(fmt.get("tbr") or 0) * 1000.0
        except (TypeError, ValueError):
            tbr = 0.0
        bw = tbr
    return bw / 8.0 if bw > 0 else 0.0


def _fits_budget(need_estimate: int, platform: str, vid: str) -> bool:
    """Pre-fetch budget gate. Trims first; refuses (and remembers) otherwise."""
    if _budget_allows(
        _vod_head_dir(), _VOD_HEAD_MAX_BYTES, "vod head", need_estimate
    ):
        return True
    _note_budget_refusal(platform, vid)
    logger.info(
        "vod head warm: budget full — refusing %s %s (%d B needed)",
        platform, vid, need_estimate,
    )
    return False


def kickoff_vod_head_warm(
    url: str,
    prefer_height: int = 720,
    platform: str = "",
    resolved: Optional[Tuple] = None,
) -> None:
    """Background: cache the first `_HEAD_TARGET_SEC` of a Twitch/Kick VOD.

    The head is always taken from the LOWEST playable rendition, so
    `prefer_height` is accepted only for the caller's convenience (the preview
    pins HLS to the lowest level). `resolved` lets a caller that already ran the
    platform resolve (Kick's API, the batch route) skip a second round trip; it
    is the `resolve_stream_info` tuple shape.
    """
    ident = vod_identity(url, platform)
    if not ident:
        return
    plat, vid = ident
    height = int(prefer_height or 720)
    if _best_vod_head(plat, vid) is not None or _budget_refused(plat, vid):
        return
    key = f"vodhead:{plat}:{vid}"
    with _VOD_HEAD_LOCK:
        if key in _VOD_HEAD_INFLIGHT:
            return
        done = threading.Event()
        _VOD_HEAD_INFLIGHT[key] = done

    def _run() -> None:
        from deps import WARM_WORK_SEMAPHORE

        try:
            with WARM_WORK_SEMAPHORE:
                _vod_head_warm(url, plat, vid, height, resolved=resolved)
        finally:
            with _VOD_HEAD_LOCK:
                _VOD_HEAD_INFLIGHT.pop(key, None)
            done.set()

    from deps import GESTURE_WARM_EXECUTOR

    GESTURE_WARM_EXECUTOR.submit(_run)


def warm_vod_head_blocking(
    url: str,
    prefer_height: int = 720,
    platform: str = "",
    resolved: Optional[Tuple] = None,
) -> bool:
    """Synchronous head warm on the CALLER's thread. True when a head is on disk.

    `kickoff_vod_head_warm` is the gesture path: it submits, returns, and skips
    an existing head because a hover must cost nothing. The continuous
    refresher needs the opposite contract — it decides freshness from its own
    bound (`head_age_sec`) and then waits for the bytes, so a serial pass can
    pace itself and its log can say what each row cost.

    Coalescing is the same single-flight map: a second caller waits for the
    leader and re-reads the disk instead of fetching the same segments twice.
    """
    ident = vod_identity(url, platform)
    if not ident:
        return False
    plat, vid = ident
    height = int(prefer_height or 720)
    if _budget_refused(plat, vid):
        return False
    key = f"vodhead:{plat}:{vid}"
    with _VOD_HEAD_LOCK:
        done = _VOD_HEAD_INFLIGHT.get(key)
        leader = done is None
        if leader:
            done = threading.Event()
            _VOD_HEAD_INFLIGHT[key] = done
    if not leader:
        done.wait(timeout=_VOD_HEAD_STALL_S + 30.0)
        return head_age_sec(plat, vid) is not None

    from deps import WARM_WORK_SEMAPHORE

    ok = False
    try:
        with WARM_WORK_SEMAPHORE:
            ok = _vod_head_warm(url, plat, vid, height, resolved=resolved)
    except Exception:  # noqa: BLE001 - a warm must never raise into its caller
        logger.info("vod head blocking warm failed %s %s", plat, vid, exc_info=True)
    finally:
        with _VOD_HEAD_LOCK:
            _VOD_HEAD_INFLIGHT.pop(key, None)
        done.set()
    return bool(ok)


def _vod_head_warm(
    url: str,
    platform: str,
    vid: str,
    height: int,
    resolved: Optional[Tuple] = None,
) -> bool:
    try:
        if resolved is not None:
            master, headers, resolved_platform, variants, kind = resolved[:5]
        else:
            from services.preview.session import resolve_stream_info

            master, headers, resolved_platform, variants, kind, _info = (
                resolve_stream_info(
                    url, prefer_height=height, priority="background"
                )
            )
    except Exception as exc:
        logger.debug("vod head warm: resolve failed for %s: %s", url[:80], exc)
        # A HEAT FAILURE IS NOT ALWAYS A WARM FAILURE: a terminal `TwitchVodUnavailable`
        # / `KickVideoUnavailable` here means the row is DEAD, and the channel list
        # only stops showing it when that verdict is persisted. Measured 2026-11-15:
        # the owner's top-8 census read 477/544 with 50 Twitch misses, and eight of
        # them were `harufoxy` rows whose resolve answers `TwitchVodUnavailable —
        # removed, expired, or sub-only`; nothing had ever marked them, so the grid
        # kept listing tiles that can never play. `remember_gone` is the single
        # writer the session resolve already uses for exactly this verdict, and it
        # refuses transient failures by construction (`is_terminal_gone`).
        try:
            from services import vod_availability

            if vod_availability.is_terminal_gone(exc, url):
                vod_availability.remember_gone(url, f"{type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001 - a marker must never break the warm
            logger.debug("vod head warm: gone marker skipped url=%s", url[:80], exc_info=True)
        return False
    platform = resolved_platform or platform
    if kind == "progressive" or _is_progressive_url(master):
        return _warm_progressive(url, platform, vid, height, master, headers, variants)
    return _warm_hls(url, platform, vid, height, master, headers, variants)


def _is_progressive_url(url: str) -> bool:
    path = (url or "").split("?", 1)[0].lower()
    return path.endswith((".mp4", ".m4a", ".webm"))


def _pick_variant(variants: List[dict], prefer_height: int) -> Tuple[str, dict]:
    """The variant URL closest to *prefer_height*, reusing the session picker.

    Audio-only renditions (no `RESOLUTION`, height 0) are dropped whenever a
    video tier exists: a head with no video frame is not the owner's "first
    seconds of the video". A height of 0 therefore means "lowest VIDEO tier".
    """
    entries = [
        (int(v.get("height") or 0), v.get("url") or "")
        for v in variants
        if v.get("url")
    ]
    video_entries = [e for e in entries if e[0] > 0]
    if video_entries:
        entries = video_entries
    picked = ""
    try:
        from services.preview.session import _pick_variant_by_height

        picked = _pick_variant_by_height(entries, prefer_height=prefer_height) or ""
    except Exception:
        logger.debug("vod head: variant picker unavailable", exc_info=True)
    if not picked:
        picked = next((u for h, u in entries if u), "")
    fmt = next((v for v in variants if (v.get("url") or "") == picked), {})
    return picked, fmt


# --- the warm's transport: ONE handshake per host, not one per request -------
# MEASURED 2026-11-28 on a live Kick clip head (`clips.kick.com`, the exact
# three tagged ranges `_warm_hls` asks for): per-call
# `cffi_requests.get(impersonate="chrome")` answered them in 121 / 80 / 89 ms,
# the SAME three ranges on ONE reused `curl_cffi.Session` in 20 / 23 / 29 ms.
# The difference is TCP+TLS setup, not bytes: a 3-request row paid 4 handshakes
# (~290 ms of a 376 ms row), and a pass pays that once per REQUEST, not per row,
# while the head it lands is only ~300-400 KB.
_SESSION_LOCAL = threading.local()


def _thread_session():
    """This worker thread's curl_cffi Session, or None when it is unusable.

    Per THREAD, not per module: `WARM_WORK_SEMAPHORE` lets eight warms run at
    once and a curl_cffi handle is not shared across threads. `None` keeps the
    old per-call path, so a build without curl_cffi still warms.
    """
    sess = getattr(_SESSION_LOCAL, "sess", None)
    if sess is not None:
        return sess
    try:
        from services.http_pool import cffi_session

        sess = cffi_session()
    except Exception:  # noqa: BLE001 - a transport helper must never break a warm
        logger.debug("vod head: session pool unavailable", exc_info=True)
        return None
    _SESSION_LOCAL.sess = sess
    return sess


def _drop_thread_session() -> None:
    """Forget the pooled session so the next request re-handshakes."""
    _SESSION_LOCAL.sess = None


def _fetch(
    url: str,
    headers: dict,
    *,
    range_header: Optional[str] = None,
    stream: bool = False,
):
    from curl_cffi import requests as cffi_requests

    hdrs = dict(headers or {})
    if range_header:
        hdrs["Range"] = range_header
    sess = _thread_session()
    if sess is not None:
        try:
            return sess.get(url, headers=hdrs, stream=stream, timeout=(10, 30))
        except Exception:  # noqa: BLE001 - a CDN drops an idle pooled socket
            # Across a 6 h refresh gap the kept-alive socket is long gone;
            # curl_cffi retries a stale connection itself, so reaching here means
            # the pool is genuinely broken. One fresh session is the retry, and a
            # second failure is the caller's to report.
            logger.debug("vod head: pooled fetch failed, re-handshaking", exc_info=True)
            _drop_thread_session()
            sess = _thread_session()
            if sess is not None:
                return sess.get(url, headers=hdrs, stream=stream, timeout=(10, 30))
            raise
    return cffi_requests.get(
        url,
        headers=hdrs,
        impersonate="chrome",
        stream=stream,
        timeout=(10, 30),
    )


def _fetch_text(url: str, headers: dict) -> Optional[str]:
    try:
        resp = _fetch(url, headers)
        try:
            if resp.status_code not in (200, 206):
                return None
            body = resp.content
        finally:
            resp.close()
    except Exception as exc:
        logger.debug("vod head: playlist fetch failed %s: %s", url[:80], exc)
        return None
    if not body or len(body) > _VOD_HEAD_MAX_PLAYLIST_BYTES:
        return None
    return body.decode("utf-8", errors="replace")


def _parse_master_variants(text: str, base_url: str) -> List[dict]:
    """`#EXT-X-STREAM-INF` pairs from a master playlist (height + URL)."""
    out: List[dict] = []
    for attrs, uri in _MASTER_STREAM_INF_RE.findall(text):
        m = re.search(r"RESOLUTION=\d+x(\d+)", attrs)
        height = int(m.group(1)) if m else 0
        bw = re.search(r"BANDWIDTH=(\d+)", attrs)
        out.append(
            {
                "height": height,
                "url": urljoin(base_url, uri.strip()),
                "bandwidth": int(bw.group(1)) if bw else 0,
            }
        )
    return out


def _media_playlist(
    master_url: str, headers: dict, prefer_height: int
) -> Optional[Tuple[str, str, dict, str]]:
    """(media playlist URL, its text, picked variant, master text)."""
    text = _fetch_text(master_url, headers)
    if not text:
        return None
    if "#EXT-X-STREAM-INF" not in text:
        return master_url, text, {}, ""  # already a media playlist
    variants = _parse_master_variants(text, master_url)
    if not variants:
        return None
    picked, fmt = _pick_variant(variants, prefer_height)
    if not picked:
        return None
    media_text = _fetch_text(picked, headers)
    return (picked, media_text, fmt, text) if media_text else None


# --- playlists ---------------------------------------------------------------
# A VOD's MEDIA PLAYLIST is the other half of the click: measured 2026-11-08 on
# this box, the upstream media playlist cost 250-437 ms while the cached first
# segment itself came off disk in 16 ms. The warm already downloads the text to
# find the segments, so it keeps it: keyed by the exact upstream URL (a rung's
# playlist URL is stable across resolves, the same fact `prefetch_cache` relies
# on) and served through the same per-session rewrite as the normal path.
#
# VOD-only by construction at the DEFAULT path: a body without
# `#EXT-X-ENDLIST` is live or a growing VOD, whose window moves. `allow_open`
# is the write-side decision that the body belongs to a finished VOD anyway
# (Twitch serves completed VODs in DVR shape), and `_playlist_servable` is the
# ONE rule both sides ask, so the reader can never accept a body the writer
# would have refused.
def _playlist_path(platform: str, vid: str, url: str) -> Path:
    digest = hashlib.sha1((url or "").encode("utf-8")).hexdigest()[:20]
    return _vod_head_dir() / f"{platform.lower()}_{vid}_pl_{digest}.m3u8"


def _playlist_servable(text: str, age_sec: float, *, open_certified: bool) -> bool:
    """Is this stored playlist body still the truth for its row?

    One rule, two callers, so write and read cannot drift:
    - A COMPLETE body (`#EXT-X-ENDLIST`) is served until the head TTL.
    - An OPEN body is served only when the writer certified it
      (`open_certified`) AND it is inside
      `_VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC`. Past that bound the frozen
      window may hide minutes added after capture, so the caller must go
      upstream instead - the freshness pass is re-capturing the row by then.

    `age_sec` is the body's own write stamp: `_store_playlist` publishes with
    `os.replace`, so mtime IS the capture time and no second provenance record
    exists (or is needed) on disk.
    """
    if "#EXT-X-ENDLIST" in text:
        return 0.0 <= age_sec <= _VOD_HEAD_PLAYLIST_TTL_SEC
    return open_certified and 0.0 <= age_sec <= _VOD_HEAD_OPEN_PLAYLIST_MAX_AGE_SEC


def _store_playlist(
    platform: str, vid: str, url: str, text: str, *, allow_open: bool = False
) -> bool:
    """Keep a completed VOD's playlist text. Live/growing bodies are refused.

    `allow_open` is for a caller that ALREADY KNOWS the body belongs to a
    finished VOD. Twitch serves a VOD's media playlist in DVR shape — no
    `#EXT-X-ENDLIST` — even when the video is complete, so the ENDLIST test
    refused EVERY Twitch playlist and the row's second half never landed:
    MEASURED 2026-11-12 on `2926188923` (48 199 B) and `2926144864` (168 185 B),
    both `#EXTM3U`/`#EXT-X-VERSION:3`/`#EXT-X-TARGETDURATION:12-13` with no
    ENDLIST, both refused, while the same row's Kick/`hls_master` head stored
    its playlist fine. The cost was exact: `playlist_age_sec` answered None for
    every Twitch row, `head_is_fresh` therefore answered stale forever, and the
    click paid the upstream 250-437 ms playlist fetch the head exists to remove.
    A still-recording VOD never reaches here (`in_progress` keeps it off the
    plan), and the head itself only keeps the FIRST seconds, which a growing
    playlist also contains.

    The refusal rule is `_playlist_servable`, not a local ENDLIST test: a body
    stored here is by definition brand new (`age_sec=0.0`), and `allow_open` is
    the certification the reader later re-checks.
    """
    if not url or not text:
        return False
    if not _playlist_servable(text, 0.0, open_certified=allow_open):
        return False
    body = text.encode("utf-8")
    if len(body) > _VOD_HEAD_MAX_PLAYLIST_BYTES:
        return False
    try:
        _vod_head_dir().mkdir(parents=True, exist_ok=True)
        path = _playlist_path(platform, vid, url)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(body)
        os.replace(tmp, path)
        invalidate_head_index()
        return True
    except OSError:
        return False


# --- the `hls_master` class: the row's muxed media lives behind ONE master ----
#
# WHY (measured 2026-11-11, this box, `tmp/redwatch/probe_kick2.py`): Kick's
# production resolver returns `(master.m3u8, headers, "Kick", [], "hls", None)` —
# the variant list is EMPTY BY CONSTRUCTION, because the rungs are named inside
# the master. The coverage gate asked that empty list "is there a muxed tier?"
# and answered "no muxed tier at any height" for 14 cold Kick rows, i.e. the
# instrument inherited a YouTube-shaped question and reported a class that does
# not exist. The master shows the truth: every rung carries
# `CODECS="avc1.…,mp4a.40.2"` (both codecs) at 160-1080 and its media playlist
# ends with `#EXT-X-ENDLIST` (measured on `740b79a4…`, `c8b334f5…`, `6398d731…`
# and `fd077061…`: 2 801-4 483 segments each). `warm_vod_head_blocking` then
# landed a head for `fd077061…` in 6.6 s: `ready=true bytes=356 448 seconds=10.01
# playlist_cached=true`.
#
# So the class is a FACT ABOUT THE SOURCE SHAPE, not an "unwarmable" verdict: the
# row's head is the PLAYLIST half (`_warm_hls` follows the master, stores the
# media playlist and the first segments). Persisting it gives the status route a
# `head_mode` equivalent for Twitch/Kick rows and makes the gate's column name
# measured instead of invented. TTL on read, same discipline as every class.
_HLS_MASTER_TTL_SEC = 6 * 3600.0


def _hls_master_path(platform: str, vid: str) -> Path:
    """Class file for (platform, video). Deliberately NOT `<plat>_<vid>_*.json`:
    `_best_vod_head` and `_segment_index_for` glob that shape and would read a
    class file as a head tier."""
    return _vod_head_dir() / f"{(platform or '').lower()}_{vid}.hls_master.json"


def note_hls_master_tier(platform: str, vid: str, master: str) -> None:
    """Record that this row's muxed media arrives as ONE master playlist."""
    try:
        path = _hls_master_path(platform, vid)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_text(
            json.dumps(
                {
                    "ts": time.time(),
                    "reason": "hls_master",
                    "master": str(master or "")[:300],
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        invalidate_head_index()
    except OSError:
        logger.debug("vod head: could not record hls_master class", exc_info=True)


def hls_master_tier(platform: str, vid: str) -> Optional[dict]:
    """The fresh `hls_master` class body for (platform, video), else None.

    TTL ON READ, exactly like the YouTube classes in `prog_head`: a class older
    than `_HLS_MASTER_TTL_SEC` is deleted here and answers None, so a re-encoded
    or re-listed row is re-measured without a second expiry clock.
    """
    try:
        path = _hls_master_path(platform, vid)
        if not path.is_file():
            return None
        body = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - float(body.get("ts") or 0) >= _HLS_MASTER_TTL_SEC:
            path.unlink(missing_ok=True)
            invalidate_head_index()
            return None
        return body
    except Exception:  # noqa: BLE001  # impl-gate: allow-SUPPRESS-BROAD-EXCEPT — a predicate must never raise; an unreadable master reads as "not cached" and the caller fetches it again
        return None


def lookup_playlist(session: "PreviewSession", upstream_url: str) -> Optional[bytes]:
    """Rewritten playlist bytes for a warmed VOD, else None (miss -> upstream).

    Same contract as `prefetch_cache.lookup_prefetched_playlist`: the stored text
    is the UPSTREAM body, so it is rewritten for *this* session (local resource
    ids) exactly like a fresh fetch. Freshness is `_playlist_servable`, the same
    rule the writer applied, so an open (DVR-shaped) Twitch body the writer
    deliberately kept is served instead of paying the CDN round trip again:
    MEASURED 2026-11-26 on `twitch_2941449673` (2 498 B, no ENDLIST), upstream
    fetch p50 390 ms / max 562 ms against `_rewrite_playlist` 0.40 ms on the
    stored text - this refusal was ~82 % of the warm row's 282 ms p50.

    The certification `open_certified=True` is not an assumption: `_playlist_path`
    is only ever written by `_store_playlist`, whose default path refuses open
    bodies, so an open body at this path can only come from the `allow_open=True`
    caller that had already resolved the row as a VOD.
    """
    if not upstream_url:
        return None
    ident = vod_identity(
        getattr(session, "vod_url", "") or "",
        getattr(session, "platform", "") or "",
    )
    if not ident:
        return None
    platform, vid = ident
    path = _playlist_path(platform, vid, upstream_url)
    try:
        if not path.is_file():
            return None
        # One stat for both the gate and the TTL: mtime IS the capture stamp
        # (`os.replace` publishes the body), so this is the writer's own
        # provenance read back, not a second freshness clock.
        age_sec = time.time() - path.stat().st_mtime
        if age_sec > _VOD_HEAD_PLAYLIST_TTL_SEC:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not _playlist_servable(text, age_sec, open_certified=True):
        return None
    from services.preview.session import _rewrite_playlist

    try:
        rewritten = _rewrite_playlist(text, session, upstream_url)
    except Exception:
        logger.debug("vod head: playlist rewrite failed", exc_info=True)
        return None
    if not rewritten.lstrip().startswith("#EXTM3U"):
        return None
    return rewritten.encode("utf-8")


def _warmed_head_record(
    url: str, platform: str = ""
) -> Optional[Tuple[str, str, dict]]:
    """(platform, vid, meta) for a warm head WHOSE MEDIA PLAYLIST IS ON DISK.

    The one on-disk contract both warm readers share: a head whose playlist
    body is missing cannot serve a master, so it is not a record at all.
    """
    ident = vod_identity(url or "", platform or "")
    if not ident:
        return None
    plat, vid = ident
    meta = _best_vod_head(plat, vid)
    if not meta:
        return None
    media = meta.get("media_playlist")
    if not isinstance(media, str) or "://" not in media:
        return None
    try:
        if not _playlist_path(plat, vid, media).is_file():
            return None
    except OSError:
        return None
    return plat, vid, meta


def warmed_media_playlist(url: str, platform: str = "") -> Optional[Tuple[str, int]]:
    """(media playlist upstream URL, bandwidth) for a warmed VOD, from disk only.

    The click used to answer ``404 "Preview session has no upstream master yet"``
    for a FULLY warm row, because the session's master URL only exists once the
    platform resolve returns. Measured 2026-11-08 (gate arm, Kick
    ``72e564c1-fb64-45f7-bc6d-caf73e42d90c``, ``ready=true seconds=10.0
    playlist_cached=true``): the master answered 404 in 16 ms, repeatedly, until
    the resolve finished — so the player waited on a resolve it did not need, and
    every warm arm in the run reported ``ATTRIB: master-retries(N)-despite-ready``
    (first frame 629-4699 ms against a 400 ms budget, 24/24 RED).

    The head already stores the media playlist URL it fetched (``media_playlist``
    in the tier meta) and that playlist's text, keyed by that exact URL — so a
    master naming it is enough: the player asks for the media playlist, the proxy
    answers from ``lookup_playlist``, and the segments come from ``lookup_segment``.
    The caller must rewrite this URL through the local resource proxy; handing the
    raw upstream URL to the browser would bypass the proxy (and Kick's referer
    check).

    Returns None when there is no usable head, and the caller keeps its old
    error path.
    """
    record = _warmed_head_record(url, platform)
    if not record:
        return None
    _plat, _vid, meta = record
    media = meta["media_playlist"]
    seconds = float(meta.get("head_seconds") or 0.0)
    total = float(meta.get("total") or meta.get("bytes") or 0.0)
    bandwidth = int(total * 8 / seconds) if seconds > 0 and total > 0 else 800_000
    return media, bandwidth


def warmed_head_height(url: str, platform: str = "") -> int:
    """Height of the warmed rendition on disk, or 0 when there is no head.

    A head holds ONE rendition (the fleet-lowest tier, see `_HEAD_LOWEST_HEIGHT`)
    and that tier's real height is in its meta — the same record `_best_vod_head`
    already reads for `warmed_media_playlist`. Disk only: a 2 s directory-name
    index + one stat + one ~500 B JSON.

    The session built from a warm head has NO ladder (`resolve_stream_info`
    answers `("", {}, platform, [], "hls", None)`), so without this the server
    reports `variant_heights=[]`, the client's single HLS level infers height 0,
    and every viewport sync POSTs `/quality` — which the server refused with
    400 "Preview session has no quality variants" and the player surfaced as a
    playback error. Reporting the warmed rung is the truth the master is
    actually serving.
    """
    record = _warmed_head_record(url, platform)
    if not record:
        return 0
    try:
        return int(record[2].get("height") or 0)
    except (TypeError, ValueError):
        return 0


def playlist_cached(platform: str, vid: str) -> bool:
    """True when at least one fresh, complete playlist is on disk — status only."""
    try:
        cutoff = time.time() - _VOD_HEAD_PLAYLIST_TTL_SEC
        dir_path = _vod_head_dir()
        for name in _vod_head_matching(f"{(platform or '').lower()}_{vid}_pl_", ".m3u8"):
            path = dir_path / name
            if path.is_file() and path.stat().st_mtime > cutoff:
                return True
    except OSError:
        return False
    return False


def _warm_progressive(
    url: str,
    platform: str,
    vid: str,
    height: int,
    master: str,
    headers: dict,
    variants: List[dict],
) -> bool:
    """Direct MP4 (Twitch clip): keep `index + _HEAD_TARGET_SEC` of bytes.

    Lowest rendition: a fleet-wide warm of 1 080 URLs must not pull 720p
    prefixes for a first frame the preview pins to the lowest level anyway.
    """
    src = master
    fmt = next((v for v in variants if (v.get("url") or "") == src), {})
    if variants:
        picked, picked_fmt = _pick_variant(variants, _HEAD_LOWEST_HEIGHT)
        if picked:
            src = picked
            fmt = picked_fmt or fmt
    picked_height = int(fmt.get("height") or 0) or height
    # Pre-fetch budget gate: estimate from the variant's declared rate, so a
    # full tier refuses BEFORE any byte goes on the wire.
    want = _head_bytes_target(0, _head_bytes_per_sec(fmt, 0, 0.0))
    if want <= 0:
        # A declared rate so small that the 30 s sanity bound leaves no bytes:
        # the exact range below would be malformed, and there is nothing worth
        # caching anyway. (The old open-ended range broke on the first chunk and
        # then refused at the floor; this refuses without opening a socket.)
        return False
    if not _fits_budget(want, platform, vid):
        return False
    bin_path, meta_path = _vod_head_paths(platform, vid, picked_height)
    tmp = bin_path.with_suffix(".part")
    try:
        _vod_head_dir().mkdir(parents=True, exist_ok=True)
        # ASK FOR THE HEAD, NOT FOR THE FILE. This used to send `bytes=0-` and
        # hang up once `_head_bytes_target` bytes had arrived, which asks the CDN
        # to start streaming a multi-hour VOD: MEASURED 2026-11-28 on the live
        # playlist host, the open-ended request held its socket ~2x longer than
        # the same bytes asked for by an exact range, and the first row of a
        # pass then re-handshook for every later request (see `_fetch`). `want`
        # is the SAME number `need` is recomputed from below (both derive from
        # `fmt`, duration is 0 here), so the range is exact, not a guess; the
        # `Content-Range` of a 206 carries the real `total` the meta needs.
        resp = _fetch(src, headers, range_header=f"bytes=0-{want - 1}", stream=True)
        try:
            if resp.status_code not in (200, 206):
                logger.info(
                    "vod head warm: %s %s upstream HTTP %s",
                    platform, vid, resp.status_code,
                )
                return False
            total = _total_from_content_range(
                resp.headers.get("Content-Range", "")
            ) or int(resp.headers.get("Content-Length") or 0)
            if total <= 0:
                tmp.unlink(missing_ok=True)
                return False
            bytes_per_sec = _head_bytes_per_sec(fmt, total, 0.0)
            need = _head_bytes_target(0, bytes_per_sec)
            written = 0
            deadline = time.monotonic() + _VOD_HEAD_STALL_S
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=262144):
                    if not chunk:
                        break
                    if time.monotonic() > deadline:
                        logger.info(
                            "vod head warm: %s %s stalled >%.0fs at %d bytes",
                            platform, vid, _VOD_HEAD_STALL_S, written,
                        )
                        break
                    fh.write(chunk)
                    written += len(chunk)
                    if written >= need:
                        break
        finally:
            try:
                resp.close()
            except OSError:
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
        if written > need:
            with open(tmp, "r+b") as fh:
                fh.truncate(need)
            written = need
        if written < _VOD_HEAD_MIN_BYTES:
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, bin_path)
        invalidate_head_index()
        media_seconds = written / bytes_per_sec if bytes_per_sec > 0 else 0.0
        meta_path.write_text(
            json.dumps(
                {
                    "platform": platform,
                    "vid": vid,
                    "height": picked_height,
                    "total": total,
                    "bytes": written,
                    "head_seconds": round(media_seconds, 2),
                    "segments": [],
                    # Which URL these bytes belong to: a progressive head is
                    # rendition-specific (byte offsets move between renditions),
                    # so the opener may only splice it into a session whose
                    # active tier is this one.
                    "source": src,
                    "ts": time.time(),
                }
            ),
            encoding="utf-8",
        )
        _clear_budget_refusal(platform, vid)
        _vod_head_enforce_budget()
        logger.info(
            "vod head warm: %s %s h=%d bytes=%d seconds=%.2f (progressive)",
            platform, vid, picked_height, written, media_seconds,
        )
        return True
    except Exception as exc:
        logger.info("vod head warm failed %s %s: %s", platform, vid, exc)
        tmp.unlink(missing_ok=True)
        return False


def _total_from_content_range(header: str) -> Optional[int]:
    m = re.search(r"/(\d+)\s*$", (header or "").strip())
    return int(m.group(1)) if m else None


def _warm_hls(
    url: str,
    platform: str,
    vid: str,
    height: int,
    master: str,
    headers: dict,
    variants: List[dict],
) -> bool:
    """HLS: concatenate the init + first segments until `_HEAD_TARGET_SEC`.

    The rendition is the LOWEST one (see `_HEAD_LOWEST_HEIGHT`) and the cache key
    is that tier's real height, so a status/serve lookup never guesses.
    """
    from services.preview.playlist import parse_playlist

    # The resolve already hands back per-height variant URLs when it has them;
    # otherwise the entry itself is a master (Kick) and is followed here.
    media_url, text, fmt = None, None, {}
    if variants:
        picked, picked_fmt = _pick_variant(variants, _HEAD_LOWEST_HEIGHT)
        if picked:
            media_url = picked
            fmt = picked_fmt or {}
            text = _fetch_text(picked, headers)
            if not text or "#EXT-X-STREAM-INF" in text:
                media_url, text = None, None  # unreadable, or itself a master
    if media_url is None:
        followed = _media_playlist(master, headers, _HEAD_LOWEST_HEIGHT)
        if not followed:
            logger.info("vod head warm: %s %s no media playlist", platform, vid)
            return False
        media_url, text, fmt, master_text = followed
        if master_text:
            _store_playlist(platform, vid, master, master_text)
            # THE SOURCE SHAPE, recorded where the status route reads it: a
            # resolve that handed NO variant list is a master row (Kick), and
            # the head is the PLAYLIST half. Written as soon as the master
            # yielded a media playlist, before the segments: the class is a fact
            # about the source, so a segment fetch that fails leaves it visible.
            note_hls_master_tier(platform, vid, master)
    picked_height = int((fmt or {}).get("height") or 0) or height
    # The click's playlist fetch is what remains after the segments are on disk
    # (measured 250-437 ms upstream, 2026-11-08): keep the exact text the warm
    # already paid for, so a later open rewrites it locally.
    _store_playlist(platform, vid, media_url, text, allow_open=True)
    parsed = parse_playlist(text, media_url)
    init_urls = [
        urljoin(media_url, m) for m in _INTRO_MAP_RE.findall(text)
    ][:1]
    if not parsed.segments:
        logger.info("vod head warm: %s %s empty media playlist", platform, vid)
        return False

    chosen: List[Tuple[str, float, Optional[Tuple[int, Optional[int]]]]] = []
    covered = 0.0
    for seg_url, raw_dur, byterange in zip(
        parsed.segments, parsed.durations, parsed.byteranges or [None] * len(parsed.segments)
    ):
        try:
            dur = float((raw_dur or "0").split(",", 1)[0])
        except (TypeError, ValueError):
            dur = 0.0
        chosen.append((seg_url, dur, byterange))
        covered += dur
        if covered >= _HEAD_TARGET_SEC or len(chosen) >= _VOD_HEAD_MAX_SEGMENTS:
            break
    if covered > _VOD_HEAD_MAX_SEC:
        # Sanity bound: whole segments are never truncated, so a playlist whose
        # first segment alone exceeds 30 s is not a head — skip it entirely
        # rather than cache a minute of media.
        logger.info(
            "vod head warm: %s %s first segment(s) cover %.1fs > %.0fs — skipped",
            platform, vid, covered, _VOD_HEAD_MAX_SEC,
        )
        return False
    # Pre-fetch budget gate: estimate from the variant's declared rate and the
    # seconds we are about to fetch. Trims first, refuses (and remembers) if the
    # tier cannot hold it.
    rate = _variant_bytes_per_sec(fmt)
    estimate = int(rate * covered) if rate > 0 else _VOD_HEAD_MIN_BYTES
    if not _fits_budget(estimate, platform, vid):
        return False

    bin_path, meta_path = _vod_head_paths(platform, vid, picked_height)
    tmp = bin_path.with_suffix(".part")
    segments: List[dict] = []
    written = 0
    try:
        _vod_head_dir().mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + _VOD_HEAD_STALL_S
        with open(tmp, "wb") as fh:
            for part_url, part_seconds, part_range in [
                (u, 0.0, None) for u in init_urls
            ] + chosen:
                if time.monotonic() > deadline:
                    logger.info(
                        "vod head warm: %s %s stalled >%.0fs at %d bytes",
                        platform, vid, _VOD_HEAD_STALL_S, written,
                    )
                    break
                try:
                    # A RANGE IS FETCHED AS A RANGE. A Kick clip's playlist
                    # references ONE `.ts` at several offsets, so asking for the
                    # whole file per entry downloads it once per range and caches
                    # the wrong length (see `ParsedPlaylist.byteranges`).
                    resp = _fetch(
                        part_url,
                        headers,
                        range_header=(
                            None
                            if part_range is None
                            else "bytes=%d-%d" % (part_range[1] or 0, (part_range[1] or 0) + part_range[0] - 1)
                        ),
                    )
                    try:
                        status = resp.status_code
                        body = resp.content if status in (200, 206) else b""
                    finally:
                        resp.close()
                except Exception as exc:
                    logger.debug(
                        "vod head warm: segment fetch failed %s: %s",
                        part_url[:80], exc,
                    )
                    body = b""
                if not body:
                    break
                fh.write(body)
                segments.append(
                    {
                        "url": part_url,
                        "offset": written,
                        "length": len(body),
                        "seconds": round(part_seconds, 3),
                    }
                )
                written += len(body)
        if written < _VOD_HEAD_MIN_BYTES:
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, bin_path)
        invalidate_head_index()
        # `seconds` is 0 for the EXT-X-MAP init (it is not media), so the sum is
        # exactly the playable duration on disk.
        head_seconds = sum(float(s["seconds"]) for s in segments)
        meta_path.write_text(
            json.dumps(
                {
                    "platform": platform,
                    "vid": vid,
                    "height": picked_height,
                    # HLS has no single stream length: the head file IS the
                    # served total, so a Range beyond it falls through upstream.
                    "total": written,
                    "bytes": written,
                    "head_seconds": round(head_seconds, 2),
                    "segments": segments,
                    "media_playlist": media_url,
                    "ts": time.time(),
                }
            ),
            encoding="utf-8",
        )
        _clear_budget_refusal(platform, vid)
        # The segment index caches per (platform, video) for a minute; a head that
        # lands inside that window must still be servable, so drop the entry the
        # serve path would otherwise keep answering as empty.
        with _SEGMENT_INDEX_LOCK:
            _SEGMENT_INDEX.pop(f"{platform.lower()}_{vid}", None)
        _vod_head_enforce_budget()
        logger.info(
            "vod head warm: %s %s h=%d(fleet-lowest) segs=%d bytes=%d seconds=%.2f",
            platform, vid, picked_height, len(segments), written, head_seconds,
        )
        return True
    except Exception as exc:
        logger.info("vod head warm failed %s %s: %s", platform, vid, exc)
        tmp.unlink(missing_ok=True)
        return False


def _segment_key(url: str) -> str:
    """The segment's identity WITHOUT its signed query.

    A CDN token rotates between resolves (`?sig=…&token=…&expires=…`), so the
    URL the player asks for is rarely byte-equal to the URL the head was warmed
    with - and `_segment_index_for` keyed on the whole URL missed, which turned
    a warmed head into a cold start with no log line (measured 2026-11-08: a
    Twitch row warmed minutes earlier answered `path=prefetch_hit` then
    `path=upstream`). The PATH is stable per segment and differs per rendition,
    so it is the part that names the bytes.
    """
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else parts.path


def _segment_tail(url: str) -> str:
    """The segment's identity across a rotated CDN PATH: `<rendition>/<file>`.

    Twitch and Kick sign the rendition DIRECTORY, not the query
    (`…/<hash>_<login>_<vid>_<expiry>/160p30/0.ts`), so `_segment_key` keeps the
    token and a fresh resolve still misses the head. Measured 2026-11-09
    (`verify-warm-instant.mjs --phase`): a warm Twitch row served its first
    segment from disk in 16 ms while the same row on a session that had resolved
    fresh paid 2 768 ms for it upstream — same bytes, different signature.

    The index this key feeds is scoped per (platform, video) by
    `_segment_index_for`, so the last two path components are unique inside it
    and cannot collide with another VOD's rendition.
    """
    if not url:
        return ""
    try:
        path = urlsplit(url).path
    except ValueError:
        path = url
    parts = [part for part in path.split("/") if part]
    return "/".join(parts[-2:]) if len(parts) >= 2 else path


def _segment_index_for(platform: str, vid: str) -> dict:
    key = f"{platform.lower()}_{vid}"
    now = time.time()
    with _SEGMENT_INDEX_LOCK:
        hit = _SEGMENT_INDEX.get(key)
    if hit is not None and now - hit[0] < _SEGMENT_INDEX_TTL_SEC:
        return hit[1]
    merged: dict = {}
    try:
        # Same fix as `playlist_age_sec`: the name index, not a per-call glob
        # over a 1 922-entry directory (see the measurement there).
        key_prefix = f"{key}_"
        names = [
            _vod_head_dir() / n
            for n in _vod_head_names()
            if n.startswith(key_prefix) and n.endswith(".json")
        ]
    except OSError:
        names = []
    for meta_path in names:
        try:
            height = int(meta_path.stem.rsplit("_", 1)[1])
        except (IndexError, ValueError):
            continue
        meta = _vod_head_meta(platform, vid, height)
        if not meta:
            continue
        bin_path = Path(meta["path"])
        for seg in meta.get("segments") or []:
            url = seg.get("url")
            if not url:
                continue
            entry = (bin_path, int(seg["offset"]), int(seg["length"]))
            # Indexed THREE times on purpose: the exact URL is what a
            # same-resolve request matches, `_segment_key` catches a rotated
            # query, and `_segment_tail` catches the rotated PATH Twitch/Kick
            # sign the rendition directory with.
            merged[url] = entry
            merged.setdefault(_segment_key(url), entry)
            merged.setdefault(_segment_tail(url), entry)
    with _SEGMENT_INDEX_LOCK:
        if len(_SEGMENT_INDEX) >= _SEGMENT_INDEX_MAX:
            _SEGMENT_INDEX.clear()
        _SEGMENT_INDEX[key] = (now, merged)
    return merged


def lookup_segment(
    session: "PreviewSession", upstream_url: str
) -> Optional[bytes]:
    """Bytes for a cached segment URL, or None when it was never warmed."""
    ident = vod_identity(
        getattr(session, "vod_url", "") or "",
        getattr(session, "platform", "") or "",
    )
    if not ident or not upstream_url:
        return None
    index = _segment_index_for(*ident)
    bin_path, offset, length = index.get(upstream_url, (None, 0, 0))
    if bin_path is None or length <= 0:
        # The token rotated between the warm and this request: same path, same
        # bytes, different signature (see `_segment_key`).
        bin_path, offset, length = index.get(_segment_key(upstream_url), (None, 0, 0))
    if bin_path is None or length <= 0:
        # Twitch/Kick rotate the signature INSIDE the path, so the query-stripped
        # key above still carries it. The rendition directory + file name is the
        # part that names these bytes (see `_segment_tail`).
        bin_path, offset, length = index.get(_segment_tail(upstream_url), (None, 0, 0))
    if bin_path is None or length <= 0:
        return None
    try:
        with open(bin_path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(length)
    except OSError:
        return None
    return data or None


def _session_head(session: "PreviewSession") -> Optional[Tuple[Path, int, dict]]:
    ident = vod_identity(
        getattr(session, "vod_url", "") or "",
        getattr(session, "platform", "") or "",
    )
    if not ident:
        return None
    platform, vid = ident
    height = int(getattr(session, "prefer_height", 0) or 0)
    meta = _vod_head_meta(platform, vid, height) if height else None
    if meta is None:
        meta = _best_vod_head(platform, vid)
    if meta is None or not meta.get("total"):
        return None
    # Byte-splicing is only valid for a PROGRESSIVE head: an HLS head is a run
    # of TS fragments whose offsets only mean something inside its own cache
    # (the HLS join is `lookup_segment`, keyed by the segment URL instead), and
    # a progressive head's offsets only exist in the rendition it was warmed
    # from. Signed URLs rotate between resolves, so the tier height - not the
    # URL - is the identity that matters.
    if not meta.get("source"):
        return None
    active = int(getattr(session, "prefer_height", 0) or 0)
    if active and active != int(meta.get("height") or 0):
        return None
    return Path(meta["path"]), int(meta["total"]), meta


def try_vod_head_proxy(
    session: "PreviewSession",
    range_header: Optional[str],
    open_upstream: Callable[..., object],
) -> Optional[Tuple[Callable[[], object], str, dict, int, Callable[[], None]]]:
    """Serve the cached head, splicing the live upstream beyond it.

    Same response contract as `prog_head._try_prog_head_proxy`; returns None when
    no usable head exists so the caller keeps its normal upstream path.
    """
    found = _session_head(session)
    if not found:
        return None
    bin_path, total, meta = found
    head_len = bin_path.stat().st_size
    bounds = _prog_head_range(range_header, head_len, total)
    if bounds is None:
        return None  # beyond the cached head — plain upstream path
    start, end = bounds

    def _generate():
        head_end = min(end, head_len - 1)
        remaining = head_end - start + 1
        splice_from = head_len if end >= head_len else None
        holder: dict = {}
        opener = None
        cancelled = threading.Event()
        if splice_from is not None:
            def _open_splice() -> None:
                try:
                    resp = open_upstream(
                        session,
                        session.entry_url,
                        f"bytes={splice_from}-{'' if end == total - 1 else end}",
                    )
                    if cancelled.is_set():
                        try:
                            resp.close()
                        except OSError:
                            logger.debug(
                                "session: swallowed in a best-effort path",
                                exc_info=True,
                            )
                        return
                    holder["resp"] = resp
                except Exception as exc:  # noqa: BLE001 — surfaced at the splice
                    holder["error"] = exc

            opener = threading.Thread(
                target=_open_splice, name="vod-head-splice", daemon=True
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

            opener.join(timeout=_VOD_HEAD_SPLICE_JOIN_S)
            resp = holder.get("resp")
            if resp is None:
                err = holder.get("error")
                if err is not None:
                    raise err
                raise RuntimeError("preview upstream splice did not open in time")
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
    content_type = str(meta.get("content_type") or "video/mp4")
    hdrs = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Range": f"bytes {start}-{end}/{total}",
        "Content-Length": str(end - start + 1),
    }
    if not range_header and start == 0 and end == total - 1:
        status = 200
        hdrs.pop("Content-Range", None)
    return _generate, content_type, hdrs, status, lambda: None


def vod_head_status(url: str, platform: str = "") -> dict:
    """`{ready, bytes, seconds, platform, height}` — disk only, no network.

    `platform` is lower-case ("twitch"/"kick"), the client/gate's spelling.
    `ready` is true for ANY warmed tier (the route cannot know which rung the
    player will open); `height` names the tier those bytes belong to.
    A warm refused by the budget reports `reason="budget"` instead of silence.
    """
    ident = vod_identity(url, platform)
    out = {"ready": False, "bytes": 0, "seconds": 0.0, "platform": (platform or "").lower()}
    if not ident:
        return out
    plat, vid = ident
    out["platform"] = plat.lower()
    out["playlist_cached"] = playlist_cached(plat, vid)
    # A ROW CLASS, not a warm state — the Twitch/Kick equivalent of YouTube's
    # `head_mode`: the row's muxed media arrives as ONE master playlist and the
    # head is its playlist half (`_warm_hls`). Set only when the class is on
    # disk, so a row that never went through the master path keeps the old shape
    # (`head_mode` absent) instead of being labelled by guess.
    if hls_master_tier(plat, vid) is not None:
        out["head_mode"] = "hls_master"
    meta = _best_vod_head(plat, vid)
    if meta:
        out.update(
            ready=True,
            bytes=int(meta.get("bytes") or 0),
            seconds=float(meta.get("head_seconds") or 0.0),
            height=int(meta.get("height") or 0),
        )
    elif _budget_refused(plat, vid):
        out["reason"] = "budget"
    return out


# --- import-time self-checks (pure: no disk, no network) --------------------
assert vod_identity("https://www.twitch.tv/somestreamer/videos/1234567") == (
    "Twitch",
    "1234567",
)
assert vod_identity("https://usher.ttvnw.net/vod/v2/7654321.m3u8?x=1") == (
    "Twitch",
    "7654321",
)
assert vod_identity(
    "https://kick.com/somechannel/videos/"
    "8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f"
) == ("Kick", "8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f")
assert vod_identity("https://kick.com/video/8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f") == (
    "Kick",
    "8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f",
)
assert vod_identity(
    "https://kick.com/somechannel?video=8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f"
) == ("Kick", "8f14e45f-ceea-467f-a5b5-0a1b2c3d4e5f")
assert vod_identity("https://kick.com/somechannel") is None
_pick_entries = [
    {"height": 0, "url": "audio", "bandwidth": 1},
    {"height": 480, "url": "v480", "bandwidth": 2},
    {"height": 160, "url": "v160", "bandwidth": 3},
]
assert _pick_variant(_pick_entries, _HEAD_LOWEST_HEIGHT)[0] == "v160"
assert vod_identity("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is None
assert vod_identity("not a url") is None
assert _parse_master_variants(
    '#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720\n720p/index.m3u8\n'
    '#EXT-X-STREAM-INF:BANDWIDTH=2,RESOLUTION=640x360\n360p/index.m3u8\n',
    "https://cdn.example/vod/master.m3u8",
) == [
    {"height": 720, "url": "https://cdn.example/vod/720p/index.m3u8", "bandwidth": 1},
    {"height": 360, "url": "https://cdn.example/vod/360p/index.m3u8", "bandwidth": 2},
]
assert _HEAD_TARGET_SEC >= 5.0


# --- transport self-check (pure: no disk, no network) ----------------------
def _transport_selfcheck() -> None:
    """The pooled path must answer a fetch, and a dead pool must fall back.

    Both arms are exercised with fakes: the warm is best-effort everywhere, so a
    transport that never reached the CDN would only ever show up as a row that
    silently lands no head.
    """

    class _Resp:
        status_code = 206
        content = b"x"

    class _Sess:
        def __init__(self, boom=False):
            self.calls = 0
            self.boom = boom

        def get(self, url, headers=None, stream=False, timeout=None):
            self.calls += 1
            if self.boom:
                raise OSError("pooled socket closed")
            return _Resp()

    saved_sess = getattr(_SESSION_LOCAL, "sess", None)
    saved_mint = _thread_session
    try:
        sess = _Sess()
        _SESSION_LOCAL.sess = sess
        assert _fetch("https://x/y", {}, range_header="bytes=0-9").status_code == 206
        assert sess.calls == 1
        _SESSION_LOCAL.sess = _Sess(boom=True)
        fresh = _Sess()
        globals()['_thread_session'] = lambda: fresh
        assert _fetch("https://x/y", {}).status_code == 206
        assert fresh.calls == 1
    finally:
        _SESSION_LOCAL.sess = saved_sess
        globals()['_thread_session'] = saved_mint


_transport_selfcheck()
