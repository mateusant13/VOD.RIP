"""Continuous VOD-head refresher — keeps the rows a person can click warm.

Owner's order (2026-11-08): for the last 8 videos of EACH platform of EACH saved
channel, the first 5-8 s of media must already be on disk, so the first frame is
instant. Until this module the warmth was GESTURE-driven — hover (`/warm/vod`),
channel open (`/warm/vod?wave=1`), grid load (`/warm/batch`) — so it followed
the mouse and died with the tab. This pass keeps it instead, from the list the
client already fetched (`settings.saved_channels[].vodVideos`), on a timer, and
resumes across restarts.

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
why the PLAN matters more than the pacer: the Kick plan is 40 rows (only 5 saved
channels carry Kick rows in their `vodVideos`), so a full Kick sweep costs
40 x ~23 s ~= 15 min of wall clock, 2.5% of a 6 h budget. Warming "720 heads"
would cost 3 h; warming the rows a person can actually click costs minutes.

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

CROSS-PLATFORM DUPLICATES
-------------------------
`same_warm_stream` is the client's rule (`WARM_DEDUPE_*` in
`src/previewPlayerUtils.ts`, `sameWarmVod`): normalized title + |duration delta|
<= 120 s, a duration equal to within 5 s being a fingerprint on its own,
otherwise the two rows must overlap (start delta <= longer duration + 1 h).
It LIVES HERE, server-side, because this pass plans from `vodVideos` with no
client in the loop; the TS constants cannot be imported and a second, drifting
copy of the predicate inside the client would be worse than naming the mirror.
The one deliberate difference is the CLAIMANT ORDER: the client claims YouTube,
then Twitch, then Kick ("easiest fetch wins"); this pass claims Twitch, then
Kick, because a Kick capture costs 7.4x the token time of a Twitch one and
YouTube's head lives in a different cache (`prog_head`) owned by another pass.
So a stream published on Twitch AND Kick is warmed once, on Twitch; a stream
published on YouTube AND Twitch is warmed on Twitch, because dropping the Twitch
row would leave the Twitch row cold — the opposite of the owner's order.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services.preview._state import preview_root

logger = logging.getLogger(__name__)

# Newest N warmable rows per platform per channel — the owner's number, and the
# same one the client planner uses (`WARM_PER_PLATFORM_LIMIT`).
PLAN_PER_PLATFORM = 8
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
TICK_SEC = 300.0
# Boot grace: the app is resolving its own startup wave for the first minute.
START_DELAY_SEC = 90.0
# How long a row that failed (dead VOD, 404, budget refusal) is left alone.
FAILED_COOLDOWN_SEC = 3600.0
# The wait between captures yields to the owner rather than blocking on him.
IDLE_QUIET_SEC = 5.0
IDLE_WAIT_SEC = 60.0

# Mirrors of src/previewPlayerUtils.ts — see "CROSS-PLATFORM DUPLICATES".
WARM_DEDUPE_DURATION_TOL_SEC = 120
WARM_DEDUPE_DURATION_FINGERPRINT_SEC = 5
WARM_DEDUPE_START_SLACK_MS = 60 * 60 * 1000

# Claimant order for this pass (NOT the client's): Twitch before Kick.
_PLATFORM_ORDER: Tuple[str, ...] = ("Twitch", "Kick")
# Long-form VOD only: a clip/short/members-only row is cheap or impossible on
# click, so background traffic must not spend a Kick token on it. Same filter as
# the client's `isWarmablePlanRow`.
_WARMABLE_KINDS = frozenset({"vod", "stream", "video"})

_STATE_NAME = "vod_warm_refresher.json"

_thread: Optional[threading.Thread] = None
_resolve_phase = True
_stop: Optional[threading.Event] = None
_lifecycle_lock = threading.Lock()
_pass_lock = threading.Lock()
_last_pass: Dict[str, Any] = {}
_last_error: str = ""


# --- cross-platform identity (mirror of the client rule) ---------------------

def _title_key(title: Any) -> str:
    """Accent/case/punctuation-insensitive title, identical to `warmTitleKey`."""
    text = str(title or "").strip()
    if not text:
        return ""
    try:
        import unicodedata

        text = "".join(
            ch for ch in unicodedata.normalize("NFKD", text)
            if not unicodedata.combining(ch)
        )
    except Exception:  # noqa: BLE001 - a title key must never raise
        pass
    return " ".join(
        "".join(c if c.isalnum() else " " for c in text.lower()).split()
    )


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


def same_warm_stream(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Do two rows describe the same published stream?

    Title + duration + start, exactly as the client's `sameWarmVod` decides it:
    a channel can stream "Ranked" every day, so the title alone never dedupes;
    two broadcasts do not run to the same second, so an equal duration IS a
    fingerprint; otherwise the two date fields must at least describe
    overlapping broadcasts (one platform dates an archive by its END — measured
    on titiltei: the same 6.4 h stream reads 19:21 on YouTube and 12:43 on Kick).
    """
    title = _title_key((a or {}).get("title"))
    if not title or title != _title_key((b or {}).get("title")):
        return False
    try:
        da = float((a or {}).get("duration") or 0)
        db = float((b or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return False
    if da <= 0 or db <= 0:
        return False
    delta = abs(da - db)
    if delta > WARM_DEDUPE_DURATION_TOL_SEC:
        return False
    sa = _started_ts(a)
    sb = _started_ts(b)
    if sa == float("-inf") or sb == float("-inf"):
        return False
    if delta <= WARM_DEDUPE_DURATION_FINGERPRINT_SEC:
        return True
    span_ms = max(da, db) * 1000.0 + WARM_DEDUPE_START_SLACK_MS
    return abs(sa - sb) <= span_ms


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


# --- the plan (zero network) -------------------------------------------------

def build_plan(saved_channels: Optional[Sequence[dict]] = None) -> Dict[str, Any]:
    """Rows to keep warm: newest `PLAN_PER_PLATFORM` per platform, deduped.

    Reads `settings.saved_channels[].vodVideos` — the rows the CLIENT already
    fetched and the same list its own planner warms — so planning costs one
    settings read and no request at all. Returns
    `{rows, stats, plan_id}` where each row is
    `{platform, vid, url, key, channel, title, duration, created_at}`.
    """
    if saved_channels is None:
        try:
            from deps import settings_mgr

            saved_channels = getattr(settings_mgr.get(), "saved_channels", None) or []
        except Exception:  # noqa: BLE001 - a planner must never break a pass
            logger.debug("vod warm refresh: settings unavailable", exc_info=True)
            saved_channels = []

    rows: List[Dict[str, Any]] = []
    stats = {
        "channels": 0,
        "candidates": {"Twitch": 0, "Kick": 0},
        "planned": 0,
        "deduped": 0,
        "skipped": 0,
        "unsupported": 0,
    }
    from services.preview.vod_head import vod_identity

    for channel in saved_channels or []:
        chan = channel or {}
        name = str(chan.get("displayName") or chan.get("id") or "").strip()
        by_platform: Dict[str, List[dict]] = {}
        for row in chan.get("vodVideos") or []:
            plat = _platform_name((row or {}).get("platform"))
            if plat is None:
                continue  # YouTube: `prog_head`'s pass owns that cache
            if not _is_warmable_row(row):
                stats["skipped"] += 1
                continue
            by_platform.setdefault(plat, []).append(row)
        if not by_platform:
            continue
        stats["channels"] += 1

        accepted: List[Dict[str, Any]] = []
        for plat in _PLATFORM_ORDER:
            newest = sorted(
                by_platform.get(plat) or [], key=_started_ts, reverse=True
            )[:PLAN_PER_PLATFORM]
            stats["candidates"][plat] += len(newest)
            for row in newest:
                if any(same_warm_stream(a, row) for a in accepted):
                    stats["deduped"] += 1
                    continue
                url = str(row.get("url") or "").strip()
                ident = vod_identity(url, plat)
                if not ident:
                    stats["unsupported"] += 1
                    continue
                entry = {
                    "platform": ident[0],
                    "vid": ident[1],
                    "url": url,
                    "key": f"{ident[0].lower()}_{ident[1]}",
                    "channel": name,
                    "title": row.get("title"),
                    "duration": row.get("duration"),
                    "created_at": row.get("created_at"),
                }
                accepted.append(entry)
                rows.append(entry)

    stats["planned"] = len(rows)
    plan_id = hashlib.sha1(
        "\n".join(r["key"] for r in rows).encode("utf-8")
    ).hexdigest()[:12]
    return {"rows": rows, "stats": stats, "plan_id": plan_id}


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
            pass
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


def _save_state(state: Dict[str, Any]) -> None:
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        import os

        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - resumability is best effort
        logger.debug("vod warm refresh: state save failed", exc_info=True)


def _prune_dead(dead: Dict[str, float], now: float) -> Dict[str, float]:
    return {
        key: ts for key, ts in (dead or {}).items()
        if isinstance(ts, (int, float)) and now - ts < FAILED_COOLDOWN_SEC
    }


# --- freshness (disk only) ---------------------------------------------------

def head_is_fresh(platform: str, vid: str) -> Tuple[bool, Optional[float]]:
    """(fresh, age_s). No network, no resolve — two stats and a small JSON."""
    from services.preview.vod_head import head_age_sec, playlist_age_sec

    age = head_age_sec(platform, vid)
    if age is None or age >= HEAD_REFRESH_AFTER_SEC:
        return False, age
    pl_age = playlist_age_sec(platform, vid)
    if pl_age is None or pl_age >= HEAD_REFRESH_AFTER_SEC:
        # The head alone does not make the first frame instant: the open still
        # pays the 250-437 ms upstream playlist fetch without it.
        return False, age
    return True, age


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


def _capture(row: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve + head for ONE row. Never raises. Counts as ONE network call."""
    from services.preview.vod_head import warm_vod_head_blocking

    plat = row["platform"]
    url = row["url"]
    started = time.monotonic()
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
        return {
            "ok": False,
            "error": type(exc).__name__,
            "ms": int((time.monotonic() - started) * 1000),
        }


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

def run_pass(
    *,
    stop: Optional[threading.Event] = None,
    budget_s: float = PASS_BUDGET_SEC,
    saved_channels: Optional[Sequence[dict]] = None,
    resolve_phase: Optional[bool] = None,
    max_rows: Optional[int] = None,
) -> Dict[str, Any]:
    """One bounded, resumable slice of the refresh. Never raises.

    Returns the pass summary (also stored in `_last_pass` and logged as ONE line
    so the pace is observable instead of invisible).
    """
    if not _pass_lock.acquire(blocking=False):
        return {"running": True}
    started = time.monotonic()
    try:
        from services import rate_budget
        from services.preview.vod_head import vod_head_status
        from services.user_activity import wait_until_idle

        plan = build_plan(saved_channels)
        rows = plan["rows"]
        now = time.time()
        state = load_state()
        done = set(state.get("done") or [])
        dead = _prune_dead(state.get("dead") or {}, now)
        # Platforms whose gate refused DURING this pass: a refusal is the
        # platform's answer, not the row's, so the rest of that platform's rows
        # are skipped without being marked dead (see the row loop).
        gate_closed: set = set()
        stats = {
            "plan": len(rows),
            "plan_id": plan["plan_id"],
            "fresh_skipped": 0,
            "done_skipped": 0,
            "dead_skipped": 0,
            "gate_closed_skipped": 0,
            "captured": 0,
            "failed": 0,
            "yielded": 0,
            "backoff_skipped": 0,
            "budget_stopped": 0,
            # head captures only: the number a fresh-head skip must keep at 0
            "network_calls": 0,
            "resolve_calls": 0,
            "resolve_refreshed": 0,
            "bytes": 0,
            "by_platform": {"Twitch": 0, "Kick": 0},
            "ms": 0,
            "resumed_from": len(done),
            "pass_complete": False,
        }
        deadline = started + max(5.0, float(budget_s))
        cursor = 0

        for cursor, row in enumerate(rows, start=1):
            if stop is not None and stop.is_set():
                break
            if time.monotonic() >= deadline:
                break
            if max_rows is not None and (cursor - 1) >= max_rows:
                break
            key = row["key"]
            if key in done:
                stats["done_skipped"] += 1
                continue
            if row["platform"].lower() in gate_closed:
                # MEASURED 2026-11-08: a frozen Kick gate answered EIGHT rows in
                # the same second, each one marked `dead` with a 1 h cooldown and
                # none of them retried -- Kick warm coverage sat at 2/33 (6 %)
                # while the heads on disk aged past the 6 h floor. A gate
                # refusal is the PLATFORM's answer, not the row's, exactly like
                # the disk-budget refusal below: the rows stay retryable.
                stats["gate_closed_skipped"] += 1
                continue
            if key in dead:
                stats["dead_skipped"] += 1
                continue
            fresh, _age = head_is_fresh(row["platform"], row["vid"])
            if fresh:
                # The whole point of idempotence: a warm row costs a stat and a
                # JSON read, never a request. Counted so the log can prove it.
                stats["fresh_skipped"] += 1
                done.add(key)
                continue

            platform = row["platform"].lower()
            if rate_budget.in_backoff(platform):
                # A real 429 armed the ladder: warming through it is how a slow
                # warm becomes a 30 min kick_gate freeze.
                stats["backoff_skipped"] += 1
                continue
            wait_s = rate_budget.backoff_seconds(platform, "auto")
            if wait_s > 0 and not _nap(wait_s, stop):
                stats["yielded"] += 1
                cursor -= 1
                break
            if not wait_until_idle(
                quiet_sec=IDLE_QUIET_SEC, max_wait_s=IDLE_WAIT_SEC, stop=stop
            ):
                stats["yielded"] += 1
                cursor -= 1
                break

            stats["network_calls"] += 1
            result = _capture(row)
            if result["ok"]:
                stats["captured"] += 1
                stats["by_platform"][row["platform"]] += 1
                done.add(key)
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
            "plan_id": plan["plan_id"],
            "pass_started": state.get("pass_started") or now,
            "updated": time.time(),
        })

        # --- phase 2: keep the Twitch resolve hot for the newest row ---
        # `resolve_phase` is False in the detached daemon: `_VOD_PLAYBACK_CACHE`
        # is per-process and that process serves no sessions, so a resolve there
        # would be spent on nobody.
        do_resolve = _resolve_phase if resolve_phase is None else bool(resolve_phase)
        if do_resolve and (stop is None or not stop.is_set()) and time.monotonic() < deadline:
            newest = _newest_twitch_rows(rows)
            for row in newest[:RESOLVE_REFRESH_MAX_PER_PASS]:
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

        stats["pass_complete"] = cursor >= len(rows)
        if stats["pass_complete"]:
            done.clear()
            _save_state({"done": [], "dead": dead, "plan_id": "", "updated": time.time()})
        stats["ms"] = int((time.monotonic() - started) * 1000)
        stats["cursor"] = cursor
        logger.info(
            "vod warm refresh: %.1fs plan=%d (tw=%d kick=%d) floor=%.0fs "
            "fresh_skipped=%d captured=%d failed=%d yielded=%d "
            "backoff_skipped=%d budget_stopped=%d gate_closed=%d dead_skipped=%d "
            "network_calls=%d resolve_calls=%d resolve_refreshed=%d wrote=%.1f MB cursor=%d/%d "
            "resumed=%d id=%s",
            stats["ms"] / 1000.0, stats["plan"],
            plan["stats"]["candidates"]["Twitch"], plan["stats"]["candidates"]["Kick"],
            HEAD_REFRESH_AFTER_SEC,
            stats["fresh_skipped"], stats["captured"], stats["failed"],
            stats["yielded"], stats["backoff_skipped"], stats["budget_stopped"],
            stats["gate_closed_skipped"], stats["dead_skipped"],
            stats["network_calls"],
            stats["resolve_calls"], stats["resolve_refreshed"],
            stats["bytes"] / 1e6, cursor, len(rows),
            stats["resumed_from"], stats["plan_id"],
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
        _pass_lock.release()


def _newest_twitch_rows(rows: Sequence[dict]) -> List[dict]:
    """Newest Twitch row per channel, newest first (phase-2 candidates)."""
    seen: Dict[str, dict] = {}
    order: List[dict] = []
    for row in sorted(rows, key=_started_ts, reverse=True):
        if row["platform"] != "Twitch":
            continue
        channel = row["channel"]
        if channel in seen:
            continue
        seen[channel] = row
        order.append(row)
    return order


# --- lifecycle ---------------------------------------------------------------

def _loop(stop: threading.Event) -> None:
    if stop.wait(START_DELAY_SEC):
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


def run_now() -> Dict[str, Any]:
    """Kick one pass on its own thread (the operator/probe entry point)."""
    if not _pass_lock.acquire(blocking=False):
        return {"running": True, "last": dict(_last_pass)}
    _pass_lock.release()

    def _run() -> None:
        run_pass()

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
            "failed_cooldown_s": FAILED_COOLDOWN_SEC,
        },
    }


# --- import-time self-checks (pure: no disk, no network) --------------------
# The fixtures are the client's own (src/previewPlayerUtils.ts, warm-scope
# self-check block): the two implementations must answer these identically.
def _mk_row(platform: str, title: str, duration: float, created_at: str) -> dict:
    return {"platform": platform, "title": title, "duration": duration,
            "created_at": created_at}


# Twitch t0 == YouTube y0: 60 s duration skew, 90 s start skew.
assert same_warm_stream(
    _mk_row("Twitch", "final boss marathon!", 7260, "2026-11-07T20:01:30Z"),
    _mk_row("YouTube", "Final Boss Marathon", 7200, "2026-11-07T20:00:00Z"),
)
# Kick k0 == YouTube y1: 30 s skew.
assert same_warm_stream(
    _mk_row("Kick", "Monday Grind", 5430, "2026-11-06T18:02:00Z"),
    _mk_row("YouTube", "Monday Grind", 5400, "2026-11-06T18:00:00Z"),
)
# Measured real pair: one 6.4 h stream, YouTube dated at its END (19:21),
# Kick at its start (12:43), durations 3 s apart.
assert same_warm_stream(
    _mk_row("YouTube", "Shaco Shaco", 22932, "2026-10-09T19:21:45Z"),
    _mk_row("Kick", "shaco shaco", 22929, "2026-10-09T12:43:23Z"),
)
# Title alone never dedupes; a footprint-sized duration mismatch is a different
# stream.
assert not same_warm_stream(
    _mk_row("YouTube", "Ranked", 7200, "2026-11-07T20:00:00Z"),
    _mk_row("Twitch", "Ranked", 3600, "2026-11-07T20:00:00Z"),
)
# A different title with matching numbers is a different stream.
assert not same_warm_stream(
    _mk_row("Twitch", "Day Two", 4000, "2026-11-05T18:00:00Z"),
    _mk_row("Kick", "Day Three", 4000, "2026-11-05T18:00:00Z"),
)
assert _title_key("Café — Day 3!") == "cafe day 3"
assert _platform_name("twitch") == "Twitch" and _platform_name("YouTube") is None
