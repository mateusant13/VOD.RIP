"""Archive chat watchdog — captures live chat into the local archive.

A daemon thread polls saved channels every ``POLL_INTERVAL_SEC`` against the
SAME live-status source the live router uses (``routers.live`` — no
re-implemented Twitch/Kick/YouTube checks). When a channel goes live it
starts the matching chat sink (twitch_irc / kick_realtime / yt_live); when the
stream ends (or the sink disconnects) it stops the sink and closes the video
row with ended_at/duration.

Each capture creates a ``videos`` row (status 'known' — chat captured, VOD
ingest is a separate job) whose ``canonical_key`` follows the shared
cross-platform dedupe contract in ``services.content_key`` (one definition,
imported by every adapter and every sink).
"""
from __future__ import annotations

import logging
import os
import random
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Callable, List, Optional

from services.chat_sinks.base import ChatSink
from services.content_key import CHANNEL_SLUG_KEYS, canonical_key, channel_identity

logger = logging.getLogger(__name__)

# The ROUTER's live-status TTL governs this loop, not the other way round:
# `routers.live._LIVE_STATUS_TTL_SEC` is the freshness a channel payload can
# have, so polling faster than it only re-reads the same entry (and, before the
# alignment, made the watchdog the SECOND poll driver: at 30 s against a 60 s
# cache it asked for a platform fetch twice as often as the strip it reads).
# 60 s == that TTL: one pass per freshness window, so the watchdog is the only
# driver when no UI is open, and a duplicate of the strip's refresh (deduped
# per channel by `_LIVE_REFRESH_INFLIGHT`) when one is.
POLL_INTERVAL_SEC = 60.0
FLUSH_INTERVAL_SEC = 5.0
FLUSH_MAX_ROWS = 100
RESTART_COOLDOWN_SEC = 60.0
# A capture that dies inside this window counts as a failed start.
RESTART_FAIL_WINDOW_SEC = 600.0
# Backoff ceiling: a source that keeps dying is retried every 30 min, not every
# minute, and the owner still gets the stream the moment it really works.
RESTART_BACKOFF_MAX_SEC = 1800.0

def restart_delay_sec(fails: int, base: float = RESTART_COOLDOWN_SEC) -> float:
    """Cooldown before the next start after ``fails`` consecutive short lives."""
    if fails <= 0:
        return base
    return min(base * (2 ** min(fails, 6)), RESTART_BACKOFF_MAX_SEC)
# Concurrent capture STARTS per reconcile pass.
#
# Measured 2026-10-26 in tmp/vodrip-devall-api.log: a single pass started six
# YouTube captures inside ~20 s (09:24:58, 09:25:01, 09:25:02, 09:25:05,
# 09:25:08, then more), each one a thread that runs `resolve_live_video_id` and
# a yt-dlp extract against a gated IP; the same log shows the API's
# /api/health refused to answer for 60 s right after, and
# tmp/vodrip-devall-supervisor.log shows the supervisor restarting it - 35
# times in one hour. Unbounded fan-out at start is what made "the watchdog
# noticed a stream" indistinguishable from "the app is dead".
#
# Two is the bound: a pass may start at most two captures, so a burst can never
# put three concurrent YouTube extracts on the box again (the measured shape
# before every restart), while the remaining channels start on the following
# passes instead of being dropped.
MAX_STARTS_PER_PASS = 2


def max_starts_per_pass() -> int:
    """The dispatch bound, env-overridable for tests and incident triage."""
    try:
        return max(1, int(os.environ.get("VODRIP_CHAT_STARTS_PER_PASS",
                                         MAX_STARTS_PER_PASS)))
    except (TypeError, ValueError):
        return MAX_STARTS_PER_PASS


# Concurrent live-status LOOKUPS a reconcile pass may have on the wire.
#
# MEASURED 2026-11-21 00:13:40-42 in tmp/vodrip-api-quiet.log: this pass runs
# with NO grace at API start and submitted one live-status refresh per saved row
# back-to-back (37 rows), abandoning each after
# `routers.live._LIVE_REFRESH_WAIT_SEC` (1 s) - so every refresh kept running on
# the shared pools while the next one was submitted. With the boot live-warm
# burst holding its own pool at the same second, the log shows 20+
# "urllib3 ... Connection pool is full, discarding connection: www.youtube.com"
# lines and then three `services.rate_budget: youtube limit event`s. The same
# rows named ~17 distinct channels, so 20 of those lookups were duplicates.
#
# Two is the bound, and it is structural: the pass submits its refreshes to
# pools it owns (`_lookup_pools`), both two wide, so no settings file can put
# more than two platform lookups in flight from this pass. Rows beyond the
# bound queue instead of being dropped - every distinct channel is still
# visited before the pass ends.
MAX_LOOKUPS_IN_FLIGHT = 2
# Jittered gap before each lookup the pass issues. The two boot drivers (this
# pass and the live-warm burst) start in the same second; the jitter keeps
# their submissions from reaching the platform in lockstep.
LOOKUP_STAGGER_SEC = 0.15


def max_lookups_in_flight() -> int:
    """The lookup bound, env-overridable for tests and incident triage."""
    try:
        return max(1, int(os.environ.get("VODRIP_CHAT_LOOKUPS_IN_FLIGHT",
                                         MAX_LOOKUPS_IN_FLIGHT)))
    except (TypeError, ValueError):
        return MAX_LOOKUPS_IN_FLIGHT


_PLATFORMS = tuple(CHANNEL_SLUG_KEYS)
_SLUG_KEY = CHANNEL_SLUG_KEYS


class Capture:
    __slots__ = ("channel_id", "platform", "video_id", "channel", "title",
                 "started_at_ts", "canonical_key", "sink")

    def __init__(self, channel_id: str, platform: str, video_id: str, channel: str,
                 title: str, started_at_ts: float, canonical_key: str, sink: ChatSink):
        self.channel_id = channel_id
        self.platform = platform
        self.video_id = video_id
        self.channel = channel
        self.title = title
        self.started_at_ts = started_at_ts
        self.canonical_key = canonical_key
        self.sink = sink


_lock = threading.Lock()
_captures: dict[str, Capture] = {}     # key: f"{channel_id}:{platform}"
_last_start: dict[str, float] = {}     # key → monotonic() of last sink start
# Consecutive short-lived starts per key. A flat cooldown re-armed a capture that
# cannot succeed on the same cadence forever: MEASURED 2026-11-21, youtube
# `DSSDV7XXmdU` was started and stopped 24 times in ~48 min, one 60 s cooldown
# apart, each cycle re-resolving the chat and paying new sockets and threads.
_restart_fails: dict[str, int] = {}
_stop = threading.Event()
_thread: Optional[threading.Thread] = None


# ---------------------------------------------------------------------------
# Default data sources (overridable in tests)
# ---------------------------------------------------------------------------

def _default_channels() -> list:
    from deps import settings_mgr

    return settings_mgr.get().saved_channels or []


def _poll_live(channel: dict, warm_pool=None, platform_pool=None, *,
               max_age_sec: Optional[float] = None) -> list:
    """Live entries for one saved channel — the live router's own poller.

    ``routers.live._fetch_or_cached_channel_live_payload`` reads the shared
    live-status cache (kicking a refresh only when the entry is older than the
    cache's own freshness bound), so the watchdog never re-implements platform
    checks and never duplicates the warm pool / frontend poll's per-channel
    extracts (a 30s poll loop used to re-fetch every channel from scratch every
    cycle, burning quota). Entries are normalized to lowercase platform keys.

    ``warm_pool``/``platform_pool`` route the refresh this poll submits onto the
    PASS's pools (``_lookup_pools``), so the pass's own lookups are bounded no
    matter how many rows the settings file carries; the router's steady pools
    stay theirs.

    The age asked for is the CACHE's freshness (``_LIVE_STATUS_TTL_SEC``), never
    this loop's period: asking for anything younger makes the watchdog the
    second poll driver for the same 45 channels — ~90 platform round trips a
    minute instead of 45, and on Kick each extra one is a Cloudflare attempt
    against a 60 s gate. `POLL_INTERVAL_SEC` is therefore equal to that TTL
    (see its comment); the TTL is what governs.

    ``max_age_sec`` is only for the batch's own pass: a long batch stamps its
    first channels before it finishes, so a fixed TTL makes the pass re-fetch
    those same entries a second time (MEASURED 2026-11-27, 65 channels:
    51 452 ms of duplicate full payload fetches in the pass phase plus
    28 078 ms of 1 s cache-wait timeouts). The caller passes the batch's
    elapsed time; ordinary callers keep the TTL.
    """
    from routers.live import (
        _LIVE_STATUS_TTL_SEC,
        _fetch_or_cached_channel_live_payload,
    )

    payload = _fetch_or_cached_channel_live_payload(
        channel, max_age_sec=_LIVE_STATUS_TTL_SEC if max_age_sec is None else max_age_sec,
        warm_pool=warm_pool, platform_pool=platform_pool,
    )
    out: list = []
    for ent in payload.get("live") or []:
        plat = (ent.get("platform") or "").lower()
        if plat not in _PLATFORMS:
            continue
        out.append({
            "platform": plat,
            "title": ent.get("title") or "",
            "url": ent.get("url") or "",
            "started_at": ent.get("started_at"),
            # Real YouTube videoId when extraction found one — stored as the
            # capture's video_id so archive rows link to the actual video.
            "videoId": ent.get("videoId"),
        })
    return out


def _default_sink_factory(platform: str, channel: dict, entry: dict,
                          video_id: str, start_ms: float) -> ChatSink:
    from services.chat_sinks import SINKS

    cls = SINKS[platform]
    slug = _slug_for(channel, platform)
    kwargs = dict(video_id=video_id, channel=slug,
                  title=entry.get("title") or "", stream_start_ts=start_ms)
    if platform == "twitch":
        return cls(login=slug, **kwargs)
    if platform == "kick":
        return cls(slug=slug, **kwargs)
    return cls(handle=slug, **kwargs)


# ---------------------------------------------------------------------------
# Watchdog lifecycle
# ---------------------------------------------------------------------------

def start_archive_watchdog(*, poll: Optional[Callable] = None,
                           sink_factory: Optional[Callable] = None,
                           channels_provider: Optional[Callable] = None,
                           poll_interval: float = POLL_INTERVAL_SEC,
                           restart_cooldown: float = RESTART_COOLDOWN_SEC,
                           ) -> threading.Thread:
    """Start the watchdog daemon thread (idempotent). Injectable poll /
    sink_factory / channels_provider for tests."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return _thread
        _stop.clear()
        # `_captures.clear()` ALONE LEAKS EVERY SINK IT DROPS. MEASURED
        # 2026-11-14 on the live API (pid 41276, 178 threads): 13 sinks named
        # `irc-twitch-twitch-live-` were still blocked in
        # `twitch_irc.py:_connect_once` while `_captures` was EMPTY - each one
        # carrying a `-flush` thread, so 26 orphans. A restart (dev reload,
        # a second `app.py` import) reaches this line with live captures and
        # used to forget them: their `_stop_evt` was never set, so the JOIN
        # loop never saw a stop and the sockets stayed open forever. Stop
        # them first, off this lock (stop() joins, and joining under _lock
        # deadlocks the reconcile pass).
        orphans = list(_captures.values())
        _captures.clear()
        _last_start.clear()
        _restart_fails.clear()
    for cap in orphans:
        try:
            cap.sink.stop()
        except Exception:  # noqa: BLE001 - a dead orphan must not block restart
            logger.debug(
                "archive watchdog: orphan sink stop failed for %s: %s",
                cap.video_id, cap.sink, exc_info=True,
            )
    with _lock:
        t = threading.Thread(
            target=_run_loop,
            args=(channels_provider or _default_channels,
                  poll or _poll_live,
                  sink_factory or _default_sink_factory,
                  float(poll_interval), float(restart_cooldown)),
            daemon=True, name="archive-watchdog",
        )
        _thread = t
        t.start()
        return t


def stop_archive_watchdog(timeout: float = 10.0) -> None:
    """Stop the watchdog and every running sink (flushing remaining rows)."""
    global _thread
    _stop.set()
    with _lock:
        caps = list(_captures.values())
        _captures.clear()
    for cap in caps:
        _stop_capture(cap, reason="watchdog shutdown")
    t, _thread = _thread, None
    if t is not None:
        t.join(timeout=timeout)


def active_captures() -> List[Capture]:
    with _lock:
        return list(_captures.values())


# ---------------------------------------------------------------------------
# Poll loop + reconcile
# ---------------------------------------------------------------------------

def _run_loop(channels_provider, poll, sink_factory, poll_interval, restart_cooldown) -> None:
    while not _stop.is_set():
        try:
            channels = channels_provider()
        except Exception as exc:
            # `channels = []` makes the pass reconcile ZERO channels, which can
            # stop every live capture while the provider is broken — the loop
            # then keeps running and looking healthy.
            logger.warning(
                "archive watchdog: channels unavailable — this pass reconciles 0 "
                "channels and may stop live captures that should keep running: "
                "%s: %s",
                type(exc).__name__, exc,
            )
            channels = []
        _run_pass(channels, poll, sink_factory, restart_cooldown)
        _stop.wait(poll_interval)


_pool_lock = threading.Lock()
_pools: tuple = (None, None)  # (warm, platform), built on first default pass


def _lookup_pools() -> tuple:
    """The (warm, platform) pools this pass owns, ``max_lookups_in_flight()`` each.

    Module-level and never shut down, like ``routers.live``'s own pools: a pool
    per pass would put four fresh threads on this box every minute for a daemon
    that is idle most of the time.
    """
    global _pools
    with _pool_lock:
        if _pools[0] is None:
            n = max_lookups_in_flight()
            _pools = (
                ThreadPoolExecutor(max_workers=n, thread_name_prefix="watchdog-live-warm"),
                ThreadPoolExecutor(max_workers=n, thread_name_prefix="watchdog-live-plat"),
            )
        return _pools


def distinct_channels(channels) -> tuple:
    """(one row per channel identity, number of rows collapsed as duplicates).

    Order-preserving, and the dedupe is per PASS: the row that is kept is the
    first saved one, which is also the one whose ``channel_id`` owns the chat
    capture. The rest are the same channel, so looking them up again asks the
    platform the same question twice - the 2026-11-21 boot log paid for 37
    lookups on a settings file that named 17 channels.
    """
    seen: set = set()
    out: list = []
    deduped = 0
    for ch in channels or []:
        if not isinstance(ch, dict) or not str(ch.get("id") or ""):
            continue
        key = channel_identity(ch)
        if key in seen:
            deduped += 1
            continue
        seen.add(key)
        out.append(ch)
    return out, deduped



class _PassStopped(Exception):
    """Internal signal: the owner asked to stop between lookup and side effects."""


class _StartBudget:
    """The pass's remaining STARTS, claimed atomically under one lock.

    A plain local int would be a race once the reconcile loop uses its pool:
    two workers could read the same positive value and both start a capture.
    `_start_capture` claims a token at the point of start, so the check and
    the spend cannot be separated by another worker.
    """
    __slots__ = ("_remaining", "_lock")

    def __init__(self, n: int):
        self._remaining = max(0, int(n))
        self._lock = threading.Lock()

    def claim(self) -> bool:
        with self._lock:
            if self._remaining <= 0:
                return False
            self._remaining -= 1
            return True

    @property
    def remaining(self) -> int:
        with self._lock:
            return self._remaining



def _run_reconciles(distinct, lookup, sink_factory, restart_cooldown: float,
                    budget: _StartBudget) -> int:
    """Visit distinct channels on a bounded pool, never past a stop request.

    The lookup pools stay separate on purpose: a reconciler that occupied a
    lookup pool slot would wait on a refresh queued behind ITSELF (the 1 s
    `_LIVE_REFRESH_WAIT_SEC` turn into 65 s of serial timeouts). This pool is
    the SAME width as those lookup pools, so the number of channels in flight
    is still `max_lookups_in_flight()`, while the two-level lookup pools keep
    their own bounds.

    Distinct channels own disjoint `channel_id:platform` capture keys, and
    every mutation of `_captures` is under `_lock`, so two workers cannot
    double-start or stop each other's capture. The only budget writer is
    `_StartBudget`'s lock.
    """
    n = max(1, max_lookups_in_flight())
    lookups = 0
    spent_logged = False

    def _worker(ch) -> bool:
        if _stop.is_set():
            return False

        def _checked_lookup(c):
            entries = lookup(c)
            if _stop.is_set():
                raise _PassStopped()
            return entries

        try:
            _reconcile(ch, _checked_lookup, sink_factory, restart_cooldown, budget)
            return True
        except _PassStopped:
            return False            # stop arrived before any capture side effect
        except Exception as exc:
            logger.debug("archive watchdog: reconcile failed for %s: %s",
                         ch.get("id"), exc)
            return False


    with ThreadPoolExecutor(max_workers=n,
                            thread_name_prefix="watchdog-reconcile") as pool:
        pending: dict = {}
        rows = iter(distinct)

        def submit_next() -> bool:
            for ch in rows:
                pending[pool.submit(_worker, ch)] = ch
                return True
            return False

        # Keep exactly n reconciles in flight. Nothing is queued behind a
        # stop request, so a click mid-pass cannot start new work.
        while len(pending) < n and not _stop.is_set() and submit_next():
            pass
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                pending.pop(fut)
                lookups += 1
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001 - one channel cannot fail the pass
                    logger.debug("archive watchdog: reconcile task failed: %s", exc)
                if budget.remaining <= 0 and not spent_logged:
                    spent_logged = True
                    logger.debug(
                        "archive watchdog: start budget spent (%d/pass) - remaining "
                        "channels start on the next pass", max_starts_per_pass())
                if not _stop.is_set():
                    submit_next()
    return lookups



def _run_pass(channels, poll, sink_factory, restart_cooldown: float) -> dict:
    """Visit every DISTINCT saved channel once, then log the pass.

    Returns ``{"channels", "lookups", "deduped", "ms", "batched"}``. The pass
    asks ``routers.live`` for ONE live-status request per platform up front;
    the batch's answers are reused for the whole pass (it can run longer than
    its own TTL), and the bounded reconcile pool visits the rest in parallel.
    """
    started = time.monotonic()
    rows = len(channels or [])
    distinct, deduped = distinct_channels(channels)
    budget = _StartBudget(max_starts_per_pass())
    lookup = poll
    if poll is _poll_live:
        warm_pool, platform_pool = _lookup_pools()
        from routers.live import (
            _LIVE_STATUS_TTL_SEC,
            batch_refresh_channel_live_status,
        )

        batch_started = time.monotonic()
        batch = batch_refresh_channel_live_status(
            distinct, platform_pool=platform_pool, stop_event=_stop)
        ready = batch["ready"]

        def _pass_lookup(ch, _warm=warm_pool, _plat=platform_pool,
                         _ready=ready, _batch_started=batch_started):
            cid = str(ch.get("id") or "")
            if cid not in _ready:
                # Only a fallback refresh needs jitter: a cache read is no
                # wire work, so staggering it just lengthens the pass.
                time.sleep(random.uniform(0.0, LOOKUP_STAGGER_SEC))
                return _poll_live(ch, warm_pool=_warm, platform_pool=_plat)
            # The batch stamped this entry up to one whole batch ago. Keep
            # THAT answer fresh for this pass instead of paying a second full
            # extract for a payload we already have.
            return _poll_live(
                ch, warm_pool=_warm, platform_pool=_plat,
                max_age_sec=_LIVE_STATUS_TTL_SEC + (time.monotonic() - _batch_started),
            )

        lookup = _pass_lookup

    lookups = _run_reconciles(distinct, lookup, sink_factory, restart_cooldown, budget)
    ms = int((time.monotonic() - started) * 1000)
    stats = {"channels": rows, "lookups": lookups, "deduped": deduped,
             "ms": ms, "batched": batch["twitch_batches"] if poll is _poll_live else 0}
    level = logging.INFO if rows else logging.DEBUG
    logger.log(
        level,
        "archive watchdog pass: channels=%d lookups=%d deduped=%d ms=%d batched=%d",
        rows, lookups, deduped, ms, stats["batched"],
    )
    return stats



def _reconcile(channel: dict, poll, sink_factory, restart_cooldown: float,
               budget: Optional[int | _StartBudget] = None) -> Optional[int]:
    """Reconcile one channel. ``budget`` is the number of captures this pass may
    still start (None = unbounded, for direct callers); the remaining budget is
    returned."""
    ch_id = str(channel.get("id") or "")
    if not ch_id:
        return budget
    live = {e["platform"]: e for e in poll(channel)}
    with _lock:
        mine = {k: c for k, c in _captures.items() if c.channel_id == ch_id}
    for key, cap in mine.items():
        plat = key.split(":", 1)[1]
        if plat in live and cap.sink.is_alive():
            continue
        if not cap.sink.is_alive():
            _stop_capture(cap, reason=cap.sink.disconnect_reason or "sink died")
        elif plat not in live:
            _stop_capture(cap, reason="stream ended")
    for plat, entry in live.items():
        key = f"{ch_id}:{plat}"
        with _lock:
            if key in _captures:
                continue
            delay = restart_delay_sec(
                _restart_fails.get(key, 0), base=restart_cooldown,
            )
            cooldown_left = _last_start.get(key, 0.0) + delay - time.monotonic()
        if cooldown_left > 0:
            logger.debug("archive watchdog: %s restart cooldown %.0fs", key, cooldown_left)
            continue
        if isinstance(budget, _StartBudget):
            if budget.remaining <= 0:
                break
        elif budget is not None and budget <= 0:
            break
        started = _start_capture(
            channel, plat, entry, sink_factory,
            budget=budget if isinstance(budget, _StartBudget) else None)
        if started and isinstance(budget, int):
            budget -= 1
    return budget


def _start_capture(channel: dict, platform: str, entry: dict, sink_factory,
                   budget: Optional[_StartBudget] = None) -> bool:
    """Start one capture. Returns True when a capture was actually started (so
    the pass budget is only spent on real work)."""
    ch_id = str(channel.get("id") or "")
    slug = _slug_for(channel, platform)
    start_ms = _to_epoch_ms(entry.get("started_at")) or (time.time() * 1000.0)
    # Real YouTube videoId when extraction found one (the archive row then
    # links to the actual video); synthetic fallback keeps the stable
    # f"{platform}-live-{slug}-{ms}" key shape when no id could be extracted.
    video_id = entry.get("videoId") or f"{platform}-live-{slug}-{int(start_ms)}"
    title = entry.get("title") or slug
    key_title = canonical_key(title, entry.get("started_at"))
    if budget is not None:
        if _stop.is_set() or not budget.claim():
            return False
    sink = sink_factory(platform, channel, entry, video_id, start_ms)
    cap = Capture(ch_id, platform, video_id, slug, title, start_ms, key_title, sink)
    key = f"{ch_id}:{platform}"
    with _lock:
        if key in _captures:
            return False
        _captures[key] = cap
        _last_start[key] = time.monotonic()
    try:
        from services import archive_db

        archive_db.upsert_video({
            "platform": platform,
            "video_id": video_id,
            "channel": slug,
            "title": title,
            "started_at": _iso_from_epoch_ms(start_ms),
            # A capture IS a live broadcast — never default it to 'vod' (that
            # misclassified 37 twitch-live-* rows and the titiltei stream row
            # as regular uploads). Channel fetches re-classify ended captures
            # (YouTube -> 'stream', Twitch/Kick -> 'vod').
            "kind": "live",
            "status": "known",
            "canonical_key": key_title,
        })
    except Exception as exc:
        logger.debug("archive watchdog: video row failed for %s: %s", video_id, exc)
    sink.start()
    logger.info("archive chat capture started: %s %s (%s)", platform, video_id, title)
    return True


def _note_stop_for_backoff(cap: Capture, key: str) -> None:
    """Count a short-lived capture as a failed start, or clear the count.

    A sink that dies within ``RESTART_FAIL_WINDOW_SEC`` of its start did not
    deliver what it promised; the next attempt waits twice as long. A capture
    that survived the window proves the source works and resets the ladder.
    """
    started = _last_start.get(key)
    if started is None:
        return
    lived = time.monotonic() - started
    with _lock:
        if lived < RESTART_FAIL_WINDOW_SEC:
            fails = _restart_fails.get(key, 0) + 1
            _restart_fails[key] = fails
            delay = restart_delay_sec(fails)
        else:
            _restart_fails.pop(key, None)
            fails = 0
            delay = RESTART_COOLDOWN_SEC
    logger.info(
        "archive watchdog: %s %s lived %.0fs - next start in %.0fs (%d failed start(s))",
        cap.platform, cap.video_id, lived, delay, fails,
    )


def _stop_capture(cap: Capture, *, reason: str) -> None:
    key = f"{cap.channel_id}:{cap.platform}"
    with _lock:
        _captures.pop(key, None)
    _note_stop_for_backoff(cap, key)
    try:
        cap.sink.stop()
    except Exception as exc:
        logger.debug("archive watchdog: sink stop failed for %s: %s", cap.video_id, exc)
    try:
        from services import archive_db

        archive_db.upsert_video({
            "platform": cap.platform,
            "video_id": cap.video_id,
            "channel": cap.channel,
            "title": cap.title,
            "started_at": _iso_from_epoch_ms(cap.started_at_ts),
            "ended_at": _iso_from_epoch_ms(time.time() * 1000.0),
            "duration_sec": max((time.time() * 1000.0 - cap.started_at_ts) / 1000.0, 0.0),
            # Keep the kind written at start; re-classification (stream/vod)
            # is the channel fetch's job after the broadcast ends.
            "kind": "live",
            "status": "known",
            "canonical_key": cap.canonical_key,
        })
    except Exception as exc:
        logger.debug("archive watchdog: end row failed for %s: %s", cap.video_id, exc)
    logger.info("archive chat capture stopped: %s %s (%s)", cap.platform, cap.video_id, reason)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _slug_for(channel: dict, platform: str) -> str:
    slug = (channel.get(_SLUG_KEY[platform]) or "").strip()
    if not slug:
        slug = (channel.get("displayName") or channel.get("name")
                or str(channel.get("id") or "unknown"))
    return slug


def _to_epoch_ms(value) -> Optional[float]:
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if ts > 10_000_000_000 else ts * 1000.0  # epoch s → ms
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000.0


def _iso_from_epoch_ms(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="seconds")


# Module self-check: helpers + the shared dedupe key the captures are keyed by.
_EPOCH_MS = _to_epoch_ms("2026-08-01T22:30:00Z")
assert _EPOCH_MS is not None and abs(_EPOCH_MS - 1785623400000.0) < 1.0
assert abs(_to_epoch_ms(1785623400) - 1785623400000.0) < 1.0
assert _to_epoch_ms(None) is None
assert _to_epoch_ms("garbage") is None
assert _iso_from_epoch_ms(1785623400000.0).startswith("2026-08-01T22:30:00")
assert _slug_for({"twitchSlug": " lubumr "}, "twitch") == "lubumr"
assert _slug_for({"kickSlug": "lubu"}, "kick") == "lubu"
assert _slug_for({"youtubeSlug": "@x"}, "youtube") == "@x"
_expected_key = "ultimo-dia-do-mundial|2026-08-01"
assert canonical_key("Último dia do Mundial!", "2026-08-01T22:30:00Z") == _expected_key
