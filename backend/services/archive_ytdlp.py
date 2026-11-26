"""YouTube ingestion adapter for the local archive ("local Google").

Fetches metadata, auto captions (VTT), and live-chat replay (NDJSON) for a
YouTube video and writes them through archive_db. Channel walk uses the flat
playlist extractor so the whole channel is one lightweight call.

Live chat is best-effort: only streams (live_status == 'was_live') have chat
replay; VODs yield zero chat rows and report chat: 'none'. Captions come from
YouTube's auto-generated tracks — the primary language (pt preferred, then en,
then any) plus a secondary of the other family (pt/en) when both exist.

All offsets written to the archive are float seconds into the stream
(archive contract). Chat offset uses yt-dlp's replay fragment
videoOffsetTimeMsec (already stream-relative), not the wall-clock
timestampUsec.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

from services import capacity_budget, archive_db, transcript_fix, ytdlp_guard
from services.audio_format import AUDIO_ONLY_FORMAT_SPEC
from services.chat_sinks.yt_live import _base_usec_from_info
from services.content_key import canonical_key, utc_date
from services.ytdlp_ffmpeg import _ytdlp_engine_opts
from services.youtube_diag import is_age_gate_error

# --- the yt-dlp TEST SEAM (do not bind the names, import the MODULE) ---------
#
# Every guard call below reads `ytdlp_guard.guarded_youtube_dl(...)` or
# `ytdlp_guard.guarded_youtube_dl_channel(...)`. That is deliberate and is the
# single seam for the whole process: one
# `monkeypatch.setattr(ytdlp_guard, "guarded_youtube_dl", stub)` intercepts
# every YouTube egress here, in youtube_service, in ytdlp_hls — including any
# added later.
#
# Do NOT `from services.ytdlp_guard import guarded_youtube_dl` here, and do NOT
# re-import it inside a function. Either publishes a second, plausible-looking
# attribute in this module: `archive_ytdlp.guarded_youtube_dl`. A test that
# patches THAT is patching something that is not the seam — it intercepts only
# the calls that resolve through the module global, so a function-local
# re-import silently bypasses it and the REAL yt-dlp runs. That is a live
# network request in a unit test, not a failure, and it is not hypothetical:
# download_bestaudio re-imported the name at function scope and a test patched
# the module attribute and reached YouTube. It cost two escapes before anyone
# noticed, because a redundant import is indistinguishable from a deliberate
# one at the call site.
#
# Note the asymmetry, so the rule is not misapplied: patching
# services.ytdlp_guard DOES intercept a function-local re-import too (the
# import reads the current attribute). The canonical seam is safe either way.
# What is not safe is a consumer attribute that looks like a seam and is not.
# tests/test_guard_binding_seam.py fails if a name binding reappears.

logger = logging.getLogger(__name__)

PLATFORM = "youtube"

# Live-chat replay ingest bounds. A replay is one NDJSON action per line; the
# file can be tens of MB and its decoded row batch several times larger.
# _LIVE_CHAT_PAGE is how many rows are held before one insert_messages call
# (insert_messages' spam collapse works within a page and across pages via its
# cross-flush dedupe, so a smaller page does not lose collapsing).
# _LIVE_CHAT_MAX_ROWS mirrors the Twitch backfill ceiling in
# services/archive_scheduler.py (BACKFILL_MAX_MESSAGES) so both chat paths
# declare the same total bound.
_LIVE_CHAT_PAGE = 2000
_LIVE_CHAT_MAX_ROWS = 100_000


# --- adaptive rate governor (the yt-dlp egress seam) -------------------------
#
# InnerTube is metered at its one /player POST (youtube_innertube._governor_admit),
# which is 100% of that egress. yt-dlp is the OTHER YouTube egress and had NO
# call site at all: extract, bestaudio download, channel listing and the chat
# backfill all went straight at YouTube, unlearned and ungoverned, while the
# transcription path ran straight through them. One yt-dlp operation is the
# unit we can honestly count — yt-dlp makes many inner requests per call and
# they are not observable from here, so the token is drawn ONCE per operation,
# at the operation's entry point.
#
# ENTRY POINT, NOT PER INNER REQUEST — deliberately. The pacing/metering layer
# must not sit inside a request that another layer races on a wall: see the
# note at youtube_innertube.py:47-60, where a sleep inside _player_request blew
# the 2.5s _RACE_TIMEOUT_SEC profile race and had to be moved out to the
# entry point. yt-dlp has the same shape (extract_info fans out internally), so
# the gate lives before the `with ytdlp_guard.guarded_youtube_dl(...)` block, once.
#
# Same accounting as the governed paths: one acquire() per egress unit, the
# same AUTO/USER pool split, the same MAX_AUTO_WAIT_S bound. Only the outcome
# on exhaustion differs — see _governor_admit_ytdlp.
_YTDLP_GOVERNOR_MAX_WAIT_S = 30.0  # bounded; a job is never told to wait forever


class YtGovernorExhausted(RuntimeError):
    """The learned YouTube budget refused a yt-dlp operation.

    TRANSIENT by construction, and deliberately worded so the job queue treats
    it as such: the text names the rate limit so archive_db.update_job's
    gate/rate path requeues the job instead of burning max_attempts on it, and
    it avoids every yt_gate / age-gate marker so it is never mistaken for a
    bot wall or a credential problem. A dry pool refills at the learned
    ceiling, so the job drains on a later pass — this is a delay, not a
    verdict about the video.
    """


def _governor_admit_ytdlp(
    source: str = "auto", kind: str = "yt_dlp", *, interactive: bool = False,
) -> None:
    """Admit ONE yt-dlp operation against the learned YouTube budget.

    Meters exactly one token, then bounds the consequence of an exhausted
    pool: AUTO waits at most _YTDLP_GOVERNOR_MAX_WAIT_S and a USER caller
    never waits at all; if the budget is still dry afterwards the operation is
    REFUSED with a clear, attributable error. Never sleeps forever, never
    deadlocks, and never silently proceeds into a wall it was told to avoid.
    """
    try:
        from services.rate_budget import (
            MAX_AUTO_WAIT_S,
            acquire,
            in_backoff,
            retry_after_s,
        )
    except Exception:  # noqa: BLE001 — governor unavailable, never a new failure
        logger.debug("rate_budget unavailable — yt-dlp egress ungated", exc_info=True)
        return
    # Fast refuse while a real limit event's backoff is armed. This is the fix
    # for the measured hot loop: a dry AUTO pool used to draw a token, pay the
    # bounded ~1s wait and retry on the very next pass, forever. Backoff is
    # consulted BEFORE acquire so the pass is never stalled by a platform that
    # has already told us to stop.
    if not interactive and in_backoff(PLATFORM):
        raise YtGovernorExhausted(
            f"yt-dlp {kind} refused: {PLATFORM} in rate-limit backoff for "
            f"{retry_after_s(PLATFORM):.0f}s — retrying later"
        )
    try:
        decision = acquire(PLATFORM, source, kind=kind)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 — the governor is advisory, never a failure mode
        logger.debug("rate_budget: yt-dlp admission check failed", exc_info=True)
        return
    if decision.allowed:
        return
    # On-demand work is never queued behind background work, and a USER pool
    # is exhausted the moment it is spent — refuse it immediately and say so.
    if interactive or decision.source == "user":
        raise YtGovernorExhausted(
            f"yt-dlp {kind} refused: the on-demand YouTube budget is spent "
            f"(platform={PLATFORM} source={decision.source} "
            f"ceiling={decision.ceiling_rpm:.1f} rpm)"
        )
    wait = min(_YTDLP_GOVERNOR_MAX_WAIT_S, MAX_AUTO_WAIT_S, max(0.0, float(decision.wait_s)))
    _journal_refusal(kind, decision, wait)
    if wait > 0:
        logger.info(
            "rate_budget: pacing yt-dlp %s for %.1fs (%s pool dry, ceiling %.1f rpm)",
            kind, wait, decision.source, decision.ceiling_rpm,
        )
        time.sleep(wait)
    raise YtGovernorExhausted(
        f"yt-dlp {kind} refused: YouTube rate limit budget still exhausted after "
        f"waiting {wait:.0f}s (platform={PLATFORM} source={decision.source} "
        f"ceiling={decision.ceiling_rpm:.1f} rpm) — retrying later"
    )


def _journal_refusal(kind: str, decision: Any, wait_s: float) -> None:
    """Best-effort journal record of a budget refusal (never blocks the tick)."""
    try:
        from services import archive_journal

        archive_journal.emit(
            "ytdlp_refused",
            platform=PLATFORM,
            kind=kind,
            source=decision.source,
            ceiling_rpm=round(float(decision.ceiling_rpm), 2),
            wait_s=round(float(wait_s), 1),
            dedupe_key=f"ytdlp_refused:{kind}:{decision.source}",
            min_interval_s=120.0,
        )
    except Exception:  # noqa: BLE001
        logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)

# Priority rule: YouTube > Twitch > Kick (lower number wins).
_CAPTION_LANG_PREF = ("pt", "pt-br", "en", "en-orig")
# Payload fallback order: VTT (word timestamps) -> json3 -> srv3 (XML). The
# timedtext API has been observed to rate-limit the VTT endpoint (HTTP 429)
# while json3/srv3 still serve.
_CAPTION_FMTS = ("vtt", "json3", "srv3")
_CAPTION_RETRIES = 2
_CAPTION_BACKOFF_S = 1.0

_TS_RE = re.compile(r"^(\d{8})$")
_CUE_RE = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})\.(\d{3})"
)
_WORD_TS_RE = re.compile(r"<(\d{2}):(\d{2}):(\d{2})\.(\d{3})><c>([^<]*)</c>")
_TAG_RE = re.compile(r"<[^>]+>")
# YouTube ASR inserts a speaker-turn marker at caption speaker changes. It
# arrives HTML-escaped ("&gt;&gt;") in the raw payloads; strip both forms.
_TURN_MARKER_RE = re.compile(r"(?:&gt;|>){2,}")


def _strip_turn_markers(text: str) -> str:
    """Remove YouTube ASR speaker-turn markers (">>" / "&gt;&gt;") from caption
    text and collapse the whitespace they leave behind.

    The marker is a cue artifact (speaker change), never spoken content, so it
    must not reach the transcripts table or the preview subtitles panel. A cue
    that contained only markers collapses to '' and is dropped by callers."""
    cleaned = _TURN_MARKER_RE.sub(" ", text)
    return re.sub(r"\s+", " ", cleaned).strip()


# --- canonical_key: services.content_key (shared by every adapter) --------


# --- parsing ---------------------------------------------------------------

def _clean_caption_text(raw: str) -> str:
    """Raw caption text -> stored transcript text (source-level cleaning).

    YouTube timedtext ships the caption text XML-escaped, so an ASR speaker
    change marker arrives as '&gt;&gt;' (and a spoken '&' as '&amp;'); the
    json3/srv3 fallback payloads can carry the same marker raw. Unescape
    first, then drop every '>>' marker (the ASR emits it to flag speaker
    changes, often mid-segment) so transcripts read as plain speech. Words
    are cleaned through the same pass.
    a '>>' that is genuinely part of the spoken text (possible in
    manual tracks) is dropped too — the marker cannot be told apart from
    it, and it has no search value.
    """
    text = html.unescape(raw)
    return re.sub(r"\s*>{2,}\s*", " ", text).strip()


def _parse_vtt(text: str) -> list[dict]:
    """Convert a VTT caption document to archive transcript segments.

    Segments: {seg_idx, start_sec, end_sec, text, words}. words is a
    best-effort list of {word, start, end} built from YouTube's inline
    word timestamps (<00:00:03.199><c> sei.</c>); empty when the track has
    none. Filler cues (empty text) are dropped.
    """
    segments: list[dict] = []
    idx = 0
    # Group lines into cue blocks on truly empty lines; YouTube auto-captions
    # put a leading whitespace-only continuation line INSIDE a block
    # (" \nNão sei."), so whitespace-only lines must NOT split blocks.
    blocks: list[list[str]] = []
    cur: list[str] = []
    for ln in text.splitlines():
        if ln == "":
            if cur:
                blocks.append(cur)
                cur = []
        else:
            cur.append(ln)
    if cur:
        blocks.append(cur)
    for block_lines in blocks:
        if not block_lines:
            continue
        m = _CUE_RE.match(block_lines[0].strip())
        if not m:
            continue  # WEBVTT header, NOTE/STYLE/REGION blocks
        start = _cue_secs(*m.groups()[:4])
        end = _cue_secs(*m.groups()[4:])
        raw = " ".join(block_lines[1:])
        cleaned = _clean_caption_text(_TAG_RE.sub("", raw).replace("\n", " "))
        if not cleaned:
            continue
        words = _vtt_words(raw, end)
        segments.append({
            "seg_idx": idx,
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
            "text": cleaned,
            "words": words,
        })
        idx += 1
    return segments


def _cue_secs(hh: str, mm: str, ss: str, mmm: str) -> float:
    return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(mmm) / 1000.0


def _vtt_words(raw: str, cue_end: float) -> list[dict]:
    """Timestamped tokens only; untagged words carry no time -> skipped."""
    out: list[dict] = []
    for m in _WORD_TS_RE.finditer(raw):
        start = _cue_secs(*m.groups()[:4])
        word = _clean_caption_text(m.group(5))
        if not word:
            continue
        out.append({"word": word, "start": round(start, 3), "end": round(cue_end, 3)})
    for j in range(len(out) - 1, 0, -1):
        out[j - 1]["end"] = out[j]["start"]
    return out


def _parse_json3(text: str) -> list[dict]:
    """Convert a json3 caption document (timedtext ?fmt=json3) to segments.

    Same shape as _parse_vtt: {seg_idx, start_sec, end_sec, text, words}.
    Events carry absolute tStartMs/dDurationMs (observed: same timeline as
    srv3's <p t=...>); per-segment tOffsetMs become word timestamps. Events
    without a duration run to the next event's start (+2s fallback).
    """
    try:
        doc = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return []
    events = doc.get("events") or [] if isinstance(doc, dict) else []
    starts = []
    for ev in events:
        t = ev.get("tStartMs")
        starts.append(float(t) / 1000.0 if t is not None else None)
    segments: list[dict] = []
    idx = 0
    for i, ev in enumerate(events):
        start = starts[i]
        if start is None:
            continue
        dur = ev.get("dDurationMs")
        if dur is not None:
            end = start + float(dur) / 1000.0
        else:
            end = next((s for s in starts[i + 1:] if s is not None), start + 2.0)
        segs = ev.get("segs") or []
        text = _clean_caption_text("".join(str(s.get("utf8", "")) for s in segs))
        if not text:
            continue
        words = []
        for s in segs:
            off = s.get("tOffsetMs")
            if off is None:
                continue
            w = _clean_caption_text(str(s.get("utf8", "")))
            if not w:
                continue
            words.append({
                "word": w,
                "start": round(start + float(off) / 1000.0, 3),
                "end": round(end, 3),
            })
        for j in range(len(words) - 1, 0, -1):
            words[j - 1]["end"] = words[j]["start"]
        segments.append({
            "seg_idx": idx,
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
            "text": text,
            "words": words,
        })
        idx += 1
    return segments


def _parse_srv3(text: str) -> list[dict]:
    """Convert a srv3 (timedtext XML) caption document to segments.

    <p t=... d=...> paragraphs with optional <s t=...> word spans. Observed
    on real tracks: t is absolute milliseconds on the same timeline as
    json3's tStartMs (verified against a live pt auto-caption track), and
    the a="1" attribute marks karaoke continuation paragraphs (empty filler)
    rather than a different clock. if a track ever carries true
    relative offsets, the upgrade is cumulative accumulation — none of the
    formats we see today need it.
    """
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    segments: list[dict] = []
    idx = 0
    for p in root.iter("p"):
        t = p.get("t")
        if t is None:
            continue
        start = float(t) / 1000.0
        d = p.get("d")
        end = start + (float(d) / 1000.0 if d else 0.0)
        text = _clean_caption_text("".join(p.itertext()))
        if not text:
            continue
        words = []
        for s in p.iter("s"):
            off = s.get("t")
            if off is None:
                continue
            w = _clean_caption_text("".join(s.itertext()))
            if not w:
                continue
            words.append({
                "word": w,
                "start": round(start + float(off) / 1000.0, 3),
                "end": round(end, 3),
            })
        for j in range(len(words) - 1, 0, -1):
            words[j - 1]["end"] = words[j]["start"]
        segments.append({
            "seg_idx": idx,
            "start_sec": round(start, 3),
            "end_sec": round(end, 3),
            "text": text,
            "words": words,
        })
        idx += 1
    return segments


def _sniff_caption_format(data: str, default: str) -> str:
    """The payload's ACTUAL shape; ``default`` is the requested fmt.

    The requested format is not reliably honoured. Measured 2026-10-06: the
    InnerTube ANDROID timedtext endpoint answered a ``fmt=vtt`` request with
    srv3 XML — ``<?xml ...?><timedtext format="3">`` carrying ``<p t= d=><s>``
    paragraphs — for every video probed. Dispatching on the REQUESTED fmt fed
    that XML to _parse_vtt, which found no ``WEBVTT`` header and no ``-->``
    timing lines and returned []. The result was an HTTP 200 carrying
    has_subtitles=true and rows=[]: the caption track was found, fetched
    (232 kB) and then silently dropped. A caption-less video and a
    caption-found-but-unparsed one are indistinguishable from the outside,
    which is why this sniffs instead of trusting the request.

    Strictly additive: a payload whose shape matches the requested format
    still resolves to that same format, so nothing that parses today changes.
    Unrecognised bodies fall through to ``default`` unchanged.
    """
    head = (data or "").lstrip()[:256]
    if head.startswith("WEBVTT"):
        return "vtt"
    if head.startswith("<?xml") or head.startswith("<timedtext"):
        return "srv3"
    if head.startswith("{"):
        return "json3"
    return default


def _parse_caption(fmt: str, data: str) -> list[dict]:
    """Dispatch a caption payload to its parser.

    ``fmt`` is the REQUESTED format and only a default — the body is sniffed
    first, because the timedtext endpoint does not always serve it (see
    _sniff_caption_format). vtt stays the fallback for an unrecognised body.
    """
    fmt = _sniff_caption_format(data, fmt)
    if fmt == "json3":
        return _parse_json3(data)
    if fmt == "srv3":
        return _parse_srv3(data)
    return _parse_vtt(data)


def _iso_from_usec(usec: Any) -> Optional[str]:
    if not usec:
        return None
    try:
        return datetime.fromtimestamp(int(usec) / 1e6, tz=timezone.utc).isoformat(
            timespec="seconds"
        )
    except (TypeError, ValueError, OSError):
        return None


def _text_or_empty(value: Any) -> str:
    """Coerce one raw yt-dlp live-chat renderer field to text (trust boundary).

    Renderer fields are documented strings but some arrive as numbers
    (authorNameTextColor has been observed as a raw packed-ARGB int); a bare
    .strip() on those crashed the whole chat ingest ("'int' object has no
    attribute 'strip'"), dropping every chat row for the video. Numbers
    become their str() form and are then rejected by the downstream format
    checks (e.g. the #RRGGBB color regex), so no row is lost for a shape
    variance."""
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else str(value)


def _parse_live_chat(text: str, base_usec: Optional[float] = None) -> list[dict]:
    """NDJSON text -> archive message rows (thin wrapper over the iterator).

    Kept for callers that already hold the text (the module self-check arms);
    production reads the file through `_iter_live_chat` so a multi-hundred-MB
    replay never becomes one string plus one list."""
    return list(_iter_live_chat(text.splitlines(), base_usec=base_usec))


def _iter_live_chat(lines: Iterable[str], base_usec: Optional[float] = None) -> Iterator[dict]:
    """NDJSON lines -> archive message rows, one row at a time.

    Rows: {offset_sec, user_id, username, text, badges, emotes, ts, color}.
    offset_sec = replay fragment videoOffsetTimeMsec/1000 (stream-relative);
    fragments that lack it (the live-captured early phase) fall back to
    (timestampUsec - base_usec)/1e6 against the stream start. Rows with
    neither anchor are skipped — a raw wall-clock epoch is never a
    VOD-relative offset (it would land a 1.7e9-second row in the middle of
    the chat timeline and break the panel's time mapping).

    Streaming, not `list(...)`: a live-chat replay is one NDJSON line per
    action, and the caller flushes in bounded pages, so peak memory is one
    page instead of the whole file's rows.
    """
    for line in lines:
        if not line.strip():
            continue
        try:
            action_line = json.loads(line)
        except json.JSONDecodeError:
            continue
        rac = action_line.get("replayChatItemAction") or {}
        frag_ms = rac.get("videoOffsetTimeMsec")
        for act in rac.get("actions") or []:
            item = ((act.get("addChatItemAction") or {}).get("item") or {})
            renderer = None
            for key in (
                "liveChatTextMessageRenderer",
                "liveChatPaidMessageRenderer",
                "liveChatMembershipItemRenderer",
            ):
                renderer = item.get(key)
                if renderer:
                    break
            if not renderer:
                continue
            msg = renderer.get("message")
            runs = msg.get("runs") if isinstance(msg, dict) else None
            runs = runs if isinstance(runs, list) else []
            text = "".join(
                str(run.get("text", "")) if isinstance(run, dict) else ""
                for run in runs
            ).strip()
            if not text:
                continue
            author_name = renderer.get("authorName")
            author = _text_or_empty(
                author_name.get("simpleText") if isinstance(author_name, dict) else None
            )
            user_id = _text_or_empty(renderer.get("authorExternalChannelId")) or None
            usec = renderer.get("timestampUsec")
            if frag_ms is not None:
                offset = float(frag_ms) / 1000.0
            elif base_usec is not None and usec is not None:
                offset = (float(usec) - base_usec) / 1e6
            else:
                continue  # no anchor — cannot produce a VOD-relative offset
            badges = []
            for b in renderer.get("authorBadges") or []:
                badge = b.get("liveChatAuthorBadgeRenderer") if isinstance(b, dict) else None
                tip = _text_or_empty(badge.get("tooltip") if isinstance(badge, dict) else None)
                if tip:
                    badges.append(tip)
            emotes = []
            for run in runs:
                emoji = run.get("emoji") if isinstance(run, dict) else None
                if not isinstance(emoji, dict):
                    continue
                shortcuts = emoji.get("shortcuts")
                emotes.append({
                    "id": _text_or_empty(emoji.get("emojiId")) or None,
                    "text": _text_or_empty(
                        shortcuts[0] if isinstance(shortcuts, list) and shortcuts else None
                    ),
                })
            # YouTube live-chat renderers carry the author's chat color as
            # #RRGGBB (authorNameTextColor); Twitch GQL VOD comments have no
            # equivalent, so twitch rows stay NULL and the UI uses the
            # per-platform palette. Only well-formed hex is stored. Some
            # renderers send it as a raw packed-ARGB int — _text_or_empty
            # coerces it and the hex check below rejects it (NULL).
            color = _text_or_empty(renderer.get("authorNameTextColor"))
            if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                color = None
            yield {
                "offset_sec": round(offset, 3),
                "user_id": user_id,
                "username": author,
                "text": text,
                "badges": badges,
                "emotes": emotes,
                "ts": _iso_from_usec(usec),
                "color": color,
            }


# --- extraction -------------------------------------------------------------

def _yt_opts(outdir: Path, *, video_id: Optional[str] = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 30,
        **_ytdlp_engine_opts(),
        # live_chat arrives as a subtitle entry (ext 'json'); with
        # skip_download yt-dlp never writes subtitles, so ingest_video calls
        # ydl._write_subtitles explicitly inside the guarded instance.
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["live_chat"],
        "outtmpl": str(outdir / "%(id)s.%(ext)s"),
    }
    _apply_youtube_session(opts, video_id=video_id)
    return opts


def _apply_youtube_session(opts: dict, *, video_id: Optional[str] = None) -> None:
    """Wire the app's YouTube auth conditioning into yt-dlp opts.

    Mirrors the app (ytdlp_download / live_capture / chat_sinks.yt_live):
    one session from settings — cookies + po_token + visitor_data when
    configured, anonymous bootstrap otherwise — feeds extractor_args and
    the cookiefile. Never assumes cookies: anonymous is the app's own
    fallback, and the archive path works in both modes. Any wiring failure
    degrades to the legacy bare clients instead of dying."""
    try:
        from services.youtube_session import (
            apply_ytdlp_cookie_opts,
            ytdlp_extractor_args,
            youtube_session_from_settings,
        )

        session = youtube_session_from_settings(video_id=video_id)
        opts["extractor_args"] = ytdlp_extractor_args(session)
        apply_ytdlp_cookie_opts(opts, session)
    except Exception as exc:
        logger.warning("youtube auth wiring unavailable — bare yt-dlp fallback: %s", exc)
        opts.setdefault(
            "extractor_args", {"youtube": {"player_client": ["android", "web_safari"]}}
        )


@contextmanager
def _guarded_youtube_dl(outdir: Path, *, video_id: Optional[str] = None,
                        origin: str = "auto"):
    """guarded_youtube_dl context that records the YouTube bot gate on failure.

    Gate/rate-limit errors arm the process-wide cooldown (services.yt_gate)
    so the worker stops hammering YouTube and requeues its jobs; the
    exception still propagates so each caller keeps its own fail/requeue
    contract.

    *origin* is a parameter (not a hardcoded literal) so the row says who
    was waiting. Every caller here is the archive worker, so the truthful
    value is 'auto' and that is what they pass; the default is 'auto' too
    so a future on-demand caller cannot accidentally label a user's
    request as background work.
    """
    # Governor entry point: one token per extract, taken BEFORE the call
    # (yt-dlp fans out internally, so this is the only place we can pace it
    # without stalling a request mid-flight).
    _governor_admit_ytdlp(origin, "yt_dlp_extract")
    try:
        with ytdlp_guard.guarded_youtube_dl(_yt_opts(outdir, video_id=video_id)) as ydl:
            yield ydl
    except Exception as exc:
        from services.yt_gate import classify_youtube_gate_error, note_youtube_gate

        if classify_youtube_gate_error(exc):
            note_youtube_gate(
                str(exc)[:200], surface="download", origin=origin
            )
        raise


def _is_gate_error(exc: BaseException) -> bool:
    """True when the extract failure signals the IP-level YouTube gate.

    The canonical classifier (services.yt_gate.classify_youtube_gate_error)
    covers the EN bot-wall spellings ("Sign in to confirm you're not a bot",
    "preview unavailable..."). YouTube's player API also serves the gate as
    a localized transient block — observed live: an entire channel failing
    with "Esse conteúdo não está disponível. Tente de novo mais tarde."
    ("This content is not available. Please try again later.") while the
    yt_gate/warm cooldowns were armed. The 'try again later' family is
    transient by wording (a dead video says "unavailable" with no retry
    hint), so classifying it as gate is safe: worst case one short freeze.
    per-locale marker list; upgrade path is a shared classifier in
    yt_gate that maps localized playability reasons once they stabilize."""
    from services.yt_gate import classify_youtube_gate_error

    if classify_youtube_gate_error(exc):
        return True
    msg = (str(exc) or "").lower()
    return (
        ("try again later" in msg or "tente de novo mais tarde" in msg)
        and ("not available" in msg or "não está disponível" in msg)
    )


def _lang_group(lang: str) -> Optional[str]:
    """Language family of a caption track code: 'pt' | 'en' | 'es' | None."""
    base = (lang or "").lower().split("-")[0]
    return base if base in ("pt", "en", "es") else None


def _best_in_group(merged: dict, group: str, fmt: str) -> Optional[tuple[str, str]]:
    """Best (lang, url) track of one language family for a format, or None."""
    for lang in _CAPTION_LANG_PREF:
        if _lang_group(lang) != group:
            continue
        for entry in merged.get(lang) or []:
            if entry.get("ext") == fmt and entry.get("url"):
                return lang, entry["url"]
    for lang, entries in merged.items():
        if _lang_group(lang) != group or lang in _CAPTION_LANG_PREF:
            continue
        for entry in entries:
            if entry.get("ext") == fmt and entry.get("url"):
                return lang, entry["url"]
    return None


def _pick_captions_for(info: dict, fmt: str, *, family: Optional[str] = None) -> list[tuple[str, str]]:
    """Best auto-caption track for one format: [primary], or [] when nothing.

    ONE track per video. The old "bilingual video stores both transcripts"
    rule returned a second, other-family track; storing it inserted the same
    cues twice (same on-screen start, second seg_idx) — 1 018 646 of the
    live archive's 1 142 283 duplicated rows — and `insert_transcript` now
    refuses a second row at a stored position, so fetching it would only
    waste a network round trip. Primary keeps the old order
    (pt > pt-br > en > first).

    family: restrict the pick to ONE language family ('pt'/'en'/'es') — the
    channel's effective language, so a channel known to be PT stores only pt
    captions. None means "whatever the video serves first"."""
    ac = info.get("automatic_captions") or {}
    subs = info.get("subtitles") or {}
    merged = dict(ac)
    for k, v in subs.items():
        merged.setdefault(k, v)
    if family:
        best = _best_in_group(merged, family, fmt)
        return [best] if best else []
    out: list[tuple[str, str]] = []
    for lang in _CAPTION_LANG_PREF:
        for entry in merged.get(lang) or []:
            if entry.get("ext") == fmt and entry.get("url"):
                out.append((lang, entry["url"]))
                break
        if out:
            break
    if not out:
        for lang, entries in merged.items():
            if lang == "live_chat":
                continue
            for entry in entries:
                if entry.get("ext") == fmt and entry.get("url"):
                    out.append((lang, entry["url"]))
                    break
            if out:
                break
    return out


def _pick_caption_for(info: dict, fmt: str) -> tuple[Optional[str], Optional[str]]:
    """Best auto-caption track for one format (primary only)."""
    picks = _pick_captions_for(info, fmt)
    return (picks[0][0], picks[0][1]) if picks else (None, None)


def _close_quietly(resp: Any) -> None:
    """Close an HTTP response, tolerating a duck-typed one that has no close."""
    close = getattr(resp, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:  # noqa: BLE001 - a close must never mask the fetch result
        logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)


def _fetch_caption(ydl: Any, info: dict) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Fetch the best caption track with format fallback (vtt -> json3 -> srv3).

    Each format gets up to _CAPTION_RETRIES attempts with a 1s backoff on
    HTTP 429 (rate limiting); any failure falls through to the next format.
    Returns (lang, fmt, payload) or (None, None, None) when nothing served.
    a real retry policy (exponential backoff + jitter, per-format)
    belongs in a shared HTTP client, not in this adapter.
    """
    for fmt in _CAPTION_FMTS:
        lang, url = _pick_caption_for(info, fmt)
        if not url:
            continue
        for attempt in range(_CAPTION_RETRIES):
            try:
                # The response holds a socket; an unclosed one is only
                # reclaimed by GC (audit 2026-11-01, P2). NOT contextlib.closing:
                # a duck-typed response without `close()` would raise there, and
                # the except below reads that AttributeError as a fetch failure.
                _resp = ydl.urlopen(url)
                try:
                    data = _resp.read().decode("utf-8", "replace")
                finally:
                    _close_quietly(_resp)
                return lang, fmt, data
            except Exception as exc:
                if getattr(exc, "code", None) == 429 and attempt < _CAPTION_RETRIES - 1:
                    time.sleep(_CAPTION_BACKOFF_S)
                    continue
                logger.warning(
                    "caption fetch %s (%s) failed for %s: %s",
                    fmt, lang, info.get("id"), exc,
                )
                break  # next format
    return None, None, None


def _fetch_captions(ydl: Any, info: dict, *, family: Optional[str] = None) -> list[tuple[str, str, str]]:
    """Fetch the picked caption track.

    Same policy as _fetch_caption (vtt -> json3 -> srv3, 429 retry/backoff);
    one track per video (see _pick_captions_for). family restricts the pick
    to one language family. Returns [(lang, fmt, payload), ...] — empty when
    nothing served."""
    out: list[tuple[str, str, str]] = []
    for fmt in _CAPTION_FMTS:
        for lang, url in _pick_captions_for(info, fmt, family=family):
            if any(existing_lang == lang for existing_lang, _, _ in out):
                continue  # one track per video is enough
            for attempt in range(_CAPTION_RETRIES):
                try:
                    _resp = ydl.urlopen(url)
                    try:
                        data = _resp.read().decode("utf-8", "replace")
                    finally:
                        _close_quietly(_resp)
                    out.append((lang, fmt, data))
                    break
                except Exception as exc:
                    if getattr(exc, "code", None) == 429 and attempt < _CAPTION_RETRIES - 1:
                        time.sleep(_CAPTION_BACKOFF_S)
                        continue
                    logger.warning(
                        "caption fetch %s (%s) failed for %s: %s",
                        fmt, lang, info.get("id"), exc,
                    )
                    break  # next track/format
        if out:
            break
    return out


def _channel_effective_language(channel: str) -> Optional[str]:
    """Effective language family for a YouTube channel (None = unknown).

    Mirrors the channels-router read (WS-3, routers/channels.py): the
    multi-signal aggregation with per-channel settings overrides (override >
    original-language consensus > platform clue > transcript tally). Used to
    restrict caption ingest to the channel's language so a known-PT channel
    never stores en AND pt rows for the same segment; unknown channels keep
    the legacy all-families rule."""
    if not (channel or "").strip():
        return None
    from services.channel_language import aggregate_channel_language

    try:
        from deps import settings_mgr  # lazy: keeps module import light

        overrides = getattr(settings_mgr.get(), "channel_asr_languages", None) or {}
    except Exception:
        overrides = {}
    result = aggregate_channel_language(PLATFORM, channel, overrides=overrides)
    return result.get("language")


def _video_url(id_or_url: str) -> str:
    if "://" in id_or_url:
        return id_or_url
    return f"https://www.youtube.com/watch?v={id_or_url.strip()}"


def _video_id_from_url(url: str, fallback: str) -> str:
    m = re.search(r"[?&]v=([\w-]{6,})", url)
    if not m:
        m = re.search(r"youtu\.be/([\w-]{6,})", url)
    return m.group(1) if m else fallback


def _fetch_live_chat(ydl: Any, info: dict, video_id: str) -> tuple[int, str, Optional[str]]:
    """Best-effort live-chat replay fetch -> (count, status, error).

    status: 'replay' | 'none' | 'error'. Never raises; failures are
    reported so callers can log and continue (chat is best-effort).

    The replay file is read LINE BY LINE and inserted in bounded pages. It
    used to be `chat_file.read_text()` into `_parse_live_chat`'s single list,
    which held the whole file as one string AND every parsed row at once —
    a multi-hour stream's replay is tens of MB of JSON whose decoded rows are
    several times larger, all of it private commit in a process with a
    declared ceiling. `_LIVE_CHAT_PAGE` bounds the live set; the total is
    bounded by `_LIVE_CHAT_MAX_ROWS` so one pathological file cannot ingest
    forever.
    """
    try:
        chat_file = None
        sub_base = ydl.prepare_filename(info, "subtitle")
        written = ydl._write_subtitles(info, sub_base)
        for sub, _final in written or []:
            if str(sub).endswith(".live_chat.json"):
                chat_file = Path(sub)
                break
        if chat_file and chat_file.is_file():
            base_usec = _base_usec_from_info(info)
            total = 0
            page: list[dict] = []
            with chat_file.open("r", encoding="utf-8", errors="replace") as fh:
                for row in _iter_live_chat(fh, base_usec=base_usec):
                    page.append(row)
                    if len(page) >= _LIVE_CHAT_PAGE:
                        total += _db_write(
                            archive_db.insert_messages, PLATFORM, video_id, page
                        ) or 0
                        page = []
                        if total >= _LIVE_CHAT_MAX_ROWS:
                            logger.warning(
                                "live chat for %s hit the %d row cap - rest of "
                                "the replay skipped",
                                video_id, _LIVE_CHAT_MAX_ROWS,
                            )
                            break
            if page:
                total += _db_write(
                    archive_db.insert_messages, PLATFORM, video_id, page
                ) or 0
            if total:
                return total, "replay", None
            return 0, "none", None  # replay exists but is empty
        return 0, "none", None
    except Exception as exc:
        logger.warning("live chat failed for %s: %s", video_id, exc)
        return 0, "error", str(exc)


def ingest_video(id_or_url: str, *, temp_dir: Optional[Path] = None) -> dict:
    """Ingest one YouTube video: metadata + captions.

    Chat history is NOT fetched inline anymore — the scheduler enqueues a
    kind='chat' job right after a successful ingest and the archive worker
    (detached, supervised) fetches it via backfill_live_chat. This keeps
    ingest cheap and makes chat survive app close + crashes.

    Returns a report dict (video_id, title, channel, started_at,
    duration_sec, canonical_key, caption_lang, transcript_segments,
    chat_messages: 0, chat: 'none'). Raises on metadata extraction failure;
    caption failures are reported, not raised.
    """
    url = _video_url(id_or_url)
    video_id = _video_id_from_url(url, id_or_url.strip())
    # Stable job id: the scheduler re-attempts a failed ingest on its own
    # (kind='ingest' rows are visibility-only — the worker never claims
    # them), so a per-attempt timestamped id piled one permanent 'retrying'
    # row into the jobs panel per attempt. Reusing one row per video keeps
    # the panel truthful: attempts/error/deadline update in place and a
    # successful re-ingest flips the same row to done.
    job_id = f"yt-ingest-{video_id}"
    try:
        _db_write(archive_db.enqueue_job, job_id, "ingest", PLATFORM, video_id, priority=0)
    except sqlite3.IntegrityError:
        logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)  # row from an earlier attempt — reuse it in place
    report: dict = {
        "video_id": video_id,
        "title": "",
        "channel": "",
        "started_at": None,
        "duration_sec": None,
        "canonical_key": "",
        "caption_lang": None,
        "transcript_segments": 0,
        "chat_messages": 0,
        "chat": "none",
        "chat_error": None,
        "caption_error": None,
    }
    own_dir = temp_dir is None
    outdir = Path(tempfile.mkdtemp(prefix=f"yt-{video_id}-")) if own_dir else Path(temp_dir)
    try:
        with _guarded_youtube_dl(outdir, video_id=video_id) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise ValueError(f"no extract info for {url}")
            if info.get("id"):
                video_id = str(info["id"])
            title = str(info.get("title") or "")
            channel = str(info.get("channel") or info.get("uploader") or "")
            started_at = _started_at_iso(info)
            duration = _float_or_none(info.get("duration"))
            key = canonical_key(title, started_at)
            report.update({
                "video_id": video_id,
                "title": title,
                "channel": channel,
                "started_at": started_at,
                "duration_sec": duration,
                "canonical_key": key,
            })

            # Dedupe: YouTube is the highest-priority platform, so nothing can
            # outrank it; still record the key + alias for cross-platform dedupe.
            # Idempotent re-ingest: drop re-derivable rows (transcripts,
            # aliases) first; fetched chat is preserved (see _clear_video_data).
            _db_write(_clear_video_data, video_id)
            if key:
                _db_write(archive_db.set_alias, PLATFORM, video_id, key, note="auto")
            _db_write(archive_db.upsert_video, {
                "platform": PLATFORM,
                "video_id": video_id,
                "channel": channel or "unknown",
                "title": title or video_id,
                "started_at": started_at,
                "duration_sec": duration,
                "archive_path": None,
                "canonical_key": key or None,
                "status": "known",
            })

            # Auto captions -> transcript segments (vtt -> json3 -> srv3
            # fallback; failures stay non-fatal, reported as caption_error).
            # Channel-language-aware: a known family stores ONLY that family
            # (the old rule stored pt AND en rows for the same segment);
            # unknown channels keep the legacy both-families rule.
            eff_lang = _channel_effective_language(channel)
            try:
                tracks = _fetch_captions(
                    ydl, info,
                    family=eff_lang if eff_lang in ("pt", "en", "es") else None,
                )
                if tracks:
                    report["caption_lang"] = tracks[0][0]
                for lang, fmt, data in tracks:
                    segments = _parse_caption(fmt, data)
                    if segments:
                        # Champion-name post-fix: STRONG path only (engine
                        # "captions" is never weak-path eligible) and only on
                        # segments whose words reconstruct the text (no inline
                        # timestamps -> skipped inside fix_segment), so the
                        # join(words) == text contract is preserved.
                        fix_stats = transcript_fix.new_stats()
                        if transcript_fix.enabled():
                            for seg in segments:
                                transcript_fix.fix_segment(
                                    seg, engine="captions", language=lang,
                                    stats=fix_stats,
                                )
                            report["transcript_fix"] = fix_stats
                        _db_write(
                            archive_db.insert_transcript,
                            PLATFORM, video_id, segments,
                            lang=lang,
                        )
                        report["transcript_segments"] += len(segments)
            except Exception as exc:
                logger.warning("captions failed for %s: %s", video_id, exc)
                report["caption_error"] = str(exc)

            # Persistent no-captions verdict: an ingest that stored zero
            # caption segments stamps videos.captions_unavailable_at so the
            # scheduler stops re-extracting the video every pass/boot (the
            # in-memory 1h backoff dies with the process); a later ingest
            # that DID store segments clears the marker, making the video
            # a re-extract candidate again. A caption fetch error stamps
            # too — nothing was stored, and the marker only delays the
            # next attempt by CAPTIONS_UNAVAILABLE_FRESH_S.
            if report["transcript_segments"] > 0:
                _db_write(archive_db.clear_captions_unavailable, PLATFORM, video_id)
                # Race: a transcribe job may have been queued before the
                # captions landed (search/preview kick, an earlier scheduler
                # pass). Captions now serve as the transcript — resolve the
                # job as done so no ASR work is spent on the video.
                _db_write(
                    archive_db.execute,
                    "UPDATE archive_jobs SET status='done', progress=1.0 "
                    "WHERE id=? AND status IN ('queued','running')",
                    (f"transcribe-youtube-{video_id}",),
                )
            else:
                _db_write(archive_db.mark_captions_unavailable, PLATFORM, video_id)

        try:
            _db_write(archive_db.update_job, job_id, status="done", progress=1.0)
        except Exception as exc:  # job bookkeeping must not fail the ingest
            logger.warning("job status update failed for %s: %s", video_id, exc)
    except Exception as exc:
        try:
            # Truthful job error: the old generic 'extract error' hid the
            # real cause (bot-gate / DRM / dead video) AND kept the TASK10
            # requeue on the plain exponential curve — the gate-aware rate
            # path keys off the error text, and 'extract error' alone never
            # matched it. A gate-classified failure names the gate so the
            # retry deadline tracks the freeze instead of hot-retrying.
            #
            # Age gate is checked FIRST and is neither gate nor retryable: it
            # is a per-video refusal, and VOD.RIP deliberately does not spend
            # the user's stored cookies on age-restricted videos. It must not
            # be confused with the IP-level bot gate (whose "sign in to
            # confirm" marker this text also contains) and must not fall
            # through to the generic branch, which requeued it forever.
            if is_age_gate_error(exc):
                from services.youtube_diag import (
                    AGE_GATE_JOB_MARKER,
                    age_gate_actionable_message,
                )

                logger.warning(
                    "youtube %s age-gated — skipped, cookies not used: %s",
                    video_id, exc,
                )
                # Marker first: job errors are truncated to 400 chars and the
                # terminal/parked check in archive_db.update_job reads the text.
                error = f"{AGE_GATE_JOB_MARKER}: {age_gate_actionable_message()}"
            elif _is_gate_error(exc):
                from services.yt_gate import note_youtube_gate

                note_youtube_gate(str(exc)[:200], surface="download", origin="auto")
                error = "extract error: YouTube bot-gate active — retrying after it clears"
            else:
                error = f"extract error: {exc}"
            _db_write(archive_db.update_job, job_id, status="failed", error=error)
        except Exception:
            logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)
        raise
    finally:
        if own_dir:
            try:
                for f in outdir.iterdir():
                    f.unlink(missing_ok=True)
                outdir.rmdir()
            except OSError:
                logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)
    return report


# --- transcribe-time audio download ----------------------------------------

# Wall-clock cap for a bestaudio download: a throttled download (no byte
# progress for minutes, or a crawl) must not pin a worker lane indefinitely.
# Mirrors archive_transcribe._REMOTE_AUDIO_FETCH_TIMEOUT_S.
_YT_DOWNLOAD_TIMEOUT_S = 30 * 60.0


class _YtDownloadTimedOut(RuntimeError):
    """Wall-clock cap exceeded during a bestaudio download.

    TRANSIENT — the transcribe worker requeues the job (never fails it):
    a slow CDN recovers, a dead one keeps the video's other jobs moving.
    Raised from the progress hook, which yt-dlp propagates out of
    extract_info (verified: hook exceptions abort the download)."""


# --- resumable audio download -------------------------------------------------
#
# The transcribe worker hands download_bestaudio a FRESH mkdtemp per attempt
# (archive_transcribe._prefetch_youtube_audio / the YouTube lane), so a
# `continuedl` resume into that outdir could never find anything: the previous
# attempt's .part died with its temp dir. The partial therefore has to live in
# a STABLE per-video directory that outlives the attempt, and only the finished
# file is handed to the caller's outdir.
#
# The batch this exists for is ~335 VODs / ~78 GB of audio at
# size_estimate._DEFAULT_AUDIO_KBPS=160 — on a box where the Steady Watcher
# suspends detached workers, a death mid-transfer used to cost the whole video
# from byte 0.

_AUDIO_RESUME_SUFFIXES = (".part", ".ytdl", ".temp")


def _audio_resume_dir(video_id: str) -> Path:
    """Stable per-video scratch dir for a resumable bestaudio download.

    Lives under the app cache root (the same resolver the transcript-fix cache
    uses) so it survives a process restart, and is keyed by video_id so two
    videos never share a .part. Deliberately NOT the caller's outdir — that one
    is deleted when the attempt ends.
    """
    try:
        from services.settings import _get_appdata_dir, cache_root

        root = cache_root() or _get_appdata_dir()
    except Exception:  # noqa: BLE001 — never block a download on a path probe
        root = Path(tempfile.gettempdir())
    d = Path(root) / "audio-resume" / (video_id or "unknown")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _is_resume_partial(name: str) -> bool:
    """True for yt-dlp's in-progress suffixes (never a finished download)."""
    return name.endswith(_AUDIO_RESUME_SUFFIXES)


def _finished_audio_files(d: Path) -> list:
    """Complete-looking media files in *d*, ignoring .part/.ytdl scratch.

    This is the 'did a download finish' decision. yt-dlp renames .part onto
    the final name only after the body is whole, so a name without a partial
    suffix is complete by construction — and a truncated download can never be
    handed to the transcriber as if it were done.
    """
    try:
        entries = list(d.iterdir())
    except OSError:
        return []
    out = []
    for f in entries:
        if f.is_file() and not _is_resume_partial(f.name):
            try:
                if f.stat().st_size > 0:
                    out.append(f)
            except OSError:
                logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)
    return out


def _partial_bytes(d: Path) -> int:
    """Media bytes already on disk in *d* (the resume offset).

    Only ``.part`` counts: ``.ytdl`` is yt-dlp's own JSON resume-state file,
    not media, so folding it in would overstate how much of the audio is
    really on disk.
    """
    total = 0
    try:
        entries = list(d.iterdir())
    except OSError:
        return 0
    for f in entries:
        if f.is_file() and f.name.endswith(".part"):
            try:
                total += f.stat().st_size
            except OSError:
                logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)
    return total


# The speech recogniser gets AUDIO. Never video.
#
# `bestaudio/best` is the defect: yt-dlp reads `/` as a fallback chain, and its
# `best` selector means "best format containing BOTH video and audio". So the
# moment an extract returns no audio-only format, the chain falls through to a
# muxed h264+aac progressive stream (itag 18) and this function pulls the
# VIDEO bitrate to feed parakeet.
#
# That fall-through is not hypothetical on this box: with the production
# session (auth=cookies_file+po_token+visitor_data) the n-challenge solver is
# unavailable ("n challenge solving failed: Some formats may be missing"), so
# every audio-only itag (140/251) drops out of the format list and `bestaudio`
# has nothing left to match. A real 30-minute download measured 2026-10-05
# came back 156,344,296 bytes — 695 kbps for a file whose audio track is
# 128 kbps, with a 564 kbps h264 stream riding along.
#
# Both rungs are constrained: the tail must still have no video AND must
# still carry audio. The `acodec!=none` half is not decoration — a real
# format list on this box also contains the sb0-sb3 storyboards, which are
# `vcodec=none` too, so a `vcodec=none`-only tail could hand the transcriber
# an mhtml storyboard. When the list genuinely has no audio, yt-dlp raises
# "Requested format is not available", the transcribe worker requeues, and
# nobody pays 5x the bytes for a speech-to-text job.
_AUDIO_ONLY_FORMAT_SPEC = AUDIO_ONLY_FORMAT_SPEC  # one definition; see services/audio_format.py


def download_bestaudio(
    video_id: str, outdir: Path,
    *,
    progress_hook: Optional[Callable[[dict], None]] = None,
    timeout_s: float = _YT_DOWNLOAD_TIMEOUT_S,
) -> Path:
    """Download the best audio track of one video into outdir.

    Reuses the app's YouTube auth conditioning (cookies + po_token +
    visitor_data, anonymous bootstrap fallback) and the bot-gate-aware
    guard: a gate/rate-limit failure arms the process-wide cooldown
    (services.yt_gate) and propagates so the transcribe worker requeues
    the job instead of failing it. Returns the downloaded media file
    (webm/m4a — decode_audio handles either).

    *progress_hook* receives every yt-dlp progress dict (status
    'downloading'/'finished' — the transcribe worker uses it to refresh
    the job heartbeat during the download, P1-2). *timeout_s* is a
    wall-clock cap on the whole download; exceeding it raises
    _YtDownloadTimedOut (transient — caller requeues, never fails).

    The transfer is RESUMABLE: bytes accumulate in a stable per-video resume
    dir (not the caller's throwaway outdir), so an attempt that dies mid-file
    continues from the bytes already on disk instead of re-requesting the whole
    video. A finished file is never re-fetched, and a partial is never
    presented as a finished one."""

    url = _video_url(video_id)
    hooks: list[Callable[[dict], None]] = []
    deadline = time.monotonic() + max(0.0, timeout_s)

    resume_dir = _audio_resume_dir(video_id)
    # Bytes already on disk from a previous attempt. yt-dlp counts only the
    # bytes IT pulled this run, so without folding this in a resumed download
    # would report a percentage starting near zero even though most of the file
    # is already there. Resumed bytes are counted ONCE — as part of the
    # pre-existing offset, never as newly downloaded bytes.
    resume_offset = _partial_bytes(resume_dir)
    if resume_offset:
        logger.info(
            "yt-dlp %s: resuming from %.1f MiB already on disk (%s)",
            video_id, resume_offset / (1024 * 1024), resume_dir,
        )

    def _hook(d: dict) -> None:
        # Cap first: even a hook that only fires on byte progress still
        # bounds the download once bytes ARE flowing (a fully-stalled
        # download is bounded by socket_timeout + the retry ladder).
        if time.monotonic() > deadline:
            raise _YtDownloadTimedOut(
                f"yt-dlp audio download exceeded {int(timeout_s)}s for {video_id}"
            )
        if progress_hook is not None:
            if resume_offset and d.get("status") == "downloading":
                # Report bytes-on-disk, not bytes-this-run: honest progress on
                # a resumed transfer, with no double count (offset + new).
                d = dict(d)
                d["downloaded_bytes"] = (
                    int(d.get("downloaded_bytes") or 0) + resume_offset
                )
            progress_hook(d)

    hooks.append(_hook)
    opts = {
        "format": _AUDIO_ONLY_FORMAT_SPEC,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        # Continue the existing .part instead of restarting the file at byte 0.
        "continuedl": True,
        "outtmpl": str(resume_dir / "%(id)s.%(ext)s"),
        "progress_hooks": hooks,
        **_ytdlp_engine_opts(),
    }
    _apply_youtube_session(opts, video_id=video_id)
    # Governor entry point — the transcription path's own egress. Paced once
    # per download here, never per inner segment request: a resume re-reads
    # hundreds of chunks inside extract_info and pacing those would hold the
    # download hostage.
    _governor_admit_ytdlp("auto", "yt_dlp_bestaudio")
    try:
        with ytdlp_guard.guarded_youtube_dl(opts) as ydl:
            ydl.extract_info(url, download=True)
    except Exception as exc:
        from services.yt_gate import classify_youtube_gate_error, note_youtube_gate

        if classify_youtube_gate_error(exc) or _is_gate_error(exc):
            note_youtube_gate(str(exc)[:200], surface="download", origin="auto")
        raise
    # Pick the finished file by the .part convention, never by size alone: a
    # leftover partial is excluded outright, so a truncated download can never
    # be returned as the media file.
    files = _finished_audio_files(resume_dir)
    if not files:
        raise RuntimeError(f"yt-dlp produced no audio for {video_id}")
    src = max(files, key=lambda f: f.stat().st_size)

    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    dest = outdir / src.name
    try:
        # Hand the caller a real file in ITS outdir (so its cleanup owns the
        # bytes), leaving no copy behind in the resume dir for a later attempt
        # to mistake for a fresh one.
        shutil.move(str(src), str(dest))
    except OSError:
        if not dest.is_file():
            raise
    # Drain the WHOLE resume dir, partials included. yt-dlp renames the .part
    # it consumed onto the final name, so anything still here afterwards is
    # stale (e.g. a partial for a different container extension). Leaving it
    # would make the next attempt resume from, and report progress against,
    # bytes of a file that is no longer being fetched.
    for leftover in list(resume_dir.iterdir()) if resume_dir.is_dir() else []:
        try:
            if leftover.is_file():
                leftover.unlink()
        except OSError:
            logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)
    return dest


def _is_permanent_download_error(exc: BaseException) -> bool:
    """True when the audio download failure can never resolve.

    DRM-protected, age-gated, deleted, private and geo-blocked videos
    return the same error on every attempt — retrying them only hammers
    YouTube. The worker marks such videos transcript_kind='blocked'
    (terminal) instead of letting the retry machinery re-enqueue forever.
    Gate markers ('not a bot' etc.) are NOT permanent — the caller checks
    those first. Transient network errors are not listed either: they flow
    through the normal backoff."""
    msg = (str(exc) or "").lower()
    return any(
        m in msg
        for m in (
            "drm",
            "protected by drm",
            "sign in to confirm your age",
            "faça login para confirmar sua idade",  # pt-BR age-gate
            "confirme sua idade",                    # pt-BR age-gate (broader)
            "age-restricted",
            "age restricted",
            "age verification required",             # EN age-gate
            "age-restricted content",                # EN age-gate
            "confirm your age",
            "confirma tu edad",                      # ES age-gate
            "verificación de edad",                  # ES age-gate
            "contenido restringido por edad",        # ES age-gate (broader)
            "this video is unavailable",
            "video unavailable",
            "this video is private",
            "private video",
            "has been removed",
            "was removed",
            "removed by the uploader",
            "not available in your country",
            "geo-restricted",
            "geo blocked",
            "geo-blocked",
            "playback on other websites",
            "members-only",
            "premium content",
            # Localized markers — yt-dlp speaks the account/browser locale,
            # and this box's archive is pt-BR. MEASURED 2026-11-09 (worker.log
            # 02:37:15): "Seja membro do canal para ter acesso a conteúdo
            # exclusivo" and "Este vídeo não está disponível" reached the job
            # row unmatched, so a members-only / deleted video was never
            # marked terminal and its job re-ran once an hour forever.
            "seja membro do canal",
            "membro do canal",
            "conteúdo exclusivo para membros",
            "este vídeo não está disponível",
            "vídeo não está disponível",
            "este vídeo não está mais disponível",
        )
    )


def backfill_live_chat(video_id: str) -> dict:
    """Retro chat-only backfill for one already-ingested YouTube video.

    Refetches live-chat replay for videos whose chat ingest crashed
    historically (the authorNameTextColor int bug dropped every chat row)
    but whose captions already archived — the scheduler's covered-skip
    would never re-ingest them. Chat-only: no caption re-fetch (they exist
    already; re-fetching adds YouTube API pressure for nothing).

    Returns report {video_id, chat_messages, chat: 'replay'|'none'|'error'}.
    Raises on metadata extraction failure; chat failures are reported, not
    raised (same contract as ingest_video)."""
    url = _video_url(video_id)
    vid = _video_id_from_url(url, video_id.strip())
    report: dict = {
        "video_id": vid,
        "chat_messages": 0,
        "chat": "none",
        "chat_error": None,
    }
    outdir = Path(tempfile.mkdtemp(prefix=f"yt-chat-{vid}-"))
    try:
        with _guarded_youtube_dl(outdir, video_id=vid) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise ValueError(f"no extract info for {url}")
            if info.get("id"):
                vid = str(info["id"])
            report["video_id"] = vid
            if info.get("live_status") in ("was_live", "is_live"):
                n, status, err = _fetch_live_chat(ydl, info, vid)
                report["chat_messages"] = n
                report["chat"] = status
                report["chat_error"] = err
    finally:
        try:
            for f in outdir.iterdir():
                f.unlink(missing_ok=True)
            outdir.rmdir()
        except OSError:
            logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)
    return report


def _started_at_iso(info: dict) -> Optional[str]:
    ts = info.get("timestamp")
    if ts:
        try:
            return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(
                timespec="seconds"
            )
        except (TypeError, ValueError, OSError):
            logger.debug("archive_ytdlp: swallowed in a best-effort path", exc_info=True)
    ud = str(info.get("upload_date") or "").strip()
    if _TS_RE.match(ud):
        return f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}T00:00:00+00:00"
    return None


def _float_or_none(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


# --- channel walk -----------------------------------------------------------


# --- shared DB helpers ------------------------------------------------------

_LOCK_RETRIES = 6
_LOCK_SLEEP_S = 5.0


def _db_write(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a DB write with bounded retry on cross-process lock contention.

    The archive DB is shared with the running backend plus the other
    platform adapters (twitch/kick/chat backfills can hold a write txn for
    many seconds); sqlite busy_timeout alone (10s) is not always enough.
    """
    import sqlite3
    import time as _time

    last: Optional[BaseException] = None
    for attempt in range(_LOCK_RETRIES):
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            last = exc
            if "locked" not in str(exc).lower():
                raise
            if attempt < _LOCK_RETRIES - 1:
                _time.sleep(_LOCK_SLEEP_S)
    assert last is not None
    raise last


def _clear_video_data(video_id: str) -> None:
    """Drop re-derivable rows for one video before a re-ingest.

    Transcripts + aliases are re-derived from the fresh extract and must be
    wiped so the re-ingest stores clean rows. Messages are PRESERVED when
    the video already has chat: wiping them would make the scheduler's chat
    leg (has_chat gate) refetch everything on every pass — a refetch loop
    that re-pays the whole replay fetch each re-ingest. A video with no
    chat rows loses nothing (DELETE on an empty set is a no-op). FTS5
    index entries cascade via the AFTER DELETE triggers on the content
    tables (external-content FTS owns no row data).

    Runs through archive_db.write_transaction(): the wipe is several statements
    and used to take the shared write connection OUTSIDE archive_db._lock
    (`get_conn()` + `with conn:`), so it raced the module's own execute() and
    its first statement could be upgraded from a stale snapshot (instant
    SQLITE_BUSY). BEGIN IMMEDIATE takes the write lock up front, and _lock
    makes the hold visible to every other writer in this process."""
    with archive_db.write_transaction() as conn:
        if not archive_db.has_chat(PLATFORM, video_id):
            conn.execute(
                "DELETE FROM messages WHERE platform=? AND video_id=?", (PLATFORM, video_id)
            )
        cur = conn.execute(
            "DELETE FROM transcripts WHERE platform=? AND video_id=?", (PLATFORM, video_id)
        )
        conn.execute("DELETE FROM video_aliases WHERE platform=? AND video_id=?", (PLATFORM, video_id))
        if cur.rowcount:
            # Raw connection (one transaction for the whole wipe), so the
            # channel-language tally memo has to be dropped by hand.
            archive_db.invalidate_tally_for_video(PLATFORM, video_id)


def list_channel_videos(channel_url: str, *, tab: str = "streams", limit: int = 3) -> list[dict]:
    """Flat-playlist walk of a channel tab; returns [{id, title, duration}].

    Default tab is 'streams' — past live streams are the videos most likely
    to have chat replay (acceptance requires at least one chat source).
    Falls back to the 'videos' tab when the requested tab is empty.
    """
    entries: list[dict] = []
    for t in (tab, "videos") if tab != "videos" else ("videos",):
        url = channel_url.rstrip("/")
        if t:
            url += f"/{t}"
        opts: dict = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": False,
            "extract_flat": True,
            "socket_timeout": 30,
            **_ytdlp_engine_opts(),
        }
        # Governor entry point: one token per channel-tab walk. extract_flat
        # makes this a single cheap listing request, so a flat channel walk is
        # one egress unit, not one per entry.
        _governor_admit_ytdlp("auto", "yt_dlp_channel_list")
        with ytdlp_guard.guarded_youtube_dl_channel(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        for e in info.get("entries") or []:
            if not e.get("id"):
                continue
            entries.append({
                "id": str(e["id"]),
                "title": str(e.get("title") or ""),
                "duration": _float_or_none(e.get("duration")),
            })
        if entries:
            break
    return entries[:limit]


# --- WS-4 original-title backfill -------------------------------------------

# Never hammer YouTube: a min gap between fetches + a cooldown for videos
# that failed or yielded no language clue. The cooldown is persisted in
# videos.original_fetch_failed_at (survives restarts AND coordinates the
# daemon sweep with the router sync in the same process); the in-memory
# dict is kept as a fast-path cache so a same-process retry never pays a
# SQL read.
_ORIGINAL_MIN_GAP_S = 1.5
_ORIGINAL_FAIL_COOLDOWN_S = 3600.0
_original_last_fetch = 0.0
_original_failed_at: dict[str, float] = {}
_original_throttle_lock = threading.Lock()
# The language the hl-free player response serves on this machine (see
# innertube_original_meta's decision comment). The player title is the
# ORIGINAL title only when it matches the video's original language; for
# other original languages the title is an auto-translation.
_SERVING_LANG = "pt"
_VIDEO_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{11}$")


def _mark_original_failed(video_id: str) -> None:
    now = time.monotonic()
    with _original_throttle_lock:
        _original_failed_at[video_id] = now
        if len(_original_failed_at) > 4096:
            _original_failed_at.pop(next(iter(_original_failed_at)), None)
    # Durable stamp: the cooldown must survive restarts (a permanently
    # failing video is otherwise re-fetched once per app restart forever).
    # Best-effort — a DB hiccup must not crash the backfill sweep.
    try:
        archive_db.execute(
            "UPDATE videos SET original_fetch_failed_at = ? "
            "WHERE platform='youtube' AND video_id=?",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), video_id),
        )
    except Exception:  # noqa: BLE001 — persistence must never break the sweep
        logger.debug("original-failed stamp failed for %s", video_id, exc_info=True)


def _original_failed_recently(video_id: str) -> bool:
    with _original_throttle_lock:
        at = _original_failed_at.get(video_id)
        if at is not None and (time.monotonic() - at) < _ORIGINAL_FAIL_COOLDOWN_S:
            return True  # fast path — stamped in this process
    # Durable check: a cooldown stamped by an earlier process (or an older
    # pass) is honored too. SQL compare, not a dict lookup.
    try:
        row = archive_db.query(
            "SELECT original_fetch_failed_at FROM videos "
            "WHERE platform='youtube' AND video_id=?",
            (video_id,),
        )
    except Exception:  # noqa: BLE001 — read must never break the sweep
        return False
    if not row or not row[0]["original_fetch_failed_at"]:
        return False
    try:
        failed = datetime.fromisoformat(row[0]["original_fetch_failed_at"])
    except (TypeError, ValueError):
        return False
    fresh = (datetime.now(timezone.utc) - failed).total_seconds() < _ORIGINAL_FAIL_COOLDOWN_S
    if fresh:
        # Prime the fast-path cache so a same-process retry skips the SQL.
        with _original_throttle_lock:
            _original_failed_at.setdefault(video_id, time.monotonic())
    return fresh


def _original_throttle_wait() -> None:
    """Block until the min gap since the last fetch has elapsed."""
    with _original_throttle_lock:
        global _original_last_fetch
        now = time.monotonic()
        remaining = _ORIGINAL_MIN_GAP_S - (now - _original_last_fetch)
        _original_last_fetch = now
    if remaining > 0:
        time.sleep(remaining)


def backfill_original_titles(
    channel: str,
    *,
    limit: int = 20,
    should_pause: Optional[Callable[[], bool]] = None,
) -> dict:
    """Fetch original (non-auto-translated) titles for a channel's YouTube rows.

    Wired into the channel sync path AFTER the walk: every sync fills rows
    that still lack videos.original_title (new rows at ingest and legacy
    rows alike), throttled (min gap between fetches, recently-failed videos
    skipped) so the backfill never hammers YouTube.

    Per-video source: innertube_original_meta (hl-free player fetch — see
    its decision comment). original_title/original_language are stored with
    set_original_title; the stored `title` is never touched. original_language
    is the WS-3 channel-detection clue (column contract: videos.original_language).

    ``should_pause`` is consulted BEFORE each network fetch. The scheduler's
    whole-archive sweep passes one so a pass can yield to the owner instead of
    holding a core for an hour (measured 2026-10-28: that sweep was 57 % of the
    API's residual CPU, caught mid-TLS-handshake). A paused report carries
    ``paused: True`` and the next pass resumes; the interactive path (channel
    sync, limit=20) passes nothing and is unchanged.

    Returns a report dict {candidates, fetched, skipped, no_language, paused}."""
    from services.youtube_innertube import innertube_original_meta

    candidates = archive_db.videos_missing_original_title(PLATFORM, channel, limit)
    report = {
        "candidates": len(candidates), "fetched": 0, "skipped": 0,
        "no_language": 0, "paused": False,
    }
    for row in candidates:
        if should_pause is not None and should_pause():
            report["paused"] = True
            break
        video_id = str(row.get("video_id") or "")
        # Only real 11-char YouTube ids reach the network (flat-playlist
        # fakes / synthetic watchdog rows never do).
        if not _VIDEO_ID_RE.fullmatch(video_id) or _original_failed_recently(video_id):
            report["skipped"] += 1
            continue
        _original_throttle_wait()
        try:
            meta = innertube_original_meta(video_id)
        except Exception as exc:
            logger.debug("original-title backfill fetch failed %s: %s", video_id, exc)
            meta = None
        if not meta or not meta.get("title"):
            _mark_original_failed(video_id)
            report["skipped"] += 1
            continue
        lang = meta.get("language")
        if not lang:
            # No language clue (no caption tracks: age-gated/member-only) —
            # the player title may be a translation, so keep original_title
            # empty rather than store a wrong "original". Retried after the
            # cooldown.
            _mark_original_failed(video_id)
            report["no_language"] += 1
            continue
        if lang == _SERVING_LANG:
            original_title = meta["title"]
        elif lang == "en":
            # The walk's default hl is en, so the stored title IS the en
            # original (verified: browse lang=en matches stored EN titles).
            original_title = str(row.get("title") or "")
        else:
            # Neither source serves this language (e.g. de on a pt/en box) —
            # record the language as a clue, leave the title alone.
            original_title = None
        _db_write(
            archive_db.set_original_title, PLATFORM, video_id,
            original_title, lang,
        )
        report["fetched"] += 1
    return report


# --- module-level self-checks (repo convention; offline) ---------------------

assert utc_date("2026-08-01T22:30:00+00:00") == "2026-08-01"
assert utc_date("20260731") == "2026-07-31"
assert utc_date(1785507647) == "2026-07-31"
assert utc_date(None) is None
assert canonical_key("Watchparty do Mundial!", "2026-08-01T22:30:00Z") == \
    "watchparty-do-mundial|2026-08-01"
assert canonical_key("Último dia do Mundial!", "2026-08-01T22:30:00Z") == \
    "ultimo-dia-do-mundial|2026-08-01"
assert canonical_key("  A--B!! C?  ", "2026-01-02T00:00:00+00:00") == "a-b-c|2026-01-02"
assert canonical_key("No date here", None) == "no-date-here"
assert canonical_key("!!!", "2026-01-02T00:00:00+00:00") == "untitled|2026-01-02"

_vtt_sample = (
    "WEBVTT\nKind: captions\nLanguage: pt\n\n"
    "00:00:03.000 --> 00:00:20.470 align:start position:0%\n"
    " \nNão<00:00:03.199><c> sei.</c>\n\n"
    "00:00:20.470 --> 00:00:20.480 align:start position:0%\n \n \n\n"
    "00:00:20.480 --> 00:00:46.830 align:start position:0%\n \nIh.\n"
)
_segs = _parse_vtt(_vtt_sample)
assert len(_segs) == 2, f"filler cues must be dropped, got {len(_segs)}"
assert _segs[0]["start_sec"] == 3.0 and _segs[0]["end_sec"] == 20.47
assert _segs[0]["text"] == "Não sei."
assert _segs[0]["words"] == [{"word": "sei.", "start": 3.199, "end": 20.47}]
assert _segs[1]["text"] == "Ih."

# YouTube ASR speaker-turn markers ("&gt;&gt;" / ">>") must never reach segment
# text: stripped at parse time, whitespace collapsed, marker-only cues dropped.
_vtt_markers = (
    "WEBVTT\nKind: captions\nLanguage: pt\n\n"
    "00:00:00.000 --> 00:00:04.000 align:start position:0%\n"
    " \n&gt;&gt; E aí maranguap.\n\n"
    "00:00:04.000 --> 00:00:08.000 align:start position:0%\n"
    " \nvelho. &gt;&gt; Nossa, &gt;&gt; suporte.\n\n"
    "00:00:08.000 --> 00:00:09.000 align:start position:0%\n"
    " \n&gt;&gt;\n"
)
_segs_m = _parse_vtt(_vtt_markers)
assert len(_segs_m) == 2, f"marker-only cue must be dropped, got {len(_segs_m)}"
assert _segs_m[0]["text"] == "E aí maranguap."
assert _segs_m[1]["text"] == "velho. Nossa, suporte."
_json3_markers = (
    '{"events": [{"tStartMs": 0, "dDurationMs": 4000, "segs": ['
    '{"utf8": "&gt;&gt; "}, {"utf8": "E aí ", "tOffsetMs": 0},'
    '{"utf8": "maranguap", "tOffsetMs": 500}]}]}'
)
_jm = _parse_json3(_json3_markers)
assert _jm[0]["text"] == "E aí maranguap", _jm[0]["text"]
assert _parse_json3(
    '{"events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "&gt;&gt;"}]}]}'
) == [], "a marker-only json3 event must be dropped"
_srv3_markers = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<timedtext format="3"><body>'
    '<p t="0" d="4000">&gt;&gt; oi <s t="200">tudo</s> bem</p>'
    '</body></timedtext>'
)
_sm = _parse_srv3(_srv3_markers)
assert _sm[0]["text"] == "oi tudo bem", _sm[0]["text"]


_lc_sample = (
    '{"replayChatItemAction": {"videoOffsetTimeMsec": "1234", "actions": ['
    '{"addChatItemAction": {"item": {"liveChatTextMessageRenderer": {'
    '"message": {"runs": [{"text": "oi "}, {"text": "titi", "emoji": '
    '{"emojiId": "x1", "shortcuts": [":titi:"]}}]}, '
    '"authorName": {"simpleText": "@fulano"}, "authorExternalChannelId": "UC1", '
    '"timestampUsec": "1785453737783005", '
    '"authorBadges": [{"liveChatAuthorBadgeRenderer": {"tooltip": "Owner"}}]}}}}]}}\n'
)
_rows = _parse_live_chat(_lc_sample)
assert len(_rows) == 1
assert _rows[0]["offset_sec"] == 1.234
assert _rows[0]["username"] == "@fulano"
assert _rows[0]["text"] == "oi titi"
assert _rows[0]["badges"] == ["Owner"]
assert _rows[0]["emotes"] == [{"id": "x1", "text": ":titi:"}]
assert _rows[0]["ts"] == "2026-07-30T23:22:17+00:00"

# No videoOffsetTimeMsec: anchored against the stream start (base_usec)…
_lc_no_frag = (
    '{"replayChatItemAction": {"actions": ['
    '{"addChatItemAction": {"item": {"liveChatTextMessageRenderer": {'
    '"message": {"runs": [{"text": "sem offset"}]}, '
    '"authorName": {"simpleText": "@ancla"}, "timestampUsec": "1785453743783005"'
    '}}}}]}}\n'
)
_rows2 = _parse_live_chat(_lc_no_frag, base_usec=1785453737783005)
assert len(_rows2) == 1, _rows2
assert abs(_rows2[0]["offset_sec"] - 6.0) < 1e-9, _rows2[0]["offset_sec"]
# …and SKIPPED when no anchor exists (an epoch wall-clock is never an offset).
assert _parse_live_chat(_lc_no_frag) == []

# Trust boundary: renderer fields are documented strings but some arrive as
# numbers (authorNameTextColor as a raw packed-ARGB int crashed the whole
# ingest with "'int' object has no attribute 'strip'").
_lc_int_color = (
    '{"replayChatItemAction": {"videoOffsetTimeMsec": "1500", "actions": ['
    '{"addChatItemAction": {"item": {"liveChatTextMessageRenderer": {'
    '"message": {"runs": [{"text": "cor numerica"}]}, '
    '"authorName": {"simpleText": "@numerico"}, '
    '"authorExternalChannelId": "UC2", "timestampUsec": "1785453737783005", '
    '"authorNameTextColor": 3019898879}}}}]}}\n'
)
_rows_int = _parse_live_chat(_lc_int_color)
assert len(_rows_int) == 1, _rows_int
assert _rows_int[0]["offset_sec"] == 1.5
assert _rows_int[0]["username"] == "@numerico"
assert _rows_int[0]["color"] is None, "an int color is not well-formed hex -> NULL"

_json3_sample = (
    '{"events": ['
    '{"tStartMs": 0, "dDurationMs": 211879, "segs": [{"utf8": ""}]},'
    '{"tStartMs": 18800, "dDurationMs": 7160, "segs": ['
    '{"utf8": "Não ", "tOffsetMs": 0},'
    '{"utf8": "somos ", "tOffsetMs": 346},'
    '{"utf8": "estranhos", "tOffsetMs": 692}]},'
    '{"tStartMs": 25960, "dDurationMs": 3000, "segs": [{"utf8": " "}]}'
    ']}'
)
_j3 = _parse_json3(_json3_sample)
assert len(_j3) == 1, f"empty/filler events must be dropped, got {len(_j3)}"
assert _j3[0]["start_sec"] == 18.8 and _j3[0]["end_sec"] == 25.96
assert _j3[0]["text"] == "Não somos estranhos"
assert _j3[0]["words"] == [
    {"word": "Não", "start": 18.8, "end": 19.146},
    {"word": "somos", "start": 19.146, "end": 19.492},
    {"word": "estranhos", "start": 19.492, "end": 25.96},
]
assert _parse_json3("not json") == []
assert _parse_json3("42") == []

_srv3_sample = (
    '<?xml version="1.0" encoding="utf-8" ?>'
    '<timedtext format="3"><body>'
    '<p t="18800" d="7160"><s ac="0">Não </s><s t="346" ac="0">somos </s>'
    '<s t="692" ac="0">estranhos</s></p>'
    '<p t="25960" w="1" a="1">\n</p>'
    '<p t="25960" d="3000">Ih.</p>'
    '</body></timedtext>'
)
_s3 = _parse_srv3(_srv3_sample)
assert len(_s3) == 2, f"empty continuation paragraphs must be dropped, got {len(_s3)}"
assert _s3[0]["start_sec"] == 18.8 and _s3[0]["end_sec"] == 25.96
assert _s3[0]["text"] == "Não somos estranhos"
assert _s3[0]["words"][0] == {"word": "somos", "start": 19.146, "end": 19.492}
assert _s3[1]["text"] == "Ih." and _s3[1]["start_sec"] == 25.96
assert _parse_srv3("<broken") == []
assert _parse_caption("json3", _json3_sample) == _j3
assert _parse_caption("srv3", _srv3_sample) == _s3
assert _parse_caption("vtt", _vtt_sample) == _segs


def resolve_youtube_display_names(limit: int = 20) -> int:
    """Resolve UC channel ids → display names for youtube chat rows.

    YouTube live-chat payloads only carry the @handle; the name viewers see
    is the author channel's display title. One yt-dlp channel extract per
    distinct UC id (bounded by the caller's throttle), resolved names cached
    in messages.display_name so re-runs skip known ids. Bot-walled channels
    (503) stay NULL and are retried on a later run — the USER search filter
    falls back to the @-stripped handle meanwhile.

    Uses the channel-dedicated lock so preview segment yt-dlp can't starve.
    """
    ids = archive_db.youtube_chat_user_ids_without_display_name(limit)
    if not ids:
        return 0
    resolved = 0
    for uid in ids:
        name = None
        try:
            # One token per channel extract — this is the highest-frequency
            # ungoverned YouTube egress in this module (a whole batch of
            # distinct channel ids per run).
            _governor_admit_ytdlp("auto", "yt_dlp_channel_meta")
            with ytdlp_guard.guarded_youtube_dl_channel(
                {"quiet": True, "no_warnings": True, "skip_download": True}
            ) as ydl:
                info = ydl.extract_info(
                    f"https://www.youtube.com/channel/{uid}", download=False
                )
            info = info or {}
            name = info.get("title") or info.get("channel") or info.get("uploader")
        except YtGovernorExhausted as exc:
            # Budget dry: stop the batch instead of paying the bounded wait
            # once per remaining id (this loop would otherwise stall for
            # len(ids) x wait). Unresolved ids stay unresolved and are picked
            # up on a later run — the same contract as a bot-walled channel.
            logger.info("display-name resolve paused at %s: %s", uid, exc)
            break
        except Exception as exc:  # noqa: BLE001 — bot wall / dead channel
            logger.debug("display-name resolve failed for %s: %s", uid, exc)
            continue
        if name:
            try:
                archive_db.set_message_display_name("youtube", uid, str(name))
                resolved += 1
            except Exception as exc:  # noqa: BLE001
                logger.debug("display-name store failed for %s: %s", uid, exc)
    return resolved
