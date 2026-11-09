"""Per-channel language detection: platform clues + transcript evidence.

Owner decision (WS-3): **videos.channel_language** (TEXT, nullable) is the
single persisted owner — every video row of a channel carries the channel's
language. Everything the API/UI shows (channel payloads, archive search
hits, preview sessions) reads it. It is written by exactly two paths:

  * platform clue at channel-fetch time (persist_platform_clue) —
    Twitch GQL video.language, Kick channel payload, YouTube innertube
    audio track;
  * transcript evidence (persist_aggregated) — after transcription, when
    the whisper/caption language tally overrides the stored decision.

Resolution precedence (by confidence, not rule order): user per-channel
override (1.0) > videos.original_language consensus, the WS-4 column read
defensively (0.95) > stored decision that a fresh fetch re-stamped (0.85) >
transcript tally (0.4 + 0.5*fraction) > stored decision whose snapshot went
stale (0.5) > unknown (None).

Staleness rule: a stored decision is "fresh" while channel_snapshots says
the channel was fetched within CLUE_STALE_DAYS; after that it decays below a
strong tally, so a channel whose transcript evidence contradicts its old
platform clue converges to the measured language on the next aggregation.
per-segment whisper probabilities are not persisted (transcripts
has only the normalized lang tag), so the tally weights segments equally;
upgrade path is a lang_probability column + weighted tally.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from services import archive_db
from services.language_names import display_name_to_code

logger = logging.getLogger(__name__)

# Language families the pipeline knows; anything else keeps its raw ISO-ish
# code lowercased ('ja', 'ko', ...) so non-pt/en/es channels still flow.
KNOWN = ("pt", "en", "es")

# Minimum transcript segments before the tally may decide a channel's
# language (a handful of stray sections is noise, not a signal).
MIN_TALLY_SEGMENTS = 10
# Stored decision is "fresh" while the channel was fetched within this many
# days; older stamps decay below a strong transcript tally.
CLUE_STALE_DAYS = 90.0
# Worker-driven re-aggregation throttle per (platform, channel).
REAGGREGATE_MIN_GAP_SEC = 600.0

_lock = threading.Lock()
_last_run: dict[tuple[str, str], float] = {}

# THE TALLY IS AN AGGREGATE OVER EVERY TRANSCRIPT OF A CHANNEL, AND THE GRID
# ASKS FOR IT ON EVERY CHANNEL PAGE.
#
# Measured 2026-11-09 by the watcher (psutil io_counters, 5 s window) and
# confirmed here by py-spy: the dev API (`backend/run.py`, pid 59528) read
# **523-884 MB/s** in bursts at 285-576 % CPU, and the stacks were
# `channel_language_tally` -> `query` on repeat. `/api/channel/videos` calls
# `aggregate_channel_language` once per platform per channel, and the startup
# wave opens every saved channel - so one grid fill re-scanned the transcript
# table dozens of times for the same answer, which never changes between two
# pages a second apart.
#
# The cache below serves the SAME value for TALLY_TTL_SEC. It holds ONLY the
# transcript aggregate ({language, segments, videos} over `transcripts.lang`),
# so the writes that matter are the ones that add, delete or re-stamp transcript
# rows: `on_transcribe_done` (after the re-stamp), `delete_video`, and a caption
# ingest. It is NOT invalidated by a platform clue: `persist_platform_clue`
# writes `videos.channel_language`, a column this aggregate never reads — the
# review of that commit measured the consequence (an invalidate on every
# channel-list fetch that returned a clue, i.e. the cache almost never hit, and
# the 2.5 s cold tally on the browse path that caused).
TALLY_TTL_SEC = 300.0
_TALLY_MAX_ENTRIES = 512
_tally_cache: dict[tuple[str, str | None], tuple[float, list[dict]]] = {}
# Bumped by every drop; a read that started under an older generation does not
# store its answer (see `_tally_cached`).
_tally_gen = 0

# The tally query compares with SQLite's `lower()`, which folds ASCII only.
# Keying on Python's `str.lower()` would split ("Émile" vs "émile") or merge
# ("Émile" vs "émile" under Unicode) differently from the SQL, so the key uses
# the SAME fold the query does.
_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _tally_key(platform: str, channel: str) -> tuple[str, str | None]:
    # None and '' are DIFFERENT queries: the SQL compares
    # `lower(channel) = lower(?)`, so a None channel matches nothing while an
    # empty one can match a row stored as ''. Folding None to "" served the empty
    # answer to a caller asking about a NULL channel (and vice versa).
    if channel is None:
        return (platform, None)
    return (platform, channel.translate(_ASCII_FOLD))


def _tally_cached(platform: str, channel: str) -> list[dict]:
    key = _tally_key(platform, channel)
    now = time.monotonic()
    with _lock:
        hit = _tally_cache.get(key)
        if hit is not None and now - hit[0] < TALLY_TTL_SEC:
            # A COPY, not the cached list: callers sort/prune the distribution
            # they get back (the aggregator adds shares and the API shapes it
            # for JSON), and one in-place edit would poison every later read
            # for the rest of the TTL. The row set is one entry per language.
            return [dict(r) for r in hit[1]]
        # The generation this read started under. A write that lands WHILE the
        # query runs must not be stored as a fresh answer: the invalidate it
        # fired already ran, so storing here would resurrect the pre-write
        # distribution for a full TTL with nothing left to drop it.
        gen = _tally_gen
    rows = archive_db.channel_language_tally(platform, channel)
    with _lock:
        if gen == _tally_gen:
            if len(_tally_cache) >= _TALLY_MAX_ENTRIES:
                # oldest-inserted out; the tally is a hint, not a ledger.
                _tally_cache.pop(next(iter(_tally_cache)), None)
            _tally_cache[key] = (time.monotonic(), [dict(r) for r in rows])
    return rows


def invalidate_tally(platform: str, channel: str) -> None:
    """Drop one channel's cached tally (new, deleted or re-stamped transcripts)."""
    global _tally_gen
    with _lock:
        _tally_gen += 1
        _tally_cache.pop(_tally_key(platform, channel), None)


def reset_tally_cache() -> None:
    """Retire every cached tally — a different archive file is a different answer.

    `archive_db` retires its path-keyed memos when the DB path rebinds (test
    suites rebind VODRIP_ARCHIVE_DB and point at a swapped archive copy); a tally
    computed from one file must not be served for another.
    """
    global _tally_gen
    with _lock:
        _tally_gen += 1
        _tally_cache.clear()


def normalize_language(code: Any) -> Optional[str]:
    """Normalize a language clue/tag to its family code.

    'pt-BR'/'pt-pt' -> 'pt'; 'en-US' -> 'en'; 'es-ES'/'es-419' -> 'es';
    display names map to their code ('Portuguese' -> 'pt'); any other
    non-empty code is lowercased and kept as-is; ''/None/'auto' -> None
    (unknown / no hint)."""
    if code is None:
        return None
    text = str(code).strip().lower()
    if not text or text == "auto":
        return None
    name_code = display_name_to_code(text)
    if name_code:
        return name_code
    base = text.split("-")[0]
    return base or None


def _stored_evidence(platform: str, channel: str) -> list[dict]:
    """Stored decision (videos.channel_language) as a candidate, freshness-weighted.

    The stored value is the last decision — platform clue or aggregation
    re-stamp. Its confidence comes from channel_snapshots: a recent fetch
    means the clue was (re)confirmed by the platform, an old one means the
    decision is stale and a strong tally may outrank it."""
    rows = archive_db.channel_video_languages(platform, channel)
    if not rows:
        return []
    age = archive_db.channel_snapshot_age_sec(platform, channel)
    fresh = age is None or age < CLUE_STALE_DAYS * 86400.0
    out = []
    for r in rows:
        lang = normalize_language(r.get("language"))
        if not lang:
            continue
        out.append({
            "language": lang,
            "confidence": 0.85 if fresh else 0.5,
            "source": "platform",
            "videos": int(r.get("videos") or 0),
            "fresh": fresh,
        })
    return out


def _transcript_evidence(platform: str, channel: str) -> tuple[list[dict], int]:
    """Transcript tally candidates: dominant language across every section.

    Returns (candidates, total_segments); [] when evidence is below the
    minimum — the tally must never decide a channel on a handful of rows."""
    rows = _tally_cached(platform, channel)
    total = sum(int(r.get("segments") or 0) for r in rows)
    if total < MIN_TALLY_SEGMENTS:
        return [], total
    out = []
    for r in rows:
        lang = normalize_language(r.get("language"))
        if not lang:
            continue
        frac = int(r.get("segments") or 0) / total
        # 0.4 + 0.5*frac: full dominance scores 0.9, bare majority 0.65 —
        # above a stale stored decision (0.5), below a fresh one (0.85).
        out.append({
            "language": lang,
            "confidence": 0.4 + 0.5 * frac,
            "source": "transcript",
            "segments": int(r.get("segments") or 0),
            "videos": int(r.get("videos") or 0),
        })
    return out, total


def _original_language_evidence(platform: str, channel: str) -> list[dict]:
    """WS-4 clue: videos.original_language consensus (defensive read).

    WS-4 adds original_language in parallel; the column may be absent on
    this build (archive_db.channel_original_languages returns None then).
    When present and a >=50% majority of the channel's videos agree, it is
    the highest-confidence non-user clue (YouTube's declared audio
    language)."""
    rows = archive_db.channel_original_languages(platform, channel)
    if not rows:
        return []
    total = sum(int(r.get("videos") or 0) for r in rows)
    out = []
    for r in rows:
        lang = normalize_language(r.get("language"))
        if not lang:
            continue
        frac = (int(r.get("videos") or 0) / total) if total else 0.0
        if frac >= 0.5:
            out.append({
                "language": lang,
                "confidence": 0.95,
                "source": "original_title",
                "videos": int(r.get("videos") or 0),
            })
    return out


def aggregate_channel_language(
    platform: str,
    channel: str,
    *,
    overrides: Optional[dict[str, str]] = None,
) -> dict:
    """Best-effort language for a channel: {language, confidence, source}.

    Pure function over the DB (no writes); the UI/API read path. Highest
    confidence wins; ties break by source precedence override > original >
    platform > transcript (measured evidence is the last resort, not the
    first)."""
    channel_l = (channel or "").strip().lower()
    if not channel_l:
        return {"language": None, "confidence": 0.0, "source": "none"}
    overrides = overrides or {}
    override = overrides.get(channel) or overrides.get(channel_l)
    ov_lang = normalize_language(override)
    if ov_lang:
        return {"language": ov_lang, "confidence": 1.0, "source": "override"}

    cands = (
        _original_language_evidence(platform, channel)
        + _stored_evidence(platform, channel)
        + _transcript_evidence(platform, channel)[0]
    )
    if not cands:
        return {"language": None, "confidence": 0.0, "source": "none"}
    _SOURCE_ORDER = {"override": 0, "original_title": 1, "platform": 2, "transcript": 3}
    best = max(
        cands,
        key=lambda c: (c["confidence"], -_SOURCE_ORDER.get(c.get("source"), 9)),
    )
    return {
        "language": best["language"],
        "confidence": round(best["confidence"], 3),
        "source": best["source"],
    }


def persist_platform_clue(platform: str, channel: str, clue: Any) -> Optional[str]:
    """Stamp videos.channel_language from a fresh platform fetch.

    Non-null clues overwrite the stored decision (the platform just
    re-confirmed it); a failed/empty clue leaves the stored value intact so
    a transient fetch failure never wipes a known language."""
    lang = normalize_language(clue)
    if lang:
        archive_db.set_channel_language(platform, channel, lang)
        # NO invalidate_tally HERE. The cached value is the transcript aggregate
        # (transcripts.lang); this write touches videos.channel_language, which
        # the aggregate never reads, and the stored decision is re-read live on
        # every aggregation (`_stored_evidence`). Invalidating here fired on
        # every channel-list fetch that returned a clue — measured 2026-11-09 by
        # review of the cache commit: the 5-min cache almost never hit on the
        # browse path and each miss cost the 2.5 s cold tally.
    return lang


def persist_aggregated(platform: str, channel: str) -> Optional[str]:
    """Recompute + persist the channel language from all evidence.

    Writes only when a language was actually decided (never NULLs out a
    known value — a no-evidence channel keeps its last decision). Returns
    the chosen code or None."""
    result = aggregate_channel_language(platform, channel)
    lang = result.get("language")
    if lang:
        archive_db.set_channel_language(platform, channel, lang)
        logger.info("channel language %s/%s -> %s (%s, conf %s)",
                    platform, channel, lang, result.get("source"), result.get("confidence"))
    return lang


def on_transcribe_done(
    platform: str,
    video_id: str,
    detected_lang: Optional[str] = None,
) -> Optional[str]:
    """Post-transcription hook: re-aggregate the video's channel (throttled).

    Called by the whisper worker after a successful job — new transcript
    evidence should converge the channel language. At most one pass per
    (platform, channel) every REAGGREGATE_MIN_GAP_SEC.

    When *detected_lang* is given (the job ran on auto-detection) and its
    family differs from the channel's NOW-known family, the stored rows'
    lang tags are re-stamped to the channel family: whisper misdetected
    because the channel language was unknown at claim time, and search
    filters must agree with the channel decision. Cheap correctness only —
    the rows are never re-transcribed (a real fix is a
    re-transcribe queue keyed by channel-language flips)."""
    channel = archive_db.video_channel(platform, video_id)
    if not channel:
        return None
    invalidate_tally(platform, channel)
    now = time.monotonic()
    key = (platform, channel.lower())
    with _lock:
        last = _last_run.get(key)
        if last is not None and now - last < REAGGREGATE_MIN_GAP_SEC:
            return None
        _last_run[key] = now
    try:
        lang = persist_aggregated(platform, channel)
    except Exception:
        logger.debug("channel language aggregation failed for %s/%s", platform, channel, exc_info=True)
        return None
    if lang and detected_lang:
        det = normalize_language(detected_lang)
        if det and det != lang:
            touched = archive_db.set_transcript_lang(platform, video_id, lang)
            # `persist_aggregated` above re-cached the tally it had just read;
            # the re-stamp then rewrote the transcript rows that tally was made
            # of, so the cached copy describes the rows as they were BEFORE the
            # re-stamp and would serve that distribution for TALLY_TTL_SEC.
            invalidate_tally(platform, channel)
            logger.info(
                "channel language %s/%s is %s but whisper detected %s — "
                "re-stamped %d transcript rows",
                platform, channel, lang, det, touched,
            )
    return lang


def run_aggregation(platform: Optional[str] = None) -> dict:
    """Full pass: recompute every channel language from all evidence.

    Used by the self-check and as an on-demand backfill; returns
    {channels, decided} counters."""
    sql = (
        "SELECT DISTINCT platform, channel FROM videos "
        "WHERE channel IS NOT NULL AND channel != ''"
    )
    params: list[Any] = []
    if platform:
        sql += " AND platform = ?"
        params.append(platform)
    pairs = archive_db.query(sql, params)
    decided = 0
    for r in pairs:
        if persist_aggregated(r["platform"], r["channel"]):
            decided += 1
    return {"channels": len(pairs), "decided": decided}
