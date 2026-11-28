"""Proactive archive scheduler — keeps every saved channel's history indexed.

Contrast with the search-driven lazy enrichment in routers/archive.py
(_maybe_enrich): this daemon works continuously from boot AND on channel
add, for EVERY saved channel, without waiting for a search to trigger it.

Each pass (immediately at startup, then every PASS_INTERVAL_SEC, plus on
kick_scheduler_pass()):
  1. Twitch  — ingest the latest VOD metadata (GQL, cheap, dedupe-aware).
  2. Kick    — ingest the latest VOD metadata. Kick has NO retro chat API
               (live capture only — see chat_sinks/kick_realtime docstring),
               so this leg is metadata + whatever live capture already
               collected; there is no chat to backfill.
  3. YouTube — ingest metadata + auto-captions (subtitles) for every saved
               vod/clip URL, bounded per pass and with a 1h retry backoff
               behind the bot wall; chat history is enqueued as a kind='chat'
               job (the archive worker fetches it, never inline).
  4. Chat backfill — two legs that ENQUEUE kind='chat' jobs for the archive
               worker: Twitch (the only platform with a retro chat API) for
               every chat-less saved-channel VOD, oldest first; YouTube
               chat-only live-chat replay re-fetch for chat-less streams
               whose historical ingest crash archived captions but zero
               chat. Each fetch is incremental (seeds from the deepest
               stored offset); Twitch backfills self-cap at 2 concurrent
               inside backfill_chat (per-IP GQL 429 limiter, measured).
  5. Transcribe queue — top up ASR jobs at TRANSCRIBE_PRIORITY_LOW for
               Twitch/Kick VODs without transcripts (ready rows with a local
               file AND metadata-only rows — Twitch ingest is metadata-only,
               so the audio is downloaded at transcribe time) and for
               YouTube videos whose captions are permanently unavailable
               (captions_unavailable_at marker). Stale-failed jobs (older
               than FAILED_JOB_FRESH_S) are requeued IN PLACE first, in a
               pass OUTSIDE the duration window, so a long VOD's job is
               never starved past the LIMIT-50 candidate slice; ready rows
               whose archive file was evicted are enqueued (the worker
               downloads at job time) instead of skipped forever. A
               transcript-source search re-enqueues at
               TRANSCRIBE_PRIORITY_HIGH (routers/archive.py) and the
               worker's ORDER BY priority DESC makes those jump the queue.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from services import archive_db, queue_policy

logger = logging.getLogger(__name__)

PASS_INTERVAL_SEC = 180.0
TWITCH_INGEST_LIMIT = 100            # GQL page cap for list_channel_videos
KICK_INGEST_LIMIT = 50
YOUTUBE_INGEST_PER_PASS = 3          # yt-dlp extracts are slow + bot-gated
TRANSCRIBE_QUEUE_PER_PASS = 2
BACKFILL_MAX_MESSAGES = 100_000      # chat-backfill ceiling (worker + search kick)
# 100k rows is the platform ceiling for one sweep (a 12 h dense
# VOD ~= 60-100k rows). The sweep is incremental (seeds from MAX(offset_sec)),
# so a capped run self-heals on the next resume instead of losing chat;
# upgrade path: persist a per-video cursor (offset_sec) with the job row if
# a single VOD ever exceeds the cap.
# Priority tiers live in queue_policy (one named definition; the values are
# unchanged — 0 background, 100 search, 200 preview, 300 live focus). They
# used to be bare numbers here and in the preview hook, with 200 discoverable
# only from a test file.
TRANSCRIBE_PRIORITY_LOW = queue_policy.PRIORITY_BACKGROUND
TRANSCRIBE_PRIORITY_HIGH = queue_policy.PRIORITY_SEARCH    # transcript-source search jump-the-queue
YOUTUBE_RETRY_BACKOFF_S = 3600.0     # bot-wall retry delay per video
FAILED_JOB_FRESH_S = 3600.0          # don't re-run a job failed < 1h ago
# A 'queued' chat row older than this is NOT proof that work is coming. The
# producer guard below treated any queued/running row as "covered", so a row
# the worker never claimed silenced every kick forever: MEASURED 2026-11-23,
# `chat-twitch-2935500902` had been `queued` since 2026-11-21T02:07 (two days),
# the worker was alive and busy transcribing, and the preview panel answered
# `backfill: "running"` at 0.0 from a status call that only saw the row. With
# the refill fix the worker now drains chat beside the ASR lanes; this bound
# is the producer-side half - an abandoned row stops being a silencer.
STALE_QUEUED_JOB_S = 1800.0          # a queued row older than 30 min is not a promise
# Re-fetch window for the per-pass Twitch GQL channel walk: a channel whose
# last successful ingest is fresher than this is skipped for the pass (the
# channel_snapshots table — the same table routers/channels.py consults, same
# contract: touch after a successful non-empty fetch, skip while fresh).
TWITCH_CHANNEL_FRESH_SEC = 600.0     # matches deps.TWITCH_CHANNEL_FRESH_SEC
# Kick obeys the SAME snapshot contract, and for the same reason: it had NO
# gate, so every saved Kick channel paid a Kick API round-trip on EVERY 180 s
# pass while its VOD metadata changed slowly. MEASURED 2026-11-28: 24 Kick
# slugs in this archive, and `channel_snapshots` already carried `kick` rows
# written by routers/channels.py, so the table and the window were there —
# only the scheduler read was missing.
KICK_CHANNEL_FRESH_SEC = 600.0       # matches deps.KICK_CHANNEL_FRESH_SEC
# Persistent no-captions cooldown: a video stamped captions_unavailable_at is
# not re-extracted for this long (survives restarts; the in-memory 1h
# _yt_attempted_at backoff remains the fast-path within a process).
CAPTIONS_UNAVAILABLE_FRESH_S = 86400.0
# Transition-only logging state for the pass-2 idle gate (None = not yet
# logged this process; True = last logged state was idle; False = active).
_pass2_idle_logged: Optional[bool] = None

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _user_active() -> bool:
    """True while the owner is using the app (see services.user_activity)."""
    try:
        from services.user_activity import user_is_active

        return user_is_active()
    except Exception:  # noqa: BLE001 - pacing must never break a pass
        return False


def _background() -> bool:
    """Quiet (autostart) mode: slower pass cadence, smaller per-pass
    budgets - the machine belongs to whoever logged in, not the archive.

    A live click also counts: while the owner is using the app every pass runs
    with the background budgets, so a preview never competes with three yt-dlp
    extractions it did not ask for (measured 2026-10-20: the boot pass's
    extraction held the GIL while a click waited).
    """
    from services.autostart import background_mode

    return background_mode() or _user_active()


def _yt_ingest_budget() -> int:
    """yt-dlp extracts per pass: 1 in background (bot-gated + slow), else 3."""
    return 1 if _background() else YOUTUBE_INGEST_PER_PASS


def _transcribe_budget() -> int:
    """Transcribe enqueues per pass: 1 in background, else 2."""
    return 1 if _background() else TRANSCRIBE_QUEUE_PER_PASS


def _pass_interval() -> float:
    """Seconds between scheduler passes: 6 min in background, else 3 min."""
    return 360.0 if _background() else PASS_INTERVAL_SEC


def _video_id_from_url(url: str) -> str:
    m = re.search(r"[?&]v=([\w-]{6,})", url)
    if not m:
        m = re.search(r"youtu\.be/([\w-]{6,})", url)
    return m.group(1) if m else ""


# --- daemon state -----------------------------------------------------------

_stop = threading.Event()
_wake = threading.Event()
_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_yt_lock = threading.Lock()
_yt_inflight: set[str] = set()  # video_ids currently being ingested
_yt_attempted_at: dict[str, float] = {}  # video_id -> monotonic() last attempt


# --- pass legs --------------------------------------------------------------

def _channels() -> list:
    from deps import settings_mgr

    return settings_mgr.get().saved_channels or []


def _platform_enabled(channel: dict, platform: str) -> bool:
    slug_key = {"twitch": "twitchSlug", "kick": "kickSlug", "youtube": "youtubeSlug"}[platform]
    if not (channel.get(slug_key) or "").strip():
        return False
    flag = {
        "twitch": "channel_twitch_enabled",
        "kick": "channel_kick_enabled",
        "youtube": "channel_youtube_enabled",
    }[platform]
    try:
        from deps import settings_mgr

        return bool(getattr(settings_mgr.get(), flag, True))
    except Exception:
        return True


def _order_channels(channels: list, prio: set[tuple[str, str]]) -> list:
    """Stable priority-first ordering of the saved-channel list.

    Channels inside their top-priority window (just added, or the user
    viewing their page — see archive_db.mark_channel_priority) sort ahead
    of the older backlog; everything else keeps its saved order. Applied
    once per pass, so the YouTube per-pass budget and the backfill legs
    both consume priority channels first. Pure — the caller supplies the
    priority set, which keeps the self-check DB-free."""
    if not prio:
        return channels

    def _is_prio(ch: dict) -> bool:
        for platform, key in (
            ("twitch", ch.get("twitchSlug")),
            ("kick", ch.get("kickSlug")),
            ("youtube", ch.get("youtubeSlug")),
        ):
            slug = (key or "").strip().lower()
            if slug and (platform, slug) in prio:
                return True
        return False

    return sorted(channels, key=lambda ch: not _is_prio(ch))


def _ordered_channels(channels: list) -> list:
    """_order_channels fed with the live priority set from the DB."""
    return _order_channels(channels, archive_db.priority_channel_keys())


# A signature/name error inside an ingest call is a broken collaborator, never a
# channel state: `_ingest_twitch(channel)` was once called with the ingest
# function's stale keyword and the resulting TypeError was logged at `info`
# beside GQL 429s, so a live capture path stayed dead while the log read as
# "channel offline". Classify before logging; never swallow differently.
_DEFECT_ERRORS = (TypeError, AttributeError, NameError, UnboundLocalError)


def _log_ingest_failure(platform: str, who: str, exc: BaseException, suffix: str = "") -> None:
    if isinstance(exc, _DEFECT_ERRORS):
        logger.error(
            "scheduler %s ingest %s failed%s: %r - this is a code defect, not a channel state",
            platform, who, suffix, exc, exc_info=True,
        )
    else:
        logger.info("scheduler %s ingest %s failed%s: %s", platform, who, suffix, exc)


def _ingest_twitch(channel: dict, dedupe_groups: Optional[list] = None) -> None:
    if not _platform_enabled(channel, "twitch"):
        return
    slug = (channel.get("twitchSlug") or "").strip().lower()
    if not slug:
        return
    # Snapshot gate (channels.py contract): a channel fetched within the
    # freshness window is skipped for this pass — the scheduler runs every
    # 180s, so without the gate every saved channel pays a GQL round-trip
    # per pass even though Twitch VOD metadata changes slowly.
    age = archive_db.channel_snapshot_age_sec("twitch", slug)
    if age is not None and age < TWITCH_CHANNEL_FRESH_SEC:
        return
    try:
        from services.archive_twitch import ingest_channel_vods

        rows = ingest_channel_vods(slug, limit=TWITCH_INGEST_LIMIT, groups=dedupe_groups)
        if rows:
            # Same contract as channels.py: touch only after a successful
            # NON-EMPTY fetch, so a dead/empty channel is retried on the
            # next pass instead of being parked by an empty snapshot.
            archive_db.touch_channel_snapshot("twitch", slug)
        logger.info("scheduler twitch ingest %s: %d VOD(s) upserted", slug, len(rows))
    except Exception as exc:  # noqa: BLE001 — GQL 429 / dead channel
        _log_ingest_failure("twitch", slug, exc)


def _ingest_kick(channel: dict, dedupe_groups: Optional[list] = None) -> None:
    if not _platform_enabled(channel, "kick"):
        return
    # Kick Cloudflare/rate-limit freeze: skip the API walk until it lifts
    # (kick_api_service fails fast while frozen — this just avoids the
    # per-pass futile hits).
    from services.kick_gate import kick_gate_active

    if kick_gate_active():
        return
    slug = (channel.get("kickSlug") or "").strip().lower()
    if not slug:
        return
    # Snapshot gate (same contract as _ingest_twitch and channels.py): a
    # channel fetched within the freshness window is skipped for this pass.
    age = archive_db.channel_snapshot_age_sec("kick", slug)
    if age is not None and age < KICK_CHANNEL_FRESH_SEC:
        return
    try:
        from services.archive_kick import ingest_channel

        rows = ingest_channel(slug, limit=KICK_INGEST_LIMIT, download=False,
                                  groups=dedupe_groups)
        if rows:
            # Touch only after a successful NON-EMPTY fetch — an empty or
            # failed walk must be retried next pass, not parked by a stamp.
            archive_db.touch_channel_snapshot("kick", slug)
        logger.info("scheduler kick ingest %s: %d VOD(s) upserted", slug, len(rows))
    except Exception as exc:  # noqa: BLE001 — Kick API 429 / dead channel
        _log_ingest_failure("kick", slug, exc)


def _youtube_covered(video_id: str) -> bool:
    """True when the video is already ingested WITH captions/transcripts.

    A bare row (no captions, no transcripts) is re-ingested to retry the
    caption fetch; a captions-covered row is left alone. A video whose
    persisted no-captions marker (videos.captions_unavailable_at) is fresh
    is ALSO left alone — the last ingest proved there is nothing to fetch,
    and re-extracting every pass/boot (the in-memory 1h backoff dies with
    the process) is exactly the hammering the marker exists to stop. A
    successful caption ingest clears the marker, making the video a
    candidate again."""
    rows = archive_db.query(
        "SELECT captions_unavailable_at FROM videos "
        "WHERE platform='youtube' AND video_id=?",
        (video_id,),
    )
    if not rows:
        return False
    marker = rows[0]["captions_unavailable_at"]
    if marker:
        try:
            if datetime.now(timezone.utc) - datetime.fromisoformat(marker) < timedelta(
                seconds=CAPTIONS_UNAVAILABLE_FRESH_S
            ):
                return True  # known captionless — skip while the marker is fresh
        except (TypeError, ValueError):
            logger.debug("archive_scheduler: swallowed in a best-effort path", exc_info=True)  # unparseable stamp — fall through to the caption checks
    if archive_db.captions_cover("youtube", video_id):
        return True
    return bool(
        archive_db.query(
            "SELECT 1 FROM transcripts WHERE platform='youtube' AND video_id=? LIMIT 1",
            (video_id,),
        )
    )


def _entry_url(item: Any) -> str:
    """Saved-channel vod/clip list entries are dicts ({'id','url',...}) or
    plain URL strings — normalize to the URL (fallback: the bare id)."""
    if isinstance(item, dict):
        return str(item.get("url") or item.get("id") or "")
    return str(item or "")


def _ingest_one_youtube(video_id: str) -> None:
    try:
        from services.archive_ytdlp import ingest_video

        report = ingest_video(video_id)
        queued = _enqueue_chat_job("youtube", video_id)
        logger.info(
            "scheduler yt ingest %s: %d caption segment(s), chat job %s",
            video_id,
            report.get("transcript_segments", 0),
            "queued" if queued else "already covered",
        )
    except Exception as exc:  # noqa: BLE001 — bot wall / dead video
        _log_ingest_failure("yt", video_id, exc, " (retry in 1h)")
    finally:
        with _yt_lock:
            _yt_inflight.discard(video_id)


def _ingest_youtube(channel: dict) -> None:
    """Per-pass YouTube caption ingest for one saved channel.

    Scope is the FULL enumerated uploads+shorts+streams list (not the
    vod/clip URL lists, and shorts are NOT skipped a priori), walked from a
    persistent deep_jobs cursor so the backlog is drained incrementally
    across passes instead of re-crawling each time. The actual sweep lives
    in routers.archive (the same paced/gated caption machinery deep search
    uses), lazy-imported here to avoid the archive->scheduler import cycle
    (archive.py imports us at module top)."""
    if not _platform_enabled(channel, "youtube"):
        return
    # Bot-gate freeze: no extract attempts until it lifts — every attempt
    # fails fast behind the wall (re-arming the freeze) and piles another
    # job row into the panel. The pump's own per-video pacing and the 1h
    # in-memory _yt_attempted_at backoff remain the fast path once the gate
    # clears.
    from services.yt_gate import youtube_gate_active

    if youtube_gate_active():
        return
    handle = str(channel.get("youtubeSlug") or channel.get("youtube") or "").strip()
    if not handle:
        return
    # RATE-BUDGET GATE (measured defect): the caption pump deep-enumerates
    # three YouTube tabs per channel. When the learned budget is dry or a
    # limit-event backoff is armed, running it anyway bought the same refusal
    # every pass and produced 648 rate-limit lines in 4,000 log lines. Skip
    # the whole leg — the cadence multiplier stretches the next pass, and the
    # budget refills with wall time, so this self-clears.
    from services import rate_budget

    if rate_budget.in_backoff("youtube") or rate_budget.auto_exhausted("youtube"):
        _journal_skip(handle, "budget", rate_budget)
        return
    # PROBE GATE: with no proof of a new VOD since the last check, the
    # expensive enumerate is skipped and the per-channel backoff advances
    # (60s -> ... -> 30min), so a quiet channel is not re-crawled every pass.
    from services import probe_gate

    if not probe_gate.should_probe("youtube", handle):
        _journal_skip(handle, "probe_backoff", rate_budget)
        return
    # Lazy import keeps the archive->scheduler dependency one-directional.
    from routers.archive import _run_channel_caption_ingest

    stats = _run_channel_caption_ingest(handle, budget=_yt_ingest_budget())
    # A pass that processed nothing new (or errored) advances the backoff; a
    # pass that archived something new clears it so the next upload is served
    # immediately. The ingest returns a stats dict in production; a test seam
    # may return anything, so only a dict is inspected.
    processed = int(stats.get("processed") or 0) if isinstance(stats, dict) else 0
    probe_gate.note_probe("youtube", handle, found_new=processed > 0)


def _journal_skip(handle: str, reason: str, rate_budget) -> None:
    """Best-effort journal record of a skipped YouTube caption pass."""
    try:
        from services import archive_journal

        archive_journal.emit(
            "scheduler_skip",
            platform="youtube",
            channel=handle,
            reason=reason,
            retry_after_s=round(rate_budget.retry_after_s("youtube"), 1),
            cadence_multiplier=rate_budget.cadence_multiplier("youtube"),
            dedupe_key=f"scheduler_skip:youtube:{handle}:{reason}",
            min_interval_s=300.0,
        )
    except Exception:  # noqa: BLE001 — journal is best-effort
        logger.debug("archive_scheduler: swallowed in a best-effort path", exc_info=True)


def _chat_job_guard(platform: str, video_id: str, *, retry_fresh_failed: bool = False) -> bool:
    """True when a chat backfill job already covers the video — the single
    producer-side dedupe predicate (search auto-kick, preview kick, ingest
    kick and the scheduler all consult it).

    Covered means: stored chat reaches the video's end (chat_covered — full
    capture, or a duration-less capture there is nothing to measure), a
    'chat' job is queued/running, or — unless *retry_fresh_failed* (the
    interactive lanes, where the user asked NOW and the per-video cooldowns
    already bound the hammering) — a job failed within FAILED_JOB_FRESH_S.
    A 'done' job on a chat-less video is the terminal no-chat marker
    (comments disabled / purged), and a 'done' job on a PARTIAL capture
    (rows exist but the newest sits far below the video's end) is terminal
    for the scheduler — but NOT for the user-facing lanes
    (retry_fresh_failed=True): opening the chat / searching is the user
    asking for the full history NOW, and the resume run is incremental
    (seeds from MAX(offset_sec)), so it only re-fetches the missing tail
    and self-heals a mid-sweep failure or a pre-publication empty run.

    A video marked 'blocked' is covered for EVERY caller, retry_fresh_failed
    included: the verdict means its fetch fails identically on every attempt
    (members-only / deleted / private / sub-only). The worker writes it from
    _process_chat_job._mark_chat_fetch_terminal — without this read the hour
    after that verdict requeued the same doomed job again (measured 51 times
    for chat-youtube-zJeYYFlGkwo in backend/logs/worker.log)."""
    if archive_db.video_transcript_kind(platform, video_id) == "blocked":
        return True
    if archive_db.chat_covered(platform, video_id):
        return True
    latest = archive_db.latest_job(platform, video_id, kind="chat")
    if latest and latest["status"] in ("queued", "running"):
        # A QUEUED ROW IS A PROMISE ONLY WHILE IT IS YOUNG. 'running' always
        # counts (something holds it); 'queued' past STALE_QUEUED_JOB_S is an
        # abandoned row, and treating it as coverage is how a video kept
        # answering "already" for two days while the panel said "fetching".
        if latest["status"] == "running":
            return True
        # INTERACTIVE (the user just opened the panel / searched): a queued row
        # is not proof anyone STARTED it. Only 'running' blocks the user's own
        # fetch. Otherwise the 2 475-row backlog froze clicks for up to
        # STALE_QUEUED_JOB_S behind a worker that might be transcribing for an
        # hour. The in-process `_backfill_inflight` dedupe + per-video cooldowns
        # still bound the hammering; a duplicate fetch is incremental and
        # INSERT-OR-IGNORE, so overlap with a background claim is harmless.
        if retry_fresh_failed:
            return False
        try:
            queued_at = datetime.fromisoformat(latest["updated_at"])
            age = (datetime.now(timezone.utc) - queued_at).total_seconds()
        except (TypeError, ValueError):
            age = 0.0  # unparseable - keep today's behaviour
        if age < STALE_QUEUED_JOB_S:
            return True
    if latest and latest["status"] == "done":
        # Terminal markers: no-chat (done job, no rows) is permanent; a
        # partial capture with a done job stays covered unless the user
        # asks now (retry_fresh_failed=True) — the one bounded resume path.
        if not archive_db.has_chat(platform, video_id) or not retry_fresh_failed:
            return True
    if latest and latest["status"] == "failed" and not retry_fresh_failed:
        try:
            fresh = datetime.fromisoformat(latest["updated_at"]) > (
                datetime.now(timezone.utc) - timedelta(seconds=FAILED_JOB_FRESH_S)
            )
        except (TypeError, ValueError):
            fresh = True  # unparseable — treat as fresh failure
        if fresh:
            return True  # failed < 1h ago — don't hammer
    return False


def _enqueue_chat_job(
    platform: str, video_id: str, *,
    job_id: Optional[str] = None,
    retry_fresh_failed: bool = False,
) -> bool:
    """Queue one chat-history backfill job for the archive worker.

    Dedupe = _chat_job_guard (has_chat / queued / running / done /
    fresh-failed unless *retry_fresh_failed*). *job_id* overrides the
    default stable id 'chat-<platform>-<video_id>'; the Twitch interactive
    kick lane keeps its own 'tw-backfill-<vid>' prefix so it never collides
    with legacy time-based rows' ids. The stable id's PK backstops a
    producer race (IntegrityError -> already queued). Returns True when a
    job was enqueued."""
    if _chat_job_guard(platform, video_id, retry_fresh_failed=retry_fresh_failed):
        return False
    job_id = job_id or f"chat-{platform}-{video_id}"
    try:
        archive_db.enqueue_job(job_id, "chat", platform, video_id, priority=0)
        return True
    except sqlite3.IntegrityError:
        # The row already exists (a producer race, or a stale row the guard
        # passed). Re-queue it IN PLACE so the stable job id never orphans a
        # retry. With retry_fresh_failed=True a 'done' row can only be a
        # PARTIAL capture the user asked to resume (the guard proved the
        # stored chat is short of the video's end, so the no-chat marker is
        # excluded by construction) — requeue it like a failed row.
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat(timespec="seconds")
        if retry_fresh_failed:
            # The INTERACTIVE lane also reclaims a STALE 'queued' row in
            # place. A 'queued' row older than STALE_QUEUED_JOB_S is an
            # abandoned row, and refusing to requeue it is how the stable
            # 'tw-backfill-<vid>' id silenced every retry: MEASURED
            # 2026-11-23, the row had been queued since 2026-11-20, backfill_chat
            # returned stopped='queued' with 0 rows, and the panel answered
            # 'running' forever. A YOUNG queued row is still a promise and is
            # left to the worker (return False).
            cutoff = (now - timedelta(seconds=STALE_QUEUED_JOB_S)).isoformat(
                timespec="seconds"
            )
            cur = archive_db.execute(
                "UPDATE archive_jobs SET status='queued', error=NULL, progress=0, "
                "attempts=0, next_retry_at=NULL, updated_at=?, heartbeat=? "
                "WHERE id=? AND (status IN ('failed','done') "
                "OR (status='queued' AND updated_at < ?))",
                (now_iso, now_iso, job_id, cutoff),
            )
        else:
            cur = archive_db.execute(
                "UPDATE archive_jobs SET status='queued', error=NULL, progress=0, "
                "attempts=0, next_retry_at=NULL, updated_at=?, heartbeat=? "
                "WHERE id=? AND status='failed'",
                (now_iso, now_iso, job_id),
            )
        return cur.rowcount == 1


def _backfill_twitch_chat(channels: list) -> None:
    slugs = {str(c.get("twitchSlug") or "").strip().lower() for c in channels}
    slugs.discard("")
    if not slugs:
        return
    # Candidates = chat-less twitch VODs of saved channels. The queue is
    # the inflight tracker now: _enqueue_chat_job dedupes queued/running/
    # done/fresh-failed, and the archive worker (detached, supervised)
    # does the fetching with a per-IP concurrency cap inside backfill_chat.
    # A failed job is a candidate again after FAILED_JOB_FRESH_S (the
    # dedupe gates it): backfill_chat is incremental (seeds from the
    # deepest stored offset), so a mid-fetch 'service error' leaves partial
    # chat that the re-run completes instead of skipping forever.
    ph = ",".join("?" * len(slugs))
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = list(
        archive_db.query(
            """SELECT v.video_id, v.channel, v.started_at FROM videos v
               LEFT JOIN channel_priorities cp
                 ON cp.platform='twitch' AND cp.channel_key=lower(v.channel)
                  AND cp.priority_until > ?
               WHERE v.platform='twitch'
                 AND v.video_id GLOB '[0-9]*'
                 AND lower(v.channel) IN (%s)
                 AND NOT EXISTS (SELECT 1 FROM video_aliases a
                                 WHERE a.platform='twitch' AND a.video_id=v.video_id)
                 AND NOT EXISTS (SELECT 1 FROM messages m
                                 WHERE m.platform='twitch' AND m.video_id=v.video_id)
               ORDER BY (cp.priority_until IS NOT NULL) DESC, v.started_at ASC"""
            % ph,
            (now_iso,) + tuple(slugs),
        )
    )
    enqueued = 0
    for r in rows:
        if _enqueue_chat_job("twitch", r["video_id"]):
            enqueued += 1
    if enqueued:
        logger.info("scheduler twitch chat backfill: %d video(s) queued", enqueued)


def _backfill_youtube_chat() -> None:
    """Retro chat backfill for chat-less YouTube streams (leg 4b) — producer.

    The historical live-chat ingest crash (authorNameTextColor as a raw
    packed-ARGB int) archived captions but ZERO chat rows for streams; the
    covered-skip in _ingest_youtube then froze them forever (chat-less
    streams with captions never re-ingest). This leg enqueues kind='chat'
    jobs for exactly those videos: kind='stream' (was_live), no chat rows.
    The archive worker refetches live-chat replay — chat-only, no caption
    re-fetch (they exist already; re-fetching adds YouTube API pressure).
    'none' chat (stream with replay disabled) records a done job so it is
    not retried forever. Dedupe lives in _enqueue_chat_job (queued/running/
    done/fresh-failed skipped).
    """
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = list(
        archive_db.query(
            """SELECT videos.video_id FROM videos
               LEFT JOIN channel_priorities cp
                 ON cp.platform='youtube' AND cp.channel_key=lower(videos.channel)
                  AND cp.priority_until > ?
               WHERE videos.platform='youtube'
                 AND videos.kind='stream'
                 AND videos.video_id NOT LIKE 'youtube-live-%'
                 AND NOT EXISTS (SELECT 1 FROM messages m
                                 WHERE m.platform='youtube' AND m.video_id=videos.video_id)
               ORDER BY (cp.priority_until IS NOT NULL) DESC, videos.started_at ASC""",
            (now_iso,),
        )
    )
    enqueued = 0
    for r in rows:
        if _enqueue_chat_job("youtube", r["video_id"]):
            enqueued += 1
    if enqueued:
        logger.info("scheduler yt chat backfill: %d video(s) queued", enqueued)


# WS-4 original-title sweep: the manual channel-sync router backfills only
# its own channel at limit=20, so scheduled passes left every pre-WS-4 row
# English-translated forever. One daemon sweep thread at a time — the
# backfill's global fetch throttle serializes anyway — restarted each pass
# until every saved YouTube channel is drained.
#
# BOUNDED, because unbounded it is a background core thief. Measured
# 2026-10-28 with the owner playing a game: `orig-titles-sweep` was 57 % of
# the API's residual CPU (per-thread `GetThreadTimes`), caught mid-TLS-
# handshake, sweeping EVERY archive slug at 100 rows per channel with a 1.5 s
# min gap — a 19-channel / 2 585-row backlog is ~64 minutes of near-constant
# InnerTube work, restarted by every scheduler pass. A pass now (a) yields to
# the owner before each channel, (b) stops after a wall-clock budget and a
# channel cap, and (c) logs one summary line so the pace is observable
# instead of invisible. The backlog still drains — just at a pace a click
# does not have to queue behind.
ORIG_TITLES_SWEEP_LIMIT = 100
ORIG_TITLES_CHANNELS_PER_PASS = 3
ORIG_TITLES_PASS_BUDGET_SEC = 240.0
# How long one pass will wait for the owner to go quiet before giving up on
# this pass. Bounded on purpose (same contract as user_activity.wait_until_idle):
# an app left open with a stray request must still advance the archive.
ORIG_TITLES_IDLE_WAIT_SEC = 45.0
_orig_titles_lock = threading.Lock()
_orig_titles_thread: Optional[threading.Thread] = None


def _backfill_original_titles(channels: list) -> None:
    global _orig_titles_thread
    with _orig_titles_lock:
        if _orig_titles_thread is not None and _orig_titles_thread.is_alive():
            return  # previous sweep still running — this pass skips
        _orig_titles_thread = threading.Thread(
            target=_orig_titles_worker, args=(channels,), daemon=True,
            name="orig-titles-sweep",
        )
        _orig_titles_thread.start()


def _orig_titles_worker(channels: list) -> None:
    from services import user_activity
    from services.archive_ytdlp import backfill_original_titles

    slugs = {(ch.get("youtubeSlug") or "").strip().lower() for ch in channels}
    slugs.discard("")
    # Rows archived from a search or under a renamed slug have no saved
    # channel entry (e.g. 'Lu Bu' vs slug 'lubumr') — sweep every DB
    # channel too; lower() dedupes the case variants ('gaveta'/'Gaveta').
    for r in archive_db.query(
        "SELECT DISTINCT lower(channel) AS slug FROM videos WHERE platform='youtube'"
    ):
        if r["slug"]:
            slugs.add(r["slug"])

    def _owner_busy() -> bool:
        """True when the owner is using the app RIGHT NOW.

        Sampling (not waiting) inside the backfill loop is what keeps a pass
        from running for an hour: the pass stops at the next video instead of
        finishing a 100-row channel first.
        """
        return user_activity.user_is_active()

    started = time.monotonic()
    swept = paused = 0
    fetched = 0
    for slug in slugs:
        if time.monotonic() - started >= ORIG_TITLES_PASS_BUDGET_SEC:
            break
        if swept >= ORIG_TITLES_CHANNELS_PER_PASS:
            break
        # Yield to the owner before starting a channel, but never starve the
        # archive: the wait is bounded and the pass proceeds after it.
        user_activity.wait_until_idle(
            quiet_sec=5.0, max_wait_s=ORIG_TITLES_IDLE_WAIT_SEC,
        )
        try:
            report = backfill_original_titles(
                slug, limit=ORIG_TITLES_SWEEP_LIMIT, should_pause=_owner_busy,
            )
            swept += 1
            fetched += int(report.get("fetched") or 0)
            if report.get("paused"):
                paused += 1
        except Exception as exc:  # noqa: BLE001 — one bad channel never blocks the rest
            logger.debug("orig-title sweep failed for %s: %s", slug, exc)
    if swept:
        logger.info(
            "orig-title sweep: %d channel(s), %d fetched, %d paused, %.0fs "
            "(budget %.0fs, %d/%d channels this pass)",
            swept, fetched, paused, time.monotonic() - started,
            ORIG_TITLES_PASS_BUDGET_SEC, swept, len(slugs),
        )


def _transcribe_video_candidate(platform: str, video_id: str) -> bool:
    """True when the video can still accept a transcribe job.

    Shared by the stale-failed requeue pass and the fresh window: the video
    row must exist, carry no transcript rows yet, and hold no terminal
    verdict (music / blocked — a DRM-dead or instrumental video is never
    re-run)."""
    rows = archive_db.query(
        """SELECT 1 FROM videos
           WHERE platform=? AND video_id=?
             AND NOT EXISTS (SELECT 1 FROM transcripts t
                             WHERE t.platform=videos.platform
                               AND t.video_id=videos.video_id)""",
        (platform, video_id),
    )
    if not rows:
        return False
    return (archive_db.video_transcript_kind(platform, video_id) or "") not in (
        "music", "blocked",
    )


def _requeue_failed_transcribe_job(
    job_id: str, now_iso: str
) -> bool:
    """Requeue one 'failed' transcribe job IN PLACE (stable job id — the
    worker never claims 'failed' rows, so this is the only way back into
    the queue). Returns True when the row was flipped; a raced enqueue
    (row already queued by a search) leaves it untouched.

    P1-1: a job that exhausted max_attempts is NEVER requeued — the
    worker's 3-attempt cap marked it failed as a final verdict, and
    resurrecting it would restart the same doomed cycle (a permanently
    failing remote VOD re-downloading ~350 MB of audio every hour).

    Age-gate jobs are parked permanently: VOD.RIP does not use the user's
    stored cookies to pass an age gate, so a session appearing later is not a
    reason to retry. The job stays 'failed' with the plain skip reason instead
    of cycling once an hour and spending those cookies.
    """
    row = archive_db.query(
        "SELECT attempts, max_attempts, platform, error FROM archive_jobs WHERE id = ?",
        (job_id,),
    )
    try:
        from services.youtube_diag import is_age_gate_job_error

        age_parked = bool(row) and is_age_gate_job_error(row[0]["error"])
    except Exception:
        age_parked = False
    if age_parked:
        logger.info(
            "scheduler kept age-gated job %s parked — cookies are not used for age-restricted videos",
            job_id,
        )
        return False
    if row and int(row[0]["attempts"] or 0) >= int(row[0]["max_attempts"] or 3):
        logger.debug(
            "scheduler skipped failed transcribe job %s — attempts exhausted",
            job_id,
        )
        return False
    cur = archive_db.execute(
        "UPDATE archive_jobs SET status='queued', error=NULL, progress=0, "
        "updated_at=?, heartbeat=? WHERE id=? AND status='failed'",
        (now_iso, now_iso, job_id),
    )
    return cur.rowcount == 1


def _enqueue_finished_live_transcriptions(now_iso: str, cap: int) -> int:
    """One bounded leg for finished lives with chat and no transcript.

    The normal enqueue door refuses every live placeholder id, so these rows
    never got a job at all — the worker's MissingLiveAudio refusal existed but
    had nothing to refuse. Insert the job row directly (enqueue_job's INSERT
    minus that one guard) so the absence of audio becomes a visible reason in
    /api/archive/jobs. Rows with a REAL audio file stay with the VOD leg below,
    unchanged.

    ponytail: once the placeholder door sits behind the worker's audio
    verdict, call archive_db.enqueue_job here and delete this INSERT.
    """
    enqueued = 0
    for row in archive_db.finished_live_candidates(require_audio=False):
        if enqueued >= cap:
            break
        plat, vid = row["platform"], row["video_id"]
        if archive_db.live_audio_path(plat, vid, row["archive_path"]) is not None:
            continue  # the existing VOD leg already enqueues rows with audio
        job_id = f"transcribe-{plat}-{vid}"
        cur = archive_db.execute(
            """INSERT INTO archive_jobs
               (id, kind, platform, video_id, status, priority, created_at, updated_at, heartbeat)
               VALUES (?, 'transcribe', ?, ?, 'queued', ?, ?, ?, ?)
               ON CONFLICT(id) DO NOTHING""",
            (job_id, plat, vid, TRANSCRIBE_PRIORITY_LOW, now_iso, now_iso, now_iso),
        )
        if getattr(cur, "rowcount", 0):
            enqueued += 1
            logger.info(
                "scheduler enqueued finished live %s/%s (chat, no transcript)", plat, vid
            )
    return enqueued


def _enqueue_transcriptions() -> None:
    """Top up transcribe jobs — Twitch/Kick (ready with a local file, or any
    row whose audio can be fetched at transcribe time — see
    archive_transcribe._transcribe_remote_twitch_kick) and YouTube
    captionless rows (captions permanently unavailable). One per-pass budget
    shared by two passes:

      1. Stale-failed requeue — 'failed' transcribe jobs older than
         FAILED_JOB_FRESH_S are requeued IN PLACE first, OUTSIDE the
         duration window. A long VOD's job ranks beyond the LIMIT-50 window
         and would starve forever otherwise (FIX C). Capped at half the
         per-pass budget (P1-1) so fresh candidates always get a share,
         and jobs whose attempts are exhausted are never resurrected.
      2. Fresh window — duration-ASC candidates (shortest first), skipping
         videos with queued/running/fresh-failed work.
    """
    now_utc = datetime.now(timezone.utc)
    fresh_cutoff = now_utc - timedelta(seconds=FAILED_JOB_FRESH_S)
    enqueued = 0
    budget = _transcribe_budget()
    # P1-1: pass 1 may use at most HALF the budget (0 in background mode,
    # where the whole budget is 1) — fresh candidates always get a share
    # instead of starving behind a wall of stale-failed requeues.
    pass1_cap = budget // 2
    now_iso = now_utc.isoformat(timespec="seconds")

    # Pass 1 — stale-failed requeue (window-independent). Jobs whose
    # attempts are exhausted are skipped by _requeue_failed_transcribe_job
    # (P1-1 zombie guard) — a permanently-failing VOD never cycles here.
    # Exhaust-quiet: LIMIT 100 + single per-pass debug summary (no per-job
    # INFO spam when the DB holds a large historical failure backlog).
    _pass1_exhausted = 0
    _pass1_non_candidate = 0
    for r in archive_db.query(
        """SELECT id, platform, video_id FROM archive_jobs
           WHERE kind='transcribe' AND status='failed' AND updated_at < ?
             AND attempts < max_attempts
           ORDER BY updated_at ASC LIMIT 100""",
        (fresh_cutoff.isoformat(timespec="seconds"),),
    ):
        if enqueued >= pass1_cap:
            break
        if not _transcribe_video_candidate(r["platform"], r["video_id"]):
            _pass1_non_candidate += 1
            continue  # transcribed meanwhile / terminal verdict — leave failed
        if _requeue_failed_transcribe_job(r["id"], now_iso):
            enqueued += 1
            logger.info(
                "scheduler requeued stale failed transcribe job %s (%s/%s)",
                r["id"], r["platform"], r["video_id"],
            )
        else:
            _pass1_exhausted += 1
    if _pass1_exhausted or _pass1_non_candidate:
        logger.info(
            "scheduler transcribe pass-1 skipped %d exhausted, %d non-candidate (cap %d, enqueued %d)",
            _pass1_exhausted, _pass1_non_candidate, pass1_cap, enqueued,
        )

    if enqueued >= budget:
        return

    # BOOT-02: the idle gate is now a SETTING, not a hard rule. It used to
    # return early unless transcribe work was ALREADY inflight, which meant
    # a freshly added channel was ingested and then sat there forever: with
    # nothing queued there was nothing to top up from, so the user had to
    # open or search a video by hand before anything was ever transcribed.
    # The gate's original purpose — no boot-time yt-dlp+ffmpeg storm — is a
    # BUDGET problem, and the per-pass budget, the priority ordering and the
    # one-VOD-at-a-time job cap already bound the storm. Default is now the
    # behaviour the user actually asked for (add a channel -> it gets
    # transcribed); the old behaviour stays available as a setting for
    # anyone who wants strictly opt-in transcription.
    global _pass2_idle_logged
    if not queue_policy.auto_transcribe_enabled():
        inflight = list(
            archive_db.query(
                """SELECT 1 FROM archive_jobs
                   WHERE kind='transcribe' AND status IN ('queued','running')
                   LIMIT 1"""
            )
        )
        if not inflight:
            # Gap 3b: INFO on state transition only (debug was invisible; an
            # unconditional INFO would spam every 180s pass).
            if _pass2_idle_logged is not True:
                logger.info(
                    "scheduler transcribe pass-2 idle (no queued/running transcribe "
                    "work; autonomous enqueue disabled by setting)"
                )
                _pass2_idle_logged = True
            return
        if _pass2_idle_logged is True:
            logger.info("scheduler transcribe pass-2 active again")
    elif _pass2_idle_logged is not True:
        logger.info("scheduler transcribe pass-2 active (autonomous enqueue on)")
    _pass2_idle_logged = False
    # Finished lives with chat and no transcript get a job even without audio:
    # the worker's typed refusal is what makes them visible. A separate cap
    # keeps the VOD budget and priority ordering exactly as they were.
    _enqueue_finished_live_transcriptions(now_iso, budget)

    # Pass 2 — fresh candidates. FIX A: twitch/kick rows are candidates
    # WITHOUT a local archive file (the worker downloads the audio at job
    # time), so the archive_path predicate is gone; a ready row whose file
    # was evicted/relocated is enqueued instead of skipped forever (FIX B).
    # Candidate SHAPE moved to queue_policy.latest_per_channel_candidates:
    # the newest N per channel, recency-ordered (N=5 by default). The old
    # `ORDER BY duration_sec ASC LIMIT 50` took the 50 SHORTEST videos in
    # the whole archive, so a channel with a thousand clips pushed every one
    # of its recent VODs out of the window entirely — the exact opposite of
    # "transcribe the latest 5".
    # A finished live with chat + audio on disk is real work, not a placeholder.
    # The candidate query filters live ids by SHAPE, so hand it the eligible
    # ones explicitly (one bounded pass over finished lives).
    eligible_live_ids = [
        row["video_id"] for row in archive_db.finished_live_candidates()
    ]
    rows = queue_policy.latest_per_channel_candidates(
        include_live_ids=eligible_live_ids
    )
    for r in rows:
        if enqueued >= budget:
            break
        vid = r["video_id"]
        plat = r["platform"]
        # A live row is a PLACEHOLDER while the stream is open: its id only
        # becomes a VOD id once the stream ends. A FINISHED live whose audio is
        # already on disk carries no downloadable VOD id either, but ASR needs
        # no download — it is eligible (finished_live_eligible). Refusing an
        # unfinished placeholder here keeps the old exception from failing the
        # whole pass (measured 2026-10-28, two passes enqueued nothing).
        if (archive_db.is_live_placeholder(vid)
                and not archive_db.finished_live_eligible(plat, vid)):
            continue
        latest = archive_db.latest_job(plat, vid, kind="transcribe")
        job_id = f"transcribe-{plat}-{vid}"
        # Routing is decided by the SAME verdict the worker will consult
        # before it runs (queue_policy.transcript_route_verdict) — the two
        # used to be separate copies of the same matrix and could drift.
        # Terminal verdicts (music / blocked) are never re-run, for youtube
        # (captionless-ASR verdicts) AND twitch/kick (the remote route marks
        # deleted/sub-only VODs 'blocked').
        verdict = queue_policy.transcript_route_verdict(plat, vid)
        if verdict in (queue_policy.VERDICT_MUSIC, queue_policy.VERDICT_BLOCKED):
            continue
        if plat == "youtube" and latest is None and verdict in (
            queue_policy.VERDICT_WAIT_CAPTION,
            queue_policy.VERDICT_SKIP_CAPTIONS,
        ):
            # Captions-first policy: create a transcribe job ONLY when the
            # caption question is settled AND there is nothing that already
            # serves as the transcript. Never create while captions are still
            # pending (no marker: the ingest leg is extracting/retrying). The
            # audio is downloaded at transcribe time (no local archive_path).
            continue
        if latest:
            if latest["status"] in ("queued", "running"):
                continue
            if latest["status"] == "failed":
                try:
                    if datetime.fromisoformat(latest["updated_at"]) > fresh_cutoff:
                        continue
                except (TypeError, ValueError):
                    continue  # unparseable — treat as fresh failure
                # Stale failed row inside the window (pass 1 may have spent
                # the budget on older jobs first) — requeue IN PLACE, same
                # stable-job-id contract as pass 1.
                if _requeue_failed_transcribe_job(job_id, now_iso):
                    enqueued += 1
                continue
        try:
            archive_db.enqueue_job(
                job_id, "transcribe", plat, vid, priority=TRANSCRIBE_PRIORITY_LOW
            )
        except sqlite3.IntegrityError:
            continue  # already queued by a search — nothing new
        except ValueError as exc:
            # Any other door rejection (a shape we do not yet know about) is a
            # reason to skip ONE row, never to abandon the pass. A single bad
            # candidate must not cost the archive every transcription it had
            # queued behind it.
            logger.warning("scheduler transcribe enqueue refused %s/%s: %s", plat, vid, exc)
            continue
        enqueued += 1


_OWNER_YIELD_MAX_CONSECUTIVE = 3

# --- our own writeback ceiling -------------------------------------------------
# Measured 2026-11-07 (owner-reported stutter, watcher attribution to this very
# process): `_ingest_kick` -> `ingest_channel` (archive_scheduler.py:246) ran at
# 33.8 MB/s of writeback over one process tree while I: sat at q_avg 6.04 and
# 544 ms per op -- i.e. the archive pass, not the owner's work, was the stall
# actor. The pass is what makes this box stutter, so the pass carries a declared
# ceiling instead of running as fast as the disk allows.
#
# 4 MB/s is deliberately a small fraction of what the volume can take: a pass is
# minutes long and idempotent, so pacing it costs the archive latency, never
# data. `_pace_own_writes` sleeps only the surplus, so a cheap pass pays nothing.
_OWN_WRITE_CEILING_MBPS = 4.0
_write_pace_origin: list[float] = [0.0, 0.0]  # [monotonic_s, bytes_written]


def _own_written_bytes() -> float:
    """Bytes this process has written, cumulative. 0.0 when psutil is absent."""
    try:
        import psutil  # type: ignore[import-not-found]

        return float(psutil.Process().io_counters().write_bytes)
    except Exception:  # noqa: BLE001 — pacing must never break a pass
        return 0.0


def _pace_own_writes(stage: str) -> None:
    """Sleep the surplus when this pass has written faster than the ceiling.

    Called between ingest legs: it never interrupts a write, only delays the
    NEXT one, and the ceiling is derived from the process's own counters so a
    foreign writer on the same volume is not blamed on the archive.
    """
    now = time.monotonic()
    written = _own_written_bytes()
    if not written:
        return
    start_t, start_b = _write_pace_origin
    if not start_t:
        _write_pace_origin[:] = [now, written]
        return
    elapsed = now - start_t
    surplus_s = (written - start_b) / (1024 * 1024) / _OWN_WRITE_CEILING_MBPS - elapsed
    # Re-anchor every window so the debt cannot accumulate across a pass.
    _write_pace_origin[:] = [now, written]
    if surplus_s > 0.05:
        delay = min(surplus_s, 5.0)
        logger.debug(
            "archive scheduler: pacing own writeback before %s (%.1f MB/s ceiling, sleeping %.2fs)",
            stage,
            _OWN_WRITE_CEILING_MBPS,
            delay,
        )
        time.sleep(delay)

_owner_yield_streak = 0
_owner_yield_lock = threading.Lock()


def _owner_took_over(stage: str) -> bool:
    """True when the pass should stop because the owner is using the app.

    The scheduler loop already refuses to START a pass while the owner is
    clicking (``wait_until_idle``), but a pass that started during a quiet
    moment keeps running for minutes — Twitch/Kick/YouTube ingest, two chat
    backfills, the original-title sweep and the transcription top-up — and the
    owner clicking 10 s later lands in the middle of it. Measured 2026-10-28:
    with the owner's game running and one such pass in flight, the API process
    carried 4.25 cores across 125 threads and the standing falsifier's live
    arms inflated together (startup 1 842 → 3 186 ms, gaules 1 647 → 5 145 ms)
    — the same build that had just passed all six arms.

    Stopping between legs is the bounded answer: the pass is idempotent and the
    next cycle resumes it.

    **BOUNDED, because a gate that can starve the archive is a bug, and this one
    could.** ``mark_user_activity`` fires for as long as someone is WATCHING a
    stream, so an unbounded gate would abort every pass for the whole session and
    the archive would only advance after the tab closed. After
    ``_OWNER_YIELD_MAX_CONSECUTIVE`` skipped passes the gate opens anyway and
    logs that it did — the same contract as ``wait_until_idle``'s ``max_wait_s``.
    """
    global _owner_yield_streak
    try:
        from services.user_activity import user_is_active

        if not user_is_active():
            with _owner_yield_lock:
                _owner_yield_streak = 0
            return False
        with _owner_yield_lock:
            _owner_yield_streak += 1
            streak = _owner_yield_streak
        if streak > _OWNER_YIELD_MAX_CONSECUTIVE:
            logger.info(
                "archive scheduler: %d passes yielded to the owner — running this "
                "one anyway before %s (the archive must still advance)",
                streak - 1, stage,
            )
            return False
        logger.info(
            "archive scheduler: yielding to the owner before %s (%d/%d)",
            stage, streak, _OWNER_YIELD_MAX_CONSECUTIVE,
        )
        return True
    except Exception:  # noqa: BLE001 — a gate must never break a pass
        return False


def _run_pass() -> None:
    channels = _channels()
    if not channels:
        return
    # Lazy housekeeping: drop expired priority windows so the table never
    # grows and the next read of the live set is exact.
    try:
        archive_db.expire_channel_priorities()
    except Exception:  # noqa: BLE001 — pruning must never break a pass
        logger.debug("channel priority prune failed", exc_info=True)
    channels = _ordered_channels(channels)
    _write_pace_origin[:] = [time.monotonic(), _own_written_bytes()]
    # ONE dedupe view for the whole pass. The view is a full index scan over every
    # video; MEASURED 2026-11-16 on this box (23 115 videos): 1 109 ms cold (the
    # pages come off a 15.6 GB file) and 41-110 ms warm, and the Twitch leg asked
    # for a fresh one PER CHANNEL - 14 channels meant 14 of them per pass, which is
    # the 2/3 of the profile that landed in `dedupe_view` (watcher
    # dm-e7def83032f029aa377e). A pass is one population; load it once.
    try:
        dedupe_groups = archive_db.dedupe_view()
    except Exception:  # noqa: BLE001 - a failed view must not kill the pass
        logger.debug("dedupe view load failed", exc_info=True)
        dedupe_groups = None
    for ch in channels:
        if _owner_took_over("ingest"):
            return
        _ingest_twitch(ch, dedupe_groups)
        if _owner_took_over("kick ingest"):
            return
        _ingest_kick(ch, dedupe_groups)
        _pace_own_writes("youtube ingest")
        if _owner_took_over("youtube ingest"):
            return
        _ingest_youtube(ch)
    _pace_own_writes("instant-preview kick")
    if _owner_took_over("instant-preview kick"):
        return
    # Instant previews (first 6s of each channel's newest VOD, one platform
    # per channel) — kicked on a background thread so a download never blocks
    # this pass; a channel add/edit (kick_scheduler_pass) also refreshes it.
    try:
        from services.instant_preview import refresh_async

        refresh_async(channels)
    except Exception:  # noqa: BLE001 — the kick must never break a pass
        logger.debug("instant preview kick failed", exc_info=True)
    if _owner_took_over("prefetch kick"):
        return
    # Instant-preview PREFETCH — first ~8s of the 5 newest VODs per
    # (channel, platform), served by proxy_segment/proxy_playlist. Also a
    # background worker (one at a time): fetches are bounded but must never
    # block the pass. A channel add/edit (kick_scheduler_pass) refreshes it.
    try:
        from services.prefetch_cache import kick_prefetch_pass

        kick_prefetch_pass(channels)
    except Exception:  # noqa: BLE001 — the kick must never break a pass
        logger.debug("prefetch kick failed", exc_info=True)
    if _owner_took_over("chat backfill"):
        return
    _backfill_twitch_chat(channels)
    _backfill_youtube_chat()
    if _owner_took_over("original-title sweep"):
        return
    _backfill_original_titles(channels)
    # Owner order 2026-11-24: only TRANSCRIPTION waits for the switch. Chat
    # backfill is cheap network-only work and the only source of the chat heat
    # waves in the UI, so every chat/metadata/prefetch leg above keeps running
    # while paused. The owner's activity yield STAYS: a transcribe top-up
    # starts model work, which is exactly what must not begin under his clicks.
    if _owner_took_over("transcribe top-up"):
        return
    from services.user_activity import transcribe_paused

    if not transcribe_paused():
        _enqueue_transcriptions()


def _loop(*, interval: Optional[float] = None, delay: float = 0.0) -> None:
    # None -> the background-aware default (6 min quiet / 3 min interactive);
    # an explicit interval (tests) wins over both.
    cadence = _pass_interval() if interval is None else interval
    # Boot grace so the first seconds stay uncontended; kick_scheduler_pass()
    # still wakes the daemon immediately regardless.
    if delay and _stop.wait(delay):
        return
    while not _stop.is_set():
        # Never START a pass while the owner is clicking: a pass is minutes of
        # yt-dlp/ASR work and it holds the GIL in bursts. Bounded, so the
        # archive still advances when the app is merely left open.
        try:
            from services.user_activity import wait_until_idle

            wait_until_idle(max_wait_s=20.0, stop=_stop)
        except Exception:  # noqa: BLE001 - pacing must never kill the loop
            logger.debug("archive_scheduler: swallowed in a best-effort path", exc_info=True)
        try:
            _run_pass()
        except Exception:  # noqa: BLE001 - a pass must never kill the daemon
            logger.exception("archive scheduler pass failed")
        if _stop.is_set():
            break
        # Cadence LOWERING, never raising: while any platform's learned budget
        # is exhausted or backed off, stretch the pass interval (bounded). The
        # governor refills with wall time, so this self-clears; an explicit
        # interval (tests) is never scaled.
        effective = cadence
        if interval is None:
            try:
                from services import rate_budget

                effective = cadence * rate_budget.cadence_multiplier()
            except Exception:  # noqa: BLE001 — pacing must never kill the loop
                effective = cadence
        _wake.wait(effective)  # returns immediately on kick_scheduler_pass()
        _wake.clear()


# --- lifecycle --------------------------------------------------------------

def start_archive_scheduler(*, interval: Optional[float] = None, delay: float = 0.0) -> threading.Thread:
    """Start the scheduler daemon thread (idempotent). The first pass runs
    after `delay` seconds (boot grace) or immediately when delay=0 (current
    behavior); afterwards one pass per interval (None -> background-aware
    default: 6 min quiet / 3 min interactive) or on kick."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return _thread
        _stop.clear()
        _wake.clear()
        _thread = threading.Thread(
            target=_loop, kwargs={"interval": interval, "delay": delay}, daemon=True,
            name="archive-scheduler",
        )
        _thread.start()
        return _thread


def stop_archive_scheduler(timeout: float = 10.0) -> None:
    """Stop the daemon. In-flight backfill threads finish on their own."""
    global _thread
    _stop.set()
    _wake.set()
    t, _thread = _thread, None
    if t is not None:
        t.join(timeout=timeout)


def kick_scheduler_pass() -> None:
    """Wake the daemon so a fresh pass starts now (e.g. right after a
    channel is added). No-op when the daemon is not running."""
    _wake.set()


# --- self-check (pure logic; no network, no DB) -----------------------------

assert _video_id_from_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=1") == "dQw4w9WgXcQ"
assert _video_id_from_url("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
assert _VIDEO_ID_RE.fullmatch("dQw4w9WgXcQ")
assert not _VIDEO_ID_RE.fullmatch("dQw4w9WgX")
# Top-priority ordering: a channel inside its priority window leads the
# pass; expired/unrelated priorities leave the saved order untouched.
assert _order_channels(
    [
        {"id": "backlog-1", "twitchSlug": "oldchan"},
        {"id": "hot", "twitchSlug": "newchan"},
        {"id": "backlog-2", "twitchSlug": "zoldchan"},
    ],
    {("twitch", "newchan")},
)[0]["id"] == "hot", "priority channel must lead the pass"
assert [c["id"] for c in _order_channels(
    [
        {"id": "backlog-1", "twitchSlug": "oldchan"},
        {"id": "hot", "twitchSlug": "newchan", "kickSlug": "newchan"},
        {"id": "backlog-2", "twitchSlug": "zoldchan"},
    ],
    {("kick", "newchan")},
)] == ["hot", "backlog-1", "backlog-2"], "kick priority must reorder the list"
assert [c["id"] for c in _order_channels(
    [{"id": "a", "kickSlug": "x"}, {"id": "b", "kickSlug": "y"}],
    {("twitch", "x")},  # expired/mismatched platform — no longer priority
)] == ["a", "b"], "expired or platform-mismatched priority must not reorder"
