"""YouTube channel listings via yt-dlp flat playlists (no YouTube Data API key)."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from services import ytdlp_guard
from services import http_opener
from services import ytdlp_outcomes

logger = logging.getLogger(__name__)

PlaylistKind = Literal["videos", "shorts", "streams"]

# Flat-extract ceiling for channel tab lists. yt-dlp pages the tab internally
# (~50 entries/page via pageToken); the flat /videos list also mixes streams
# and member-only entries, so the caller's requested count needs headroom
# (playlistend = limit * 3). 1000 flat entries ≈ 20 pages of token paging —
# the bot-wall / request-volume ceiling; deeper requests keep has_more=false
# at this bound instead of looping forever. the filter ratio inside
# the flat list is a heuristic (a stream-heavy channel yields fewer "video"
# rows per entry); the upgrade path is a pageToken-aware extractor or the
# Data API with real pagination.
YOUTUBE_PLAYLIST_CEILING = 1000


# --- adaptive rate governor (this module's YouTube egress seam) -------------
#
# This module is the APP's YouTube channel walk — the thing that decides which
# videos the caption sweep even looks at (routers.archive._deep_enumerate calls
# list_channel_videos_sync; the scheduler drives that every pass). It had zero
# rate_budget references: three guarded_youtube_dl_channel egresses going
# straight at YouTube, unlearned and ungoverned, on the ONE path most likely
# to hit a platform limit, because a channel walk is exactly what a rate-limit
# detector recognises as scraping.
#
# The accounting is NOT a second scheme. This delegates to the yt-dlp seam
# (archive_ytdlp._governor_admit_ytdlp) that already governs the other YouTube
# egress, so both YouTube pools draw on the same learned ceiling with the same
# AUTO/USER split, the same MAX_AUTO_WAIT_S bound, and the same
# YtGovernorExhausted refusal. One implementation, one bound, one exception.
#
# ENTRY POINT, NOT PER INNER REQUEST — for the reason documented in
# archive_ytdlp.py:47-67: extract_info fans out internally and is not
# observable from here, so the token is drawn ONCE per egress operation, before
# the `with ytdlp_guard.guarded_youtube_dl_channel(...)` block. Pacing inside a request
# would be wrong: a profile race holds a wall of 2.5s, and a sleep inside it
# blows that race (see youtube_innertube.py:47-60).
#
# NOT archive_ytdlp.list_channel_videos. That is a SEPARATE, independently
# implemented channel walk (its own opts, its own extract) whose only caller in
# this repo is the operator script scripts/archive-ingest-yt.py; this module
# never imports it. The two are disjoint call graphs, so gating both is two
# tokens for two real egresses, not a double charge of one.
#
# The wait bound is deliberately NOT redefined here: it is
# archive_ytdlp._YTDLP_GOVERNOR_MAX_WAIT_S, read by the seam we delegate to.
# Two constants would be two numbers to keep in step.


def _governor_admit_channel_walk(
    source: str = "user", kind: str = "yt_channel_list", *, interactive: bool = False,
) -> None:
    """Admit ONE channel-walk egress against the learned YouTube budget.

    Thin, deliberate delegation to the yt-dlp seam: it owns the bounded
    three-way wait (min(_YTDLP_GOVERNOR_MAX_WAIT_S, MAX_AUTO_WAIT_S,
    max(0.0, decision.wait_s)), so 1e12 / inf / nan / negative all collapse to
    one bounded sleep) and it owns the YtGovernorExhausted refusal. Duplicating
    that arithmetic here is how two accounting schemes drift apart.

    Raises YtGovernorExhausted when the budget is spent. A USER/interactive
    caller never sleeps — it fails fast, which matters more than usual here:
    every app-facing call site is already wrapped in a 25-30s HTTP timeout
    (deps.YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC), so a 30s pacing sleep would blow
    the timeout and surface as a useless "timed out" instead of an honest
    "rate limit, try again".
    """
    try:
        from services.archive_ytdlp import _governor_admit_ytdlp
    except Exception:  # noqa: BLE001 — governor unavailable is never a failure
        logger.debug("yt-dlp governor seam unavailable — channel walk ungated", exc_info=True)
        return
    _governor_admit_ytdlp(source, kind, interactive=interactive)


class _NeverRefused(Exception):
    """Stand-in when the governor module is absent: never raised, so the
    refusal catch sites below stay valid without an import guard at each one."""


def _governor_refusal() -> type[BaseException]:
    """The governor's refusal class — YtGovernorExhausted, or a type nothing
    raises when the governor module is unavailable."""
    try:
        from services.archive_ytdlp import YtGovernorExhausted
        return YtGovernorExhausted
    except Exception:  # noqa: BLE001 — ungated path, nothing to catch
        return _NeverRefused


def channel_playlist_url(channel_ref: str, kind: PlaylistKind = "videos") -> str:
    """Build channel tab URL from handle, @handle, channel id, or full URL."""
    ref = (channel_ref or "").strip()
    if not ref:
        raise ValueError("YouTube channel is required")
    suffix = {"videos": "/videos", "shorts": "/shorts", "streams": "/streams"}[kind]
    if ref.startswith("http://") or ref.startswith("https://"):
        base = ref.rstrip("/")
        for tail in ("/videos", "/shorts", "/streams", "/featured", "/playlists"):
            if base.endswith(tail):
                base = base[: -len(tail)]
                break
    elif ref.startswith("@"):
        base = f"https://www.youtube.com/{ref}"
    elif ref.startswith("UC") and len(ref) >= 10:
        base = f"https://www.youtube.com/channel/{ref}"
    else:
        base = f"https://www.youtube.com/@{ref}"
    return f"{base}{suffix}"

# Handles the app knows by a different spelling than the one YouTube answers
# to. MEASURED 2026-11-23: the archive lives on @CellbitLives while owner
# input is `cellbitlives`; both URLs resolve, but treating them as different
# channels fetches the same tab twice and splits its cached rows across two
# index keys. One canonical ref drives URL, cache and index lookups.
_CANONICAL_HANDLES = {"cellbitlives": "CellbitLives"}


def canonical_channel_handle(channel_ref: str) -> str:
    """Canonical spelling of a handle used for fetch, cache and index keys.

    Unknown refs pass through unchanged — this is a small, explicit alias
    table, not a guess that could rename somebody else's channel.
    """
    ref = (channel_ref or "").strip()
    if not ref:
        return ""
    if "://" in ref or ref.startswith("/"):
        from urllib.parse import urlsplit

        path = urlsplit(ref if "://" in ref else f"https://youtube.com{ref}").path
        parts = [p for p in path.split("/") if p]
        # `@handle/videos` — the tab suffix is not the channel. Pick the
        # handle segment first, then the last non-tab path segment.
        ref = next(
            (p for p in parts if p.startswith("@")),
            next((p for p in reversed(parts) if p.lower() not in {
                "videos", "shorts", "streams", "featured", "playlists", "search",
            }), ref),
        )
    canonical = _CANONICAL_HANDLES.get(ref.lstrip("@").lower())
    return canonical or ref



# --- learned per-channel yt-dlp conditions ----------------------------------
#
# Thin seam over archive_db's durable youtube_channel_outcomes table. The
# vocabulary and the permanence decision live in services.ytdlp_outcomes; the
# persistence lives in archive_db; this is only the walk's use of both.
#
# Every function here is BEST-EFFORT. A learning table that raises inside the
# walk's hot path would be a new failure mode for the thing it is meant to
# improve, so a DB error degrades to "no memory" (behave exactly as before).


def _channel_outcome_parked(channel_ref: str, tab: str) -> Optional[dict]:
    """The learned permanent condition for (channel, tab), or None.

    None is the honest "we have no memory" answer -- NOT "this channel has no
    videos". A caller that conflates the two is exactly how an empty listing
    gets cached and the caption sweep concludes a live channel is empty, so
    the skip below returns an empty listing that is explicitly marked as
    un-saturated, never as a verified-empty channel.
    """
    try:
        from services import archive_db

        return archive_db.channel_outcome_parked(channel_ref, tab)
    except Exception:
        logger.debug("channel outcome lookup failed for %s/%s", channel_ref, tab, exc_info=True)
        return None


def _learn_channel_outcome_from_exc(channel_ref: str, tab: str, exc: BaseException) -> Optional[str]:
    """Record a PERMANENT, channel-attributable outcome. Returns the code.

    Two guards, both load-bearing:

      * only PERMANENT_CODES are learned. A bot wall is IP state, not a
        verdict about this channel (the distinction dc01ea3 had to make for
        the age gate), and "Offline" resolves on its own -- parking either
        would hide a channel that recovers.
      * the message must actually NAME this channel (yt-dlp renders these as
        "[youtube:tab] @handle/tab: ..."). Without that check a failure
        unrelated to the channel would be attributed to it, and the skip path
        would act on a verdict nobody made.
    """
    try:
        from services import archive_db

        text = f"{type(exc).__name__}: {exc}"
        code = ytdlp_outcomes.classify(text)
        if not ytdlp_outcomes.is_permanent(code):
            return None
        if ytdlp_outcomes.channel_from_message(text) is None:
            return None
        archive_db.learn_channel_outcome(channel_ref, tab, code)
        logger.info(
            "youtube channel %s tab %s learned a permanent condition (%s) — "
            "future cycles skip it; releasable via release_channel_outcome",
            channel_ref, tab, code,
        )
        return code
    except Exception:
        logger.debug("channel outcome learn failed for %s/%s", channel_ref, tab, exc_info=True)
        return None


def release_learned_channel_outcome(channel_ref: str, tab: str | None = None) -> int:
    """Release learned (channel, tab) conditions. All tabs when tab is None.

    The escape hatch that makes the park safe to have: a channel can gain a
    /streams tab later, and a park that could not be released would hide live
    content forever. Durable, so it works across a restart for a park written
    before it.
    """
    try:
        from services import archive_db

        return archive_db.release_channel_outcome(channel_ref, tab)
    except Exception:
        logger.debug("channel outcome release failed for %s", channel_ref, exc_info=True)
        return 0


def _empty_listing(
    playlist: str,
    return_has_more: bool,
    return_crawl_saturation: bool,
) -> Any:
    """The listing shape a remembered skip returns.

    Deliberately reports crawl_saturated=True: the walk made NO request, so
    coverage is UNKNOWN, and a caller that consumed this as a verified-empty
    channel would cache "this channel has no streams" off a value we never
    measured. has_more is False because there is nothing more to page to.
    """
    if return_crawl_saturation:
        return [], False, True
    if return_has_more:
        return [], False
    return []


def _content_kind_for_playlist(kind: PlaylistKind) -> str:
    if kind == "shorts":
        return "short"
    if kind == "streams":
        return "stream"
    return "video"


def _created_at_from_entry(e: dict) -> Optional[str]:
    upload_date = e.get("upload_date")
    if upload_date and len(str(upload_date)) == 8:
        try:
            return datetime.strptime(
                str(upload_date), "%Y%m%d",
            ).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            logger.debug("youtube_service: swallowed in a best-effort path", exc_info=True)
    for key in ("timestamp", "release_timestamp"):
        ts = e.get(key)
        if ts is None:
            continue
        try:
            return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            continue
    return None


def _parse_video_ts(value: Optional[str]) -> int:
    """Parse ISO date string to epoch milliseconds. Returns 0 if invalid."""
    if not value:
        return 0
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


def _duration_string_from_sec(sec: int) -> str:
    m, s = divmod(max(0, int(sec)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# yt-dlp's parse_count knows k/K/m/M/b/B suffixes and dot decimals, but not
# pt/es suffixes ("mil", "milhão", "bi") nor comma decimals. With the app's
# lang=pt translated tab fields ("8,7 mil visualizações") it emits 87 for an
# 8.7k-view short (comma stripped, "mil" treated as x1). parse_abbreviated_
# view_count repairs exactly those forms; anything else falls back to yt-dlp.
_LOCALE_COUNT_RE = re.compile(
    r"(?P<num>\d+(?:[.,]\d+)?)\s*"
    r"(?P<unit>milh[oõ]es|milh[ãa]o|bilh[oõ]es|bilh[ãa]o|mil|mi|bi|k|m|b)?"
    r"(?=\s|$)",
    re.IGNORECASE,
)
_LOCALE_COUNT_UNITS = {
    "k": 1_000,
    "m": 1_000_000,
    "b": 1_000_000_000,
    "mil": 1_000,
    "mi": 1_000_000,
    "milhão": 1_000_000, "milhao": 1_000_000,
    "milhões": 1_000_000, "milhoes": 1_000_000,
    "bi": 1_000_000_000,
    "bilhão": 1_000_000_000, "bilhao": 1_000_000_000,
    "bilhões": 1_000_000_000, "bilhoes": 1_000_000_000,
}


def parse_abbreviated_view_count(text: Optional[str]) -> Optional[int]:
    """Parse abbreviated/locale view-count text into the TRUE integer count.

    Handles '8.7K', '8,7 mil', '19 mil', '1,2 mi', '1,2 bilhão', '8.700' and
    plain ints; returns None when no recognizable count is present (callers
    then fall back to yt-dlp's own parser).
    """
    if not text:
        return None
    m = _LOCALE_COUNT_RE.search(str(text).strip())
    if not m:
        return None
    num_str, unit = m.group("num"), (m.group("unit") or "").lower()
    if "," in num_str and "." in num_str:
        # pt/es: dot is thousands, comma is the decimal separator ("8.700,5")
        num = float(num_str.replace(".", "").replace(",", "."))
    elif "," in num_str:
        tail = num_str.split(",", 1)[1]
        if len(tail) == 3:
            num = float(num_str.replace(",", ""))  # en-style thousands "8,700"
        else:
            num = float(num_str.replace(",", "."))  # pt/es decimal "8,7"
    elif "." in num_str and not unit:
        groups = num_str.split(".")
        if 1 <= len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:]):
            num = float(num_str.replace(".", ""))  # pt thousands "8.700"
        else:
            return None  # ambiguous — let yt-dlp's parser decide
    else:
        num = float(num_str)
    return int(round(num * _LOCALE_COUNT_UNITS.get(unit, 1)))


_LOCALIZED_PARSE_INSTALLED = False


def _install_localized_count_parser() -> None:
    """Teach yt-dlp's count parser pt/es suffixes + comma decimals.

    The app requests lang=pt translated tab fields (youtube_session), so flat
    tab entries carry strings like "8,7 mil visualizações"; yt-dlp's
    parse_count misparses them (87 for 8.7k). Patch both the canonical
    yt_dlp.utils.parse_count and the copy imported into the youtube extractor
    module (yt_dlp.extractor.youtube._base). Idempotent per process.
    """
    global _LOCALIZED_PARSE_INSTALLED
    if _LOCALIZED_PARSE_INSTALLED:
        return
    try:
        import yt_dlp.utils as _utils

        _orig = _utils.parse_count
        if getattr(_orig, "_vodrip_localized", False):
            _LOCALIZED_PARSE_INSTALLED = True
            return

        def _parse_count_localized(text):
            parsed = parse_abbreviated_view_count(text)
            return parsed if parsed is not None else _orig(text)

        _parse_count_localized._vodrip_localized = True  # type: ignore[attr-defined]
        _utils.parse_count = _parse_count_localized
        try:
            from yt_dlp.extractor.youtube import _base as _yt_base

            _yt_base.parse_count = _parse_count_localized
        except Exception:  # noqa: BLE001 — module layout drift must not break listings
            logger.debug("youtube_service: swallowed in a best-effort path", exc_info=True)
    except Exception as exc:  # noqa: BLE001 — parser install is best-effort
        logger.debug("localized count parser install failed: %s", exc)
    _LOCALIZED_PARSE_INSTALLED = True


# RSS-shorts freshness: the /shorts tab (yt-dlp) can lag new uploads by hours
# or days, so the channel's atom RSS feed (authoritative newest-first uploads)
# is unioned into shorts listings. Candidates missing from the tab are probed
# (one flat extract each) to classify short vs stream vs video; probes are
# bounded per listing and cached module-wide across listings.
_RSS_SHORT_PROBE_BUDGET = 4
_RSS_SHORT_PROBE_CACHE: dict[str, Optional[dict[str, Any]]] = {}


def _make_rss_probe():
    """Return probe(vid) -> metadata dict | None for RSS-only shorts candidates.

    Probes run one FULL single-video extract: the flat-tab path's
    player_client override (ios/mweb/web) plus extract_flat breaks single-
    video metadata ("Requested format is not available"), so the probe builds
    its own opts with the default client set (same as archive_ytdlp).
    Results are cached module-wide across listings.

    The probe is USER scope by construction and does not take a source
    parameter: it only runs for an `enrich=True` /playlist=shorts listing, and
    the one background enumerator (routers.archive._deep_enumerate — the
    caption sweep) passes enrich=False, so no background caller ever reaches a
    probe. Failing fast is also the safe polarity here: the probe is a
    best-effort freshness add-on bounded to _RSS_SHORT_PROBE_BUDGET, never
    worth making a user or a scheduler wait behind the pool.
    """

    def _probe_by_page(vid: str) -> Optional[dict[str, Any]]:
        """Classify a candidate by ONE page GET instead of a full extract.

        A `/shorts/<id>` URL that still serves the shorts page IS a short; a
        long-form video 302s to `/watch?v=<id>`. Measured 2026-11-12 on this
        box: 322 ms / 298 ms / 585 ms per candidate, against **39.6 s** for
        the four `yt-dlp` single-video extracts this replaced
        (`list_channel_videos_sync('titiltei', 50, playlist='shorts',
        enrich=True)` 39 996 ms vs 4 375 ms with enrich off). That cost sat
        INSIDE the interactive clips request, overran the 30 s
        YOUTUBE_CHANNEL_FETCH_TIMEOUT_SEC, and the whole clips payload came
        back empty — the channel panel spinner the owner reported.

        The page does not expose `lengthSeconds` for shorts, so duration stays
        None: the union row carries the RSS date/views and the clips listing
        never filters YouTube by duration (see utils.looks_like_clip_entry,
        which skips the 60 s rule for platform YouTube). Member-only state is
        likewise unknown here and is left None rather than guessed.
        """
        from services._version import USER_AGENT
        import urllib.request

        req = urllib.request.Request(
            f"https://www.youtube.com/shorts/{vid}",
            headers={"User-Agent": USER_AGENT},
        )
        resp = http_opener.open_url(req, timeout=12)
        try:
            is_short = "/shorts/" in (resp.geturl() or "")
        finally:
            resp.close()
        return {"content_kind": "short" if is_short else "video",
                "duration": None, "availability": None}

    def probe(vid: str) -> Optional[dict[str, Any]]:
        if vid in _RSS_SHORT_PROBE_CACHE:
            return _RSS_SHORT_PROBE_CACHE[vid]
        meta: Optional[dict[str, Any]] = None
        try:
            meta = _probe_by_page(vid)
        except Exception as exc:  # noqa: BLE001 — probe is best-effort
            logger.debug("youtube rss-short probe %s failed: %s", vid, exc)
        _RSS_SHORT_PROBE_CACHE[vid] = meta
        if len(_RSS_SHORT_PROBE_CACHE) > 2000:
            _RSS_SHORT_PROBE_CACHE.clear()
        return meta

    return probe


def _union_rss_shorts(
    rows: list[dict[str, Any]],
    channel_id: Optional[str],
    probe,
    *,
    budget: int = _RSS_SHORT_PROBE_BUDGET,
) -> list[dict[str, Any]]:
    """Merge brand-new shorts from the channel RSS feed into a shorts listing.

    Returns the input rows plus any RSS-only entries the probe classifies as
    shorts (dedup by video id; streams/VODs and member-only entries excluded).
    The caller sorts and applies :limit afterwards, so union rows participate
    in the normal date ordering.

    A governor refusal from the probe STOPS the union instead of being retried
    per candidate: the budget is a platform-wide pool, so every remaining
    candidate would refuse too, and paying the bounded wait once per candidate
    turns a 4-deep probe budget into a 4x stall. Freshness is best-effort by
    construction — the tab rows we already have are kept, and the next listing
    re-probes.
    """
    if not channel_id or not rows:
        return rows
    rss = _fetch_youtube_rss_rows(channel_id)
    if not rss:
        return rows
    have = {r.get("id") for r in rows if r.get("id")}
    merged = list(rows)
    probed = 0
    refusal = _governor_refusal()
    for r in rss:
        vid = r.get("id")
        if not vid or vid in have:
            continue
        if probed >= budget:
            break
        probed += 1
        try:
            meta = probe(vid) if probe else None
        except refusal as exc:
            logger.info("rss-short union stopped by the rate governor: %s", exc)
            break
        if not meta or meta.get("content_kind") != "short":
            continue
        if meta.get("availability") == "subscriber_only":
            continue  # keep member-only filtering at the union boundary too
        duration_sec = meta.get("duration")
        merged.append({
            "_list_order": len(merged) + 1,
            "id": vid,
            "platform": "YouTube",
            "title": r.get("title") or "Untitled",
            "duration": duration_sec,
            "duration_string": _duration_string_from_sec(duration_sec) if duration_sec else None,
            "created_at": r.get("created_at"),
            "views": r.get("views"),  # RSS statistics views: exact ints
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
            "url": f"https://www.youtube.com/shorts/{vid}",
            "channel": channel_id,
            "content_kind": "short",
            "availability": None,
        })
        have.add(vid)
    return merged










def _fetch_youtube_rss_rows(
    channel_id: str,
    content_kind: Optional[str] = "vod",
) -> list[dict[str, Any]]:
    """Fetch the channel's public RSS feed and return rows with reliable dates.

    The RSS feed (feeds/videos.xml?channel_id=) returns the channel's TRUE
    most-recent-first uploads with publish dates, view counts and NO auth/POT
    dependency. Returns [] on any failure (best-effort, never blocks the listing).
    """
    try:
        import re as _re
        import urllib.request
        import xml.etree.ElementTree as ET

        def _norm_title(t: str) -> str:
            return _re.sub(r"[^a-z0-9]", "", (t or "").lower())

        from services._version import USER_AGENT

        req = urllib.request.Request(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
            headers={"User-Agent": USER_AGENT},
        )
        raw = http_opener.open_url(req, timeout=15).read().decode("utf-8", "replace")
        ns = {
            "a": "http://www.w3.org/2005/Atom",
            # YouTube's RSS feed declares xmlns:yt="http://www.youtube.com/xml/schemas/2015"
            "yt": "http://www.youtube.com/xml/schemas/2015",
            "media": "http://search.yahoo.com/mrss/",
        }
        root = ET.fromstring(raw)
        rows: list[dict[str, Any]] = []
        for e in root.findall("a:entry", ns):
            vid_el = e.find("yt:videoId", ns)
            pub_el = e.find("a:published", ns)
            title_el = e.find("a:title", ns)
            if vid_el is None or not vid_el.text or pub_el is None or not pub_el.text:
                continue
            created_at = pub_el.text
            try:
                dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                created_at = dt.astimezone(timezone.utc).isoformat()
            except (ValueError, TypeError):
                logger.debug("youtube_service: swallowed in a best-effort path", exc_info=True)
            # RSS exposes a reliable view count (no auth needed).
            views = None
            stat = e.find("media:group/media:community/media:statistics", ns)
            if stat is not None:
                vc = stat.get("views")
                if vc:
                    try:
                        views = int(vc)
                    except (TypeError, ValueError):
                        logger.debug("youtube_service: swallowed in a best-effort path", exc_info=True)
            rows.append({
                "id": vid_el.text,
                "platform": "YouTube",
                "title": (title_el.text if title_el is not None else "Untitled") or "Untitled",
                "duration": None,
                "duration_string": None,
                "created_at": created_at,
                "views": views,
                "thumbnail_url": f"https://i.ytimg.com/vi/{vid_el.text}/mqdefault.jpg",
                "url": f"https://www.youtube.com/watch?v={vid_el.text}",
                "channel": channel_id,
                "content_kind": content_kind,
            })
        return rows
    except Exception as exc:  # RSS is best-effort
        logger.debug("youtube rss fetch failed: %s", exc)
        return []


def _channel_handle(raw: Any) -> str:
    """Normalise a channel reference to a comparable handle.

    yt-dlp speaks about one channel in three shapes and they must compare
    equal: the tab says `uploader_id='@TiTiltei'`, entries carry
    `channel_url='https://www.youtube.com/@TiTiltei'`, and callers pass
    `'https://www.youtube.com/@titiltei'`. Lowercase, drop a leading '@', and
    take the last path segment of a URL.
    """
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if "://" in s or s.startswith("/"):
        s = s.rstrip("/").rsplit("/", 1)[-1]
    return s.lstrip("@")


def tab_channel_handle(info: dict[str, Any] | None) -> str:
    """The handle a channel-tab response itself claims to belong to."""
    if not isinstance(info, dict):
        return ""
    for key in ("uploader_id", "channel_url", "uploader_url", "channel"):
        h = _channel_handle(info.get(key))
        if h:
            return h
    return ""


def entry_channel_handle(entry: dict[str, Any]) -> str:
    """The handle a listing ENTRY claims to belong to ('' when it says nothing).

    MEASURED 2026-11-20 on a flat `/streams` extract: entries carry NO
    `channel`, `uploader` or `channel_id` - only `channel_url`/`uploader_url`.
    """
    for key in ("channel_url", "uploader_url", "uploader_id", "channel", "uploader"):
        h = _channel_handle(entry.get(key))
        if h:
            return h
    return ""


def drop_foreign_entries(
    entries: list[dict[str, Any]], tab_handle: str
) -> tuple[list[dict[str, Any]], int]:
    """Remove entries whose own channel is not the tab's channel.

    THE LEAK THIS CLOSES (owner report 2026-11-20: "o youtube ta mostrando
    video vazado de outros lugares ... 'raul sena investidor' num podcast, no
    canal do titiltei"): the panel stamped the REQUESTED channel on every item
    its tab fetch returned, so anything a bad upstream response put in the
    listing became a titiltei VOD forever (the index is upsert-only). Rows
    created 2026-11-11 17:34-19:44 still carried Flow / Ticaracaticast /
    Golden Joystick titles under `channel='titiltei'`.

    An entry that names no channel is KEPT: absence of identity is not
    evidence of foreignness, and dropping those would empty a listing whose
    extractor stopped reporting `channel_url`.
    """
    if not tab_handle:
        return entries, 0
    kept: list[dict[str, Any]] = []
    dropped = 0
    for e in entries:
        if not isinstance(e, dict):
            continue
        own = entry_channel_handle(e)
        if own and own != tab_handle:
            dropped += 1
            continue
        kept.append(e)
    return kept, dropped


def _classify_youtube_video(
    *,
    vid: str,
    title: str,
    url: str,
    duration: Optional[int],
    live_status: Optional[str],
    playlist_source: str,
) -> str:
    """Classify YouTube video using multiple signals.

    Priority:
    1. URL pattern: /shorts/ in URL -> short
    2. Live status: live/completed -> stream
    3. Duration: < 60s -> short
    4. Playlist source as fallback
    """
    # 1. URL pattern (strongest signal for shorts)
    if "/shorts/" in url:
        return "short"
    
    # 2. Live status (strongest signal for streams)
    if live_status in ("live", "is_live", "is_upcoming", "was_live", "post_live"):
        return "stream"
    
    # 3. Duration-based classification
    if duration is not None:
        if duration < 60:
            return "short"  # Under 60s = short
        # NOTE: > 1 hour is NOT a stream signal — long VODs (2-8h recorded streams)
        # stay "vod". live_status is the correct stream indicator.
    
    # 4. Playlist source as final fallback
    if playlist_source == "shorts":
        return "short"
    if playlist_source == "streams":
        return "stream"
    return "video"


def merge_youtube_playlists(vods: list[dict[str, Any]], streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge /videos and /streams tab fetches for one channel.

    A stream entry wins over the same video's /videos row: the /videos flat
    playlist drops live_status (NA everywhere), so a recorded broadcast that
    shows up in both tabs would otherwise classify as kind 'vod' instead of
    'stream'.

    ONE implementation, deliberately: this lived in `routers/channels.py` while
    the warm plan merged the same two tabs inline (seeded with /streams), and
    the two disagreed about row ORDER, so the plan warmed rows the grid never
    shows (measured 2026-11-10 on `gaveta`: 0 of 8 ids shared).
    """
    by_id: dict[str, dict[str, Any]] = {str(v.get("id") or ""): v for v in streams}
    for v in vods:
        by_id.setdefault(str(v.get("id") or ""), v)
    return list(by_id.values())


def rank_youtube_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The channel grid's row order: dated first, newest first, undated last.

    The key is copied from `routers/channels.py::channel_videos` (`_sort_key`:
    `-timestamp` when the row is dated, `0.0` when it is not, then the platform
    name), so a caller that ranks with this function ranks the way the person
    clicking sees, including which side of a tie an undated row falls on. The
    warm plan needs it because the flat tab returns no upload date and a
    date-less list ranked by tab position puts a channel's old broadcasts above
    its new uploads.
    """
    from utils import parse_video_date

    def _key(v: dict[str, Any]) -> tuple:
        dt = parse_video_date(v.get("created_at"))
        return (-dt.timestamp() if dt else 0.0, v.get("platform") or "")

    return sorted(rows, key=_key)


def _enrich_with_rss_dates(rows: list[dict[str, Any]], channel_id: Optional[str]) -> None:
    """Fill missing created_at and views from the public RSS feed."""
    if not channel_id or not rows:
        return
    rss = _fetch_youtube_rss_rows(channel_id)
    if not rss:
        return
    rss_by_id: dict[str, dict[str, Any]] = {r["id"]: r for r in rss if r.get("id")}
    for row in rows:
        r = rss_by_id.get(row.get("id") or "")
        if r:
            if not row.get("created_at") and r.get("created_at"):
                row["created_at"] = r["created_at"]
            if row.get("views") is None and r.get("views") is not None:
                row["views"] = r["views"]
            elif (
                row.get("views") is not None
                and r.get("views") is not None
                and abs(int(r["views"]) - int(row["views"])) > 3 * max(int(row["views"]), 1)
            ):
                # RSS counts are exact; a flat-tab value >3x off is a broken
                # localized parse — never ship a count off by ~10/100/1000.
                row["views"] = r["views"]


def list_channel_videos_sync(
    channel_ref: str,
    limit: int = 50,
    *,
    start: int = 0,
    playlist: PlaylistKind = "videos",
    enrich: bool = True,
    return_has_more: bool = False,
    return_crawl_saturation: bool = False,
    source: str = "user",
) -> list[dict[str, Any]]:
    """Channel tab listing (flat extract, sorted newest-first, <=limit rows).

    start: window offset into the tab's newest-first ordering. When >0 the
    extract asks yt-dlp for playlist_items [start+1, start+playlistend], so
    a caller can page past the first _DEEP_TAB_LIMIT (1000) rows a window
    asks for. Default 0 preserves the exact previous behavior (no
    playlist_items overrides the tab's natural first window).

    return_has_more: when True, return (rows, has_more) — has_more is True
    when the flat extract hit its playlistend bound (the tab likely has more
    entries beyond it), False when the tab was exhausted before the bound.

    return_crawl_saturation (requires return_has_more): return
    (rows, has_more, crawl_saturated) — the RAW saturation signal, free of
    the show-more servability guard: True when the crawl touched its
    playlistend bound at ANY requested depth, or when the tab extract failed
    outright (coverage then unknown). Consumers that must not claim complete
    coverage (deep transcript sweep) need this, not has_more.

    source: AUTO/USER scope for the rate governor (see the seam above). It
    DEFAULTS TO "user" on purpose, so the fail-safe polarity is right without
    every caller opting in: the app-facing HTTP endpoints (routers/channels.py,
    instant_preview) are interactive and already sit behind a 25-30s timeout,
    so they must fail fast on a dry pool rather than pace behind background
    work. Background work that CAN wait opts in explicitly with
    source="auto" — the caption sweep (routers.archive._deep_enumerate) and the
    scheduler pass that drives it. Raises YtGovernorExhausted when refused.
    """
    import yt_dlp

    from services.youtube_session import (
        resolve_ytdlp_cookiefile,
        youtube_session_from_settings,
        ytdlp_extractor_args,
    )

    _install_localized_count_parser()
    session = youtube_session_from_settings()
    try:
        from deps import settings_mgr
        auto_auth = getattr(settings_mgr.get(), "youtube_auto_auth", True)
    except Exception:
        auto_auth = True
    ext_args = ytdlp_extractor_args(session, auto_auth=auto_auth)

    playlistend = max(1, min(int(limit) * 3, YOUTUBE_PLAYLIST_CEILING))
    base_opts: dict[str, Any] = {
        "playlistend": playlistend,
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
        "socket_timeout": 12,
        "extractor_args": {
            "youtube": {
                **ext_args["youtube"],
                "player_client": ["ios", "mweb", "web"],
            },
            **{k: v for k, v in ext_args.items() if k != "youtube"},
        },
    }
    from services.youtube_session import apply_ytdlp_cookie_opts

    apply_ytdlp_cookie_opts(base_opts, session, auto_auth=auto_auth)

    # Windowed pagination: a start>0 ask selects playlist_items
    # [start+1, start+playlistend] inside the SAME playlistend cap (per-
    # window bound), so a caller can page past the first ceiling-deep
    # window. Omitting it for start==0 keeps the previous behavior exact.
    if int(start) > 0:
        base_opts["playlist_items"] = f"{int(start) + 1}-{int(start) + playlistend}"

    all_videos: dict[str, dict[str, Any]] = {}
    channel_id: Optional[str] = None
    list_order = 0

    # Fetch ONLY the requested tab — the router always passes an explicit
    # playlist kind, and 3 sequential extracts (~8s each) triple both latency
    # and YouTube request volume (bot-wall risk). a was_live entry
    # that YouTube lists only under /videos (not /streams) no longer appears in
    # the streams response; upgrade path = fetch both tabs when playlist=streams.
    pl = playlist if playlist in ("videos", "shorts", "streams") else "videos"
    pl_url = channel_playlist_url(channel_ref, pl)
    fetch_failed = False

    # LEARNED SKIP (before the governor, on purpose). A channel with no
    # /streams tab — or one that 404s — answers identically every cycle. The
    # live error ring carried 144 "does not have a streams tab" + 54 channel
    # 404s, retried every ~12 min since 2026-09-04, each costing a governor
    # token, a yt-dlp spawn and ~8s to re-learn nothing.
    #
    # The check sits ABOVE the token draw, not below it: a remembered skip
    # makes no request, so charging it a rate-governor token would tax the
    # budget for work never done, and it would make the token count lie about
    # real egress. The learned state is durable (archive_db's
    # youtube_channel_outcomes) and RELEASABLE, because a channel can gain a
    # streams tab later — see archive_db.release_channel_outcome.
    #
    # Only PERMANENT_CODES are learned or skipped. A bot wall or a live
    # "Offline" is transient and would hide a channel that recovers, so those
    # stay out of this table by construction (ytdlp_outcomes.PERMANENT_CODES).
    if _channel_outcome_parked(channel_ref, pl):
        return _empty_listing(playlist, return_has_more, return_crawl_saturation)

    # Governor entry point: one token per channel-tab walk. extract_flat makes
    # this ONE listing request, not one per entry, and the inner pageToken
    # fan-out is not observable from here — so the token is drawn here, once,
    # at the operation's entry point.
    #
    # OUTSIDE the try on purpose. The handler below is a best-effort
    # "the tab failed, carry on" that turns into an empty listing with
    # fetch_failed=True; a governor refusal is not a tab failure, and
    # swallowing it would return a plausible-looking empty channel, cache it,
    # and let the caption sweep conclude the channel has no videos. It must
    # propagate to the caller, which reports it as a rate limit.
    _governor_admit_channel_walk(source, "yt_channel_list")
    try:
        with ytdlp_guard.guarded_youtube_dl_channel(base_opts) as ydl:
            info = ydl.extract_info(pl_url, download=False)
        channel_id = (info or {}).get("channel_id") or (info or {}).get("uploader_id")
    except Exception as exc:
        logger.debug("youtube playlist %s failed: %s", pl, exc)
        info = None
        fetch_failed = True
        # Learn only what is permanent AND channel-attributable. A bot wall
        # names no channel (it is IP state) and a live state is transient, so
        # neither can be parked on this channel without inventing a verdict
        # about a video instead.
        _learn_channel_outcome_from_exc(channel_ref, pl, exc)

    entries = (info or {}).get("entries") or []
    # Identity boundary: a tab fetch may return rows that belong to ANOTHER
    # channel (measured 2026-11-20: Flow / Ticaracaticast / Golden Joystick
    # entries landed under titiltei and were served for nine days). The tab's
    # own handle is the reference; entries that name a different channel are
    # dropped here, before anything can stamp the requested channel on them.
    _tab_handle = tab_channel_handle(info)
    # The tab extract already carries the channel's own avatar thumbnails;
    # store them only under the identity the payload itself claims.
    avatar = next(
        (
            thumb["url"]
            for thumb in (info or {}).get("thumbnails") or []
            if isinstance(thumb, dict)
            and thumb.get("url")
            and (
                thumb.get("id") == "avatar_uncropped"
                or (
                    thumb.get("preference", 0) not in (-10, -5)
                    and isinstance(thumb.get("width"), int)
                    and 0 < thumb["width"] == thumb.get("height")
                )
            )
        ),
        None,
    )
    if avatar and _tab_handle:
        from services import archive_db

        archive_db.upsert_channel_avatar("youtube", _tab_handle, avatar)
        if _tab_handle and _tab_handle == _channel_handle(channel_ref):
            archive_db.upsert_channel_avatar("youtube", channel_ref, avatar)
    entries, _dropped = drop_foreign_entries(entries, _tab_handle)
    if _dropped:
        logger.warning(
            "youtube playlist %s for %s dropped %d foreign entr%s (tab handle %r)",
            pl,
            channel_ref,
            _dropped,
            "y" if _dropped == 1 else "ies",
            _tab_handle,
        )
    for e in entries:
        if not e:
            continue
        vid = (e.get("id") or "").strip()
        if not vid or vid in all_videos:
            continue

        if pl == "shorts":
            webpage = f"https://www.youtube.com/shorts/{vid}"
        else:
            webpage = e.get("url") or f"https://www.youtube.com/watch?v={vid}"
        if not str(webpage).startswith("http"):
            webpage = f"https://www.youtube.com/watch?v={vid}"

        created_at = _created_at_from_entry(e)
        thumb = e.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"
        dur = e.get("duration")
        dur_str = None
        duration_sec = None
        if dur is not None:
            try:
                duration_sec = int(float(dur))
                dur_str = _duration_string_from_sec(duration_sec)
            except (TypeError, ValueError):
                logger.debug("youtube_service: swallowed in a best-effort path", exc_info=True)

        content_kind = _classify_youtube_video(
            vid=vid,
            title=e.get("title") or "",
            url=webpage,
            duration=duration_sec,
            live_status=e.get("live_status"),
            playlist_source=pl,
        )

        list_order += 1
        all_videos[vid] = {
            "_list_order": list_order,
            "id": vid,
            "platform": "YouTube",
            "title": e.get("title") or "Untitled",
            "duration": duration_sec,
            "duration_string": dur_str,
            "created_at": created_at,
            "views": e.get("view_count"),
            "thumbnail_url": thumb,
            "url": webpage,
            "channel": e.get("channel") or e.get("uploader") or channel_ref,
            "content_kind": content_kind,
            "availability": e.get("availability"),  # yt-dlp sets this for member-only
        }

    # Filter by requested playlist type. Drop member-only entries at source.
    _memb_only = lambda v: v.get("availability") == "subscriber_only"  # noqa: E731
    if playlist == "videos":
        filtered = [v for v in all_videos.values() if v["content_kind"] == "video" and not _memb_only(v)]
    elif playlist == "shorts":
        filtered = [v for v in all_videos.values() if v["content_kind"] == "short" and not _memb_only(v)]
    elif playlist == "streams":
        filtered = [v for v in all_videos.values() if v["content_kind"] == "stream" and not _memb_only(v)]
    else:
        filtered = [v for v in all_videos.values() if not _memb_only(v)]

    # Shorts freshness: the /shorts tab can lag new uploads — union the
    # channel's atom RSS feed and keep only entries the probe classifies as
    # shorts. Best-effort and bounded (see _RSS_SHORT_PROBE_BUDGET).
    if pl == "shorts" and enrich and channel_id and filtered:
        filtered = _union_rss_shorts(filtered, channel_id, _make_rss_probe())

    # Sort by date newest first; items without dates preserve playlist order
    filtered.sort(key=lambda v: (_parse_video_ts(v.get("created_at")) or 0, -(v.get("_list_order", 0))), reverse=True)
    filtered = filtered[:limit]

    # Enrich with RSS dates/views where available
    if enrich and channel_id:
        _enrich_with_rss_dates(filtered, channel_id)

    if return_has_more:
        # Saturation = the flat tab crawl hit its playlistend bound (deeper
        # entries exist). list_order counts unique non-empty entries before
        # kind filtering, so a stream-heavy tab still reports more correctly.
        # The `limit < CEILING` guard keeps the signal honest at the bot-wall
        # bound: once the requested depth reaches the ceiling a deeper ask is
        # clamped to the same crawl and can never serve new rows, so has_more
        # must go False there or show-more loops forever on empty pages.
        touched_bound = list_order >= playlistend
        has_more = touched_bound and int(limit) < YOUTUBE_PLAYLIST_CEILING
        if return_crawl_saturation:
            # Raw view for coverage-honesty consumers: bound touched at any
            # depth, or the tab never listed at all (failed extract =
            # unknown coverage, must not read as "complete").
            return filtered, has_more, (touched_bound or fetch_failed)
        return filtered, has_more
    return filtered


def channel_search_url(handle: str, query: str) -> str:
    """Channel-scoped YouTube search page URL for a handle or channel id."""
    from urllib.parse import quote
    h = handle.strip().lstrip("@")
    base = (
        f"https://www.youtube.com/channel/{h}"
        if h.startswith("UC")
        else f"https://www.youtube.com/@{h}"
    )
    return f"{base}/search?query={quote(query)}"


def search_channel_videos_sync(handle: str, query: str, limit: int = 20) -> list[dict]:
    """Channel-scoped title search (the @handle/search tab), flat entries.

    Used by the archive search UI as the remote fallback for saved YouTube
    channels: the local index only holds the newest ~100 uploads per channel,
    so old series ("vale da estranheza") are unreachable locally. Same
    guarded yt-dlp + cookie machinery as list_channel_videos_sync; returns
    [] on any fetch failure (the router surfaces the error).
    """
    from services.youtube_session import (
        apply_ytdlp_cookie_opts,
        youtube_session_from_settings,
        ytdlp_extractor_args,
    )

    _install_localized_count_parser()
    session = youtube_session_from_settings()
    try:
        from deps import settings_mgr
        auto_auth = getattr(settings_mgr.get(), "youtube_auto_auth", True)
    except Exception:
        auto_auth = True
    ext_args = ytdlp_extractor_args(session, auto_auth=auto_auth)
    base_opts: dict[str, Any] = {
        "playlistend": max(1, min(int(limit), 50)),
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
        "socket_timeout": 12,
        "extractor_args": {
            "youtube": {
                **ext_args["youtube"],
                "player_client": ["ios", "mweb", "web"],
            },
            **{k: v for k, v in ext_args.items() if k != "youtube"},
        },
    }
    apply_ytdlp_cookie_opts(base_opts, session, auto_auth=auto_auth)
    url = channel_search_url(handle, query)
    out: list[dict] = []
    # Governor entry point: one token per channel-scoped search walk. The
    # search UI is strictly on-demand (routers.archive remote-search fallback,
    # behind a 25s timeout), so this is USER scope and never paces: a refusal
    # propagates so the router can say "rate limited" instead of handing the
    # user a silent empty hit list from the `except` below.
    _governor_admit_channel_walk("user", "yt_channel_search")
    try:
        with ytdlp_guard.guarded_youtube_dl_channel(base_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        logger.debug("youtube channel search %s failed: %s", url, exc)
        return out
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        vid = str(e.get("id") or "").strip()
        if not vid:
            continue
        dur = e.get("duration")
        duration_sec = None
        if dur is not None:
            try:
                duration_sec = int(float(dur))
            except (TypeError, ValueError):
                logger.debug("youtube_service: swallowed in a best-effort path", exc_info=True)
        title = str(e.get("title") or "").strip()
        out.append({
            "id": vid,
            "platform": "YouTube",
            "title": title,
            "duration": duration_sec,
            "duration_string": _duration_string_from_sec(duration_sec) if duration_sec else None,
            "created_at": _created_at_from_entry(e),
            "views": e.get("view_count"),
            "thumbnail_url": e.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
            "url": f"https://www.youtube.com/watch?v={vid}",
            "channel": e.get("channel") or e.get("uploader") or handle,
        })
    return out


assert channel_search_url("gaveta", "vale da estranheza").endswith("/search?query=vale%20da%20estranheza")
assert channel_search_url("UCabc123", "x").startswith("https://www.youtube.com/channel/UCabc123/search")
assert channel_search_url("@gaveta", "x").startswith("https://www.youtube.com/@gaveta/search")

assert channel_playlist_url("cellbit", "videos").endswith("/videos")
assert channel_playlist_url("@cellbit", "shorts").endswith("/shorts")
assert channel_playlist_url("UCxyz1234567890abcdefghijk", "streams").endswith("/streams")
assert canonical_channel_handle("cellbitlives") == "CellbitLives"
assert canonical_channel_handle("@cellbitlives") == "CellbitLives"
assert canonical_channel_handle("https://www.youtube.com/@cellbitlives/videos") == "CellbitLives"
assert canonical_channel_handle("gaveta") == "gaveta"

assert _created_at_from_entry({"upload_date": "20240511"}) is not None
assert _created_at_from_entry({"timestamp": 1_700_000_000}) is not None
assert _duration_string_from_sec(125) == "2:05"
assert _enrich_with_rss_dates([], "dummy") is None  # self-check: no-op on empty input

# View-count parse self-checks (localized abbreviated forms -> true ints).
assert parse_abbreviated_view_count("8.7K views") == 8700
assert parse_abbreviated_view_count("8,7 mil visualizações") == 8700
assert parse_abbreviated_view_count("19 mil") == 19000
assert parse_abbreviated_view_count("2,5 mil") == 2500
assert parse_abbreviated_view_count("1 mil") == 1000
assert parse_abbreviated_view_count("1,2 mi") == 1_200_000
assert parse_abbreviated_view_count("8.700") == 8700
assert parse_abbreviated_view_count("8700") == 8700
assert parse_abbreviated_view_count("") is None
assert parse_abbreviated_view_count("no views") is None
assert _union_rss_shorts([], "UCdummy", probe=None) == []  # self-check: no-op on empty input
