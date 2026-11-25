"""Playlist text → proxy URL rewriting, live DVR trimming, live-edge motion.

The browser only ever sees `/api/preview/hls/<sid>/resource?id=<rid>` URLs, so
every playlist the proxy serves is rewritten line by line: absolute-or-relative
upstream URIs become stable resource ids inside the session, and the hosts they
name are allow-listed. A live DVR playlist is trimmed to its tail *before* that
rewrite (32 324 `urlparse` calls measured on one 29 h Twitch VOD).

Nothing here owns state: functions take a duck-typed session and text. That is
why this module sits below `session.py` — the session lifecycle, the mux jobs and
the upstream fetch live there, and only the text handling moved out.

Extracted from `services/preview/session.py` (report.md #7: 8 898-line module).
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

if TYPE_CHECKING:  # session.py imports this module; never the other way round.
    from services.preview.session import PreviewSession

logger = logging.getLogger(__name__)

_URI_IN_TAG = re.compile(r'URI="([^"]+)"')
# scheme://host[:port] - everything before the first path slash of a URL.
_ORIGIN_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*://[^/]+)")


def _resolve_playlist_uri(uri: str, base: str, playlist_url: str) -> str:
    """``urljoin`` without urllib's parser for the shapes playlists use.

    A Twitch DVR playlist for a 29-hour VOD carries ~32k segment lines, and
    resolving each one with ``urljoin`` + ``urlparse`` cost **4.0 s of pure CPU**
    inside the click that creates the session (profiled 2026-10-20: 32,324
    ``_rewrite_playlist_line`` calls, 2.2 s in ``urlparse`` alone). Almost every
    line is a bare filename, which needs only concatenation; the shapes that
    genuinely need the parser still get it.
    """
    if "://" in uri:
        return uri
    if uri.startswith("//"):
        return playlist_url.split(":", 1)[0] + ":" + uri
    if uri.startswith("/"):
        m = _ORIGIN_RE.match(playlist_url)
        return (m.group(1) + uri) if m else urljoin(base, uri)
    if uri.startswith("?"):
        return urljoin(playlist_url, uri)
    if uri.startswith("./") or "../" in uri:
        return urljoin(base, uri)
    return base + uri


# --- resource_map: generation eviction, one live body per playlist url -------
# `_resource_id` mints one entry per segment URL on every rewrite. `resource_map`
# is a FIELD of the session (state_model.PreviewSession), so it dies with the
# preview — it was never a process leak, and the count cap on it bought a
# user-visible defect instead of memory: a finished (ENDLIST) VOD media playlist
# is rewritten ONCE, hls.js keeps those level details, and a seek then asks for
# that fragment DIRECTLY, without refetching the playlist. Evicting by count turned
# any seek into the earlier part of a long VOD into a 404 for an id the player was
# legitimately still holding.
#
# What IS waste is the body a rewrite REPLACES. Measured 2026-11-05 in this tree,
# driving the rewrite directly: re-extracting the same 1 000-segment body three
# times (rotated signed token, so the ids differ) minted 1 000 -> 2 000 -> 3 000
# entries for the same 1 000 segments. So ids are grouped by
# (playlist url, that url's current body): when a url is rewritten, the ids its
# PREVIOUS body minted are dropped — the player cannot ask for them without
# refetching the playlist, and the refetch hands it the new ids. The current body
# of every url is never evicted, and neither are the named markers
# (`window-playlist`, `window-seg-NNN`, `init.mp4`, `replay-playlist`, ...), which
# are not minted here at all: they are written straight into `resource_map` by
# window_hls/session and are re-registered lazily where they are served.
#
# The only count left is a tripwire, far above anything legal — see
# RESOURCE_MAP_HARD_CEILING.
RESOURCE_MAP_HARD_CEILING = 1_500_000


def _resource_bodies(session: PreviewSession) -> Dict[str, Tuple[Set[str], Set[str]]]:
    """The session's playlist-url -> (current body's ids, previous body's ids).

    `getattr` because tests drive these functions with duck-typed sessions; a
    real PreviewSession declares the field (state_model). Not a leak in either
    case: it is bounded by the number of playlist urls the session has rewritten
    and dies with the session, and it does not hold the URL strings twice — the
    sets hold the very keys the map holds. Two generations, never more: the ids
    a SERVED body handed the player stay resolvable for one more rewrite.
    """
    bodies = getattr(session, "resource_map_bodies", None)
    if bodies is None:
        bodies = {}
        session.resource_map_bodies = bodies
    return bodies


def _check_hard_ceiling(session: PreviewSession, playlist_url: str) -> None:
    """WARN once when the map outgrows the largest body this app can serve.

    1 500 000 ids is ~2.9x the biggest legal body: proxy caps a rewritten body at
    `_MAX_REWRITTEN_PLAYLIST_BYTES` (32 MiB) and a rewritten segment line is
    `/api/preview/hls/<16-hex sid>/resource?id=<16-hex rid>` = 63 B + newline, so
    no single body can mint more than 33 554 432 / 64 = 524 288 ids; the measured
    29 h Twitch DVR body of 32 000 segments is 47x smaller than the tripwire.

    It is a tripwire, not a policy: when it is crossed every id in the map belongs
    to a current body of some url, so dropping one would be exactly the seek-404
    the generation rule exists to prevent. The session says so once, naming the
    playlist url it was rewriting, and the map is left alone.
    """
    total = len(session.resource_map)
    if total <= RESOURCE_MAP_HARD_CEILING:
        session.resource_map_ceiling_warned = False
        return
    if getattr(session, "resource_map_ceiling_warned", False):
        return
    session.resource_map_ceiling_warned = True
    logger.warning(
        "preview resource_map holds %d ids after rewriting %s — over the %d-id "
        "hard ceiling, i.e. more than any legal playlist body can mint; ids are "
        "kept because each one belongs to a current body",
        total,
        playlist_url,
        RESOURCE_MAP_HARD_CEILING,
    )


def _install_playlist_body(
    session: PreviewSession, playlist_url: str, minted: Dict[str, str]
) -> None:
    """Make *minted* the ids of *playlist_url*'s current body; drop the old ones.

    Nothing touches `resource_map` before this runs: a rewrite that dies half way
    (the rewritten-size cap, an upstream abort) leaves the map exactly as the
    previous body left it, so the player keeps resolving the ids it was handed,
    and the dead attempt leaves no id behind.

    An id the new body re-mints (same segment URL, so the same digest) is not
    touched by the drop: `previous - minted` is empty for an unchanged body, which
    is what makes a repeated rewrite of the same bytes free. A live DVR body
    re-serves most of its predecessor (the trim slides by a few segments), so a
    live refresh only drops the segments the window just cut — a player that asks
    for one of those is more than a full window behind the edge, where hls.js
    refetches the playlist before it can ask again.

    ONE GENERATION OF GRACE (measured 2026-11-12, non-reproducible by design and
    therefore by accident worse than a crash). The drop above assumed "the player
    cannot ask for a replaced body's ids without refetching the playlist". A LIVE
    body breaks that assumption: the keepwarm re-mints the master every 5 s, so a
    player holding a body served 300 ms ago is routinely one generation behind —
    and its rung request answered `404 Resource not found` (measured at 04:30:34
    on two live channels, `GET .../resource?id=bb00d1540d14d38e` 404 while the
    master answering that id had been served 5 ms earlier). The ids of a REPLACED
    body are now kept until the NEXT rewrite installs a third generation, so a
    player one body behind always resolves. Bounded at two generations per
    playlist url — the memory argument for the drop (1 000-segment body x 3
    rewrites) is now x2, and the tripwire still reports a body past the ceiling.
    """
    bodies = _resource_bodies(session)
    current, previous = bodies.get(playlist_url, (set(), set()))
    session.resource_map.update(minted)
    retired = previous - current - set(minted)
    if retired:
        rmap = session.resource_map
        for rid in retired:
            # .pop, not `del`: a session reset (`resource_map.clear()` /
            # `resource_map = {...}`) may have taken it already.
            rmap.pop(rid, None)
    bodies[playlist_url] = (set(minted), current - set(minted))
    _check_hard_ceiling(session, playlist_url)


def _resource_id(
    session: PreviewSession, upstream: str, minted: Optional[Dict[str, str]] = None
) -> str:
    """Mint (or re-use) the stable id of *upstream* in this session.

    *minted* is the body the calling rewrite is building: its ids are only
    installed when the body is complete (:func:`_install_playlist_body`). With no
    *minted* the id belongs to no playlist body and is permanent for the session —
    the synthetic master's variant ids (session.py mints them with `_proxy_url`)
    are the ones the player streams, and nothing supersedes them.
    """
    digest = hashlib.sha256(upstream.encode()).hexdigest()[:16]
    if minted is None:
        session.resource_map[digest] = upstream
    else:
        minted[digest] = upstream
    return digest


def _proxy_url(
    session: PreviewSession,
    upstream: str,
    minted: Optional[Dict[str, str]] = None,
) -> str:
    rid = _resource_id(session, upstream, minted)
    return f"/api/preview/hls/{session.session_id}/resource?id={rid}"


@dataclass(slots=True, repr=False)
class ParsedPlaylist:
    """One walk over a playlist body — everything its three readers need.

    A warm used to walk the same body three times: ``_rewrite_playlist`` (which
    split it, resolved every line and hashed it into a resource id),
    ``_parse_playlist_assets`` (which split it AGAIN and resolved every line a
    second time, with ``urljoin``) and ``_segment_index_for_time`` (a third
    split). Measured 2026-11-05 on a 29 h Twitch DVR body (992 179 B, 32 000
    segment lines): **48.5 + 144.3 + 1.1 ms per warm**, and the interleaved A/B
    in ``tmp/_measure_playlist_parse.py`` took the sequence from **253.0 ms to
    118.4 ms**. Of the asset walk's 144 ms, ~120 was ``urljoin``: the double
    resolution, not the split, was the cost. One pass hands all three the answer.

    ``urls`` is parallel to ``lines``: the resolved absolute upstream URI for a
    media line, ``None`` for a tag or blank (those are rewritten in place).
    ``durations`` is parallel to ``segments``: the raw text after ``#EXTINF:``
    for that segment, ``None`` when no ``#EXTINF`` introduced it. Both parallel
    lists exist so :func:`_segment_index_for_time` keeps its exact raise-on-
    garbage behaviour without re-parsing a single string.
    """

    text: str
    lines: List[str]
    urls: List[Optional[str]]
    inits: List[str]
    segments: List[str]
    durations: List[Optional[str]]
    total_duration: float
    # Parallel to ``segments``: ``(length, offset)`` from the segment's own
    # ``#EXT-X-BYTERANGE`` tag, ``None`` when the segment is a whole file.
    # MEASURED 2026-11-15 on a Kick clip: its playlist references ONE
    # `1706.ts` three times at byte ranges of 1 451 360 bytes each, and the vod
    # head downloader — which had no way to see the tag — fetched the WHOLE file
    # three times: 21 830 184 bytes of head where 4 355 344 is the same six
    # seconds (7 270 336 was recorded per segment, 4x the real range). The
    # player honours the tag; a reader that drops it re-downloads the file once
    # per range and caches 4x the bytes it meant to.
    byteranges: List[Optional[Tuple[int, Optional[int]]]] = field(default_factory=list)


def parse_playlist(text: str, playlist_url: str) -> ParsedPlaylist:
    """Single pass: classify every line, resolve every URI, sum EXTINF.

    Tolerant like the readers it replaces: a malformed ``#EXTINF`` does not raise
    here (``total_duration`` skips it, as ``_playlist_total_duration`` always
    did), it is stored raw so ``_segment_index_for_time`` can raise exactly where
    it used to. Resolution goes through :func:`_resolve_playlist_uri` — the fast
    path already pinned against ``urljoin`` by tests — instead of ``urljoin``,
    which is what made the asset walk 120 ms of a 144 ms call.
    """
    base = playlist_url.rsplit("/", 1)[0] + "/"
    lines = text.splitlines()
    urls: List[Optional[str]] = [None] * len(lines)
    inits: List[str] = []
    segments: List[str] = []
    durations: List[Optional[str]] = []
    byteranges: List[Optional[Tuple[int, Optional[int]]]] = []
    total = 0.0
    pending: Optional[str] = None
    pending_range: Optional[Tuple[int, Optional[int]]] = None
    # An offset-less `#EXT-X-BYTERANGE:<n>` continues the range of the SAME uri,
    # so the end of the last range read for that uri is the offset it means.
    range_end: Dict[str, int] = {}
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            if 'URI="' in stripped:
                m = _URI_IN_TAG.search(stripped)
                if m:
                    inits.append(urljoin(playlist_url, m.group(1)))
            elif stripped.startswith("#EXT-X-BYTERANGE:"):
                raw = stripped.split(":", 1)[1].strip()
                length_s, _, offset_s = raw.partition("@")
                try:
                    length = int(length_s)
                except ValueError:
                    length = 0
                if length > 0:
                    offset: Optional[int] = None
                    if offset_s.strip():
                        try:
                            offset = int(offset_s)
                        except ValueError:
                            offset = None
                    pending_range = (length, offset)
            elif stripped.startswith("#EXTINF:"):
                pending = stripped.split(":", 1)[1]
                if "," in stripped:
                    try:
                        total += float(pending.split(",", 1)[0])
                    except (TypeError, ValueError):
                        continue
            continue
        url = _resolve_playlist_uri(stripped, base, playlist_url)
        urls[index] = url
        segments.append(url)
        durations.append(pending)
        if pending_range is None:
            byteranges.append(None)
        else:
            length, offset = pending_range
            start = offset if offset is not None else range_end.get(url, 0)
            range_end[url] = start + length
            byteranges.append((length, start))
        pending = None
        pending_range = None
    return ParsedPlaylist(
        text=text,
        lines=lines,
        urls=urls,
        inits=inits,
        segments=segments,
        durations=durations,
        total_duration=total,
        byteranges=byteranges,
    )


def _parsed_or_parse(
    text: str, playlist_url: str, parsed: Optional[ParsedPlaylist]
) -> ParsedPlaylist:
    """The caller's parse when it is for THIS body, else a fresh one.

    Identity, not equality: ``_trim_live_dvr_playlist`` hands back the very same
    string object when it trims nothing, so ``parsed.text is trimmed`` tells a
    caller that its line list still describes the body it is about to rewrite.
    """
    if parsed is not None and parsed.text is text:
        return parsed
    return parse_playlist(text, playlist_url)


def _parse_playlist_assets(
    text: str, playlist_url: str, *, parsed: Optional[ParsedPlaylist] = None
) -> Tuple[list[str], list[str]]:
    """Return (init/key URLs, media segment URLs in playlist order)."""
    result = _parsed_or_parse(text, playlist_url, parsed)
    return result.inits, result.segments


def _segment_index_for_time(
    text: str, target_sec: float, *, parsed: Optional[ParsedPlaylist] = None
) -> int:
    """Map a VOD timestamp to a segment index using EXTINF durations."""
    if parsed is not None and parsed.text is text:
        index = 0
        pos = 0.0
        for raw in parsed.durations:
            if raw is None:  # a media line no EXTINF introduced never advanced the index
                continue
            duration = float(raw.split(",", 1)[0])
            if target_sec < pos + duration:
                return index
            pos += duration
            index += 1
        return max(0, index - 1)
    index = 0
    pos = 0.0
    pending_duration: Optional[float] = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF:"):
            pending_duration = float(stripped.split(":")[1].split(",")[0])
        elif stripped and not stripped.startswith("#") and pending_duration is not None:
            if target_sec < pos + pending_duration:
                return index
            pos += pending_duration
            index += 1
            pending_duration = None
    return max(0, index - 1)


def _playlist_total_duration(
    text: str, *, parsed: Optional[ParsedPlaylist] = None
) -> float:
    """Sum EXTINF durations — the current playable length of a media playlist.

    Works for both live (no ENDLIST, grows) and completed VOD playlists.
    """
    if parsed is not None and parsed.text is text:
        return parsed.total_duration
    total = 0.0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF:") and "," in stripped:
            try:
                total += float(stripped.split(":", 1)[1].split(",", 1)[0])
            except (TypeError, ValueError):
                continue
    return total


def _rewrite_playlist_line(
    line: str,
    session: PreviewSession,
    playlist_url: str,
    base: str,
    base_host: str = "",
    resolved: Optional[str] = None,
    minted: Optional[Dict[str, str]] = None,
) -> str:
    """Rewrite one line; *minted* collects the id -> URI of the body being built.

    The caller installs that body with :func:`_install_playlist_body` once the
    whole thing is out, so a rewrite that dies half way cannot leave an id behind.
    """
    stripped = line.strip()
    if not stripped:
        return line
    if stripped.startswith("#"):
        if 'URI="' in stripped:

            def _sub(m: re.Match) -> str:
                abs_url = urljoin(playlist_url, m.group(1))
                host = urlparse(abs_url).hostname
                if host:
                    session.allowed_hosts.add(host)
                return f'URI="{_proxy_url(session, abs_url, minted)}"'

            return _URI_IN_TAG.sub(_sub, line)
        return line
    # `resolved` is the URI `parse_playlist` already worked out for this line;
    # None means nobody parsed it, so resolve the way this function always has.
    abs_url = resolved or _resolve_playlist_uri(stripped, base, playlist_url)
    # A relative segment shares the playlist's host; only an absolute URI can
    # bring in a new one, and that test is a cheap prefix compare.
    if base_host and abs_url.startswith(base):
        host = base_host
    else:
        host = urlparse(abs_url).hostname or ""
    if host:
        session.allowed_hosts.add(host)
    return _proxy_url(session, abs_url, minted)


_EXTINF_RE = re.compile(r"#EXTINF:")
_MEDIA_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)")
_EXTINF_DUR_RE = re.compile(r"#EXTINF:\s*([\d.]+)")


def _normalize_live_target_duration(lines: List[str]) -> List[str]:
    """Rewrite `#EXT-X-TARGETDURATION` to the duration the list ACTUALLY has.

    MEASURED 2026-11-24, on both platforms this product plays live:

      Twitch usher media playlist: `#EXT-X-TARGETDURATION:6`, 15 × `#EXTINF:2.0`
      Kick/IVS media playlist:    `#EXT-X-TARGETDURATION:6`, 14 × `#EXTINF:2.0`

    The HLS spec defines TARGETDURATION as the EXTINF maximum rounded up to the
    next integer, so 6 s is simply wrong for a list whose longest segment is
    2.0 s. hls.js trusts the tag for two things that both cost the owner real
    seconds, and he reported the sum of them as "as lives tao falando 16 seconds
    behind inves de 5":

      1. its start position is `edge - TARGETDURATION` (latency-controller), so
         every open began 6 s back when 2 s of media is what the player needs;
      2. its live playlist reload cadence is `TARGETDURATION / 2`, i.e. one
         reload every 3 s, so the edge we know lags the broadcast by up to 3 s
         on top of the 2 s cache TTL (`LIVE_MEDIA_PLAYLIST_TTL_SEC`).

    With the honest value the same player starts 2 s back, reloads every second,
    and the measured `edgeAge` that the delay governor's aim is built on drops
    with it. Nothing else in the playlist changes: the URIs are rewritten as
    always, and a list that already declares the right value is returned as-is.

    The caller applies this ONLY to a live body with no `#EXT-X-ENDLIST` — the
    DVR trim's own "has this finished" clock reads the same tag and must keep
    seeing what the platform declared.
    """
    max_dur = 0.0
    declared: Optional[float] = None
    for line in lines:
        s = line.strip()
        m = _EXTINF_DUR_RE.match(s)
        if m:
            try:
                max_dur = max(max_dur, float(m.group(1)))
            except ValueError:
                continue
        elif s.startswith("#EXT-X-TARGETDURATION:") and declared is None:
            try:
                declared = float(s.split(":", 1)[1].strip())
            except ValueError:
                declared = None
    if max_dur <= 0:
        return lines
    want = math.ceil(max_dur - 1e-9)
    if declared is not None and declared == want:
        return lines
    tag = f"#EXT-X-TARGETDURATION:{want}"
    out: List[str] = []
    replaced = False
    for line in lines:
        if not replaced and line.strip().startswith("#EXT-X-TARGETDURATION:"):
            out.append(tag)
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.insert(1 if out and out[0].strip() == "#EXTM3U" else 0, tag)
    return out


def _playlist_motion(text: str) -> str:
    """`seq=… segs=…` for a playlist body: did the live edge actually MOVE?

    Measured 2026-11-05: the 20 s hold arm froze in 4 of 6 gate runs while the log
    showed `playlist_refresh result=refreshed` and `live_keepwarm` on schedule.
    Those two lines prove the SERVER did work; they cannot prove the body the
    player got was any newer, and `fp=` is a fingerprint of the URL, not of the
    bytes - so a playlist returning the same body forever looks identical to a
    healthy one. MEDIA-SEQUENCE is the only field that answers it.
    """
    m = _MEDIA_SEQ_RE.search(text)
    return f"seq={m.group(1) if m else '-'} segs={len(_EXTINF_RE.findall(text))}"


def _rewrite_playlist(
    content: str,
    session: PreviewSession,
    playlist_url: str,
    *,
    parsed: Optional[ParsedPlaylist] = None,
) -> str:
    base = playlist_url.rsplit("/", 1)[0] + "/"
    m = _ORIGIN_RE.match(playlist_url)
    base_host = (urlparse(m.group(1)).hostname or "") if m else ""
    # Trim BEFORE rewriting: a live DVR playlist is re-fetched every few seconds
    # while the player is open, and rewriting all 3 098 lines to throw away
    # 3 078 of them cost ~1 s of CPU per reload (32 324 urlparse calls measured
    # on this very function). The kept tail is all that needs a URL rewrite.
    trimmed = _trim_live_dvr_playlist(content, session, playlist_url)
    # The ids THIS body mints (installed at the end, see
    # `_install_playlist_body`): a rewrite that raises leaves none of them behind
    # and never disturbs the previous body.
    minted: Dict[str, str] = {}
    if parsed is not None and parsed.text is trimmed:
        # The caller's parse describes THIS body (the trim was a no-op and gave
        # the string back unchanged), so its lines and their resolved URIs are
        # reused instead of resolving all 32 000 of them a second time.
        out = [
            _rewrite_playlist_line(
                line, session, playlist_url, base, base_host, url, minted
            )
            for line, url in zip(parsed.lines, parsed.urls)
        ]
    else:
        out = [
            _rewrite_playlist_line(
                line, session, playlist_url, base, base_host, None, minted
            )
            for line in trimmed.splitlines()
        ]
    _install_playlist_body(session, playlist_url, minted)
    # A LIVE body's TARGETDURATION drives hls.js's start position and its
    # reload cadence, and both platforms declare 6 s on 2 s segments (see
    # _normalize_live_target_duration). Applied to the REWRITTEN lines so the
    # `parsed` fast path above keeps its identity check, and skipped on a body
    # that declares itself finished — the DVR trim reads that tag as its clock.
    if getattr(session, "is_live", False) and not any(
        line.strip() == "#EXT-X-ENDLIST" for line in out
    ):
        out = _normalize_live_target_duration(out)
    return "\n".join(out) + "\n"


# How many tail segments a DVR-style live playlist is trimmed to. Big enough for
# hls.js to find its liveSyncDurationCount (3) sync point plus buffer, small
# enough that the whole playlist is one small response instead of 118 KB.
LIVE_DVR_WINDOW_SEGMENTS = 20


def _trim_live_dvr_playlist(
    text: str,
    session: PreviewSession,
    playlist_url: str = "",
) -> str:
    """Land a DVR-style live playlist on its LIVE EDGE instead of its start.

    YouTube serves a livestream as ``#EXT-X-PLAYLIST-TYPE:VOD`` + ``#EXT-X-ENDLIST``
    over the WHOLE DVR — measured 2026-10-30 on a live channel: 3 098 lines,
    7 940 s. Passed through verbatim, hls.js opens that as a finished VOD at
    segment 0, i.e. at the beginning of a recording that started hours ago. Two
    costs, both measured on the acceptance harness:

    * the preview shows old footage, not the stream;
    * the fragment it asks for is an OLD segment, which is the slowest bytes on
      the CDN (1.0-6.0 MB at 0.3-1.0 MB/s measured) while the tail segments are
      the ones being written right now.

    So a live session whose upstream playlist ends with ENDLIST keeps only its
    last ``LIVE_DVR_WINDOW_SEGMENTS`` segments, gets an ``#EXT-X-MEDIA-SEQUENCE``
    that matches, and loses the ENDLIST and the VOD type — hls.js then treats it
    as live and starts ``liveSyncDurationCount`` behind the edge, which is the
    stream the owner asked to see.

    Twitch/Kick playlists are already live (no ENDLIST), so this is a no-op for
    them. A non-live session is never touched: its ENDLIST is the point.
    """
    if not getattr(session, "is_live", False):
        return text
    if playlist_url and playlist_url == (getattr(session, "archive_entry_url", None) or ""):
        # The replay snapshot IS the DVR; trimming it would cut the archive.
        return text
    lines = text.splitlines()
    if not any(l.strip() == "#EXT-X-ENDLIST" for l in lines):
        return text
    for line in lines:
        s = line.strip()
        if s.startswith("#EXT-X-BYTERANGE:") and "@" not in s:
            # An offset-less range starts where the PREVIOUS sub-range ended, and
            # the trim drops that previous fragment: the window edge would point
            # at bytes the player cannot resolve. Leave such a playlist whole.
            return text
    header: list[str] = []
    segs: List[List[str]] = []
    cur: List[str] = []
    seq0 = 0
    for line in lines:
        s = line.strip()
        if not s or s == "#EXT-X-ENDLIST":
            continue
        if s.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq0 = int(s.split(":", 1)[1].strip())
            except ValueError:
                seq0 = 0
            continue
        if s.startswith("#EXT-X-PLAYLIST-TYPE"):
            continue
        if s.startswith("#"):
            cur.append(line)
            continue
        # A URI closes whatever tags were pending: with an #EXTINF among them it
        # is a segment (and keeps the discontinuity/byte-range/program-date tags
        # that introduce it), without one it is part of the header.
        cur.append(line)
        inf_at = next(
            (i for i, x in enumerate(cur) if x.strip().startswith("#EXTINF")), -1
        )
        if inf_at < 0:
            # No #EXTINF pending: header tags (EXTM3U/VERSION/TARGETDURATION/MAP)
            # or a stray tag after the last segment.
            header.extend(cur)
        elif inf_at and not segs:
            # Tags before the FIRST #EXTINF are header, not part of that segment
            # — this is what keeps #EXT-X-MAP alive through the trim.
            header.extend(cur[:inf_at])
            segs.append(cur[inf_at:])
        else:
            segs.append(cur)
        cur = []
    if cur:
        header.extend(cur)
    if len(segs) <= LIVE_DVR_WINDOW_SEGMENTS:
        return text
    first_kept = len(segs) - LIVE_DVR_WINDOW_SEGMENTS
    dvr_start = float(getattr(session, "dvr_start_sec", 0.0) or 0.0)
    if dvr_start > 0:
        # A same-broadcast live mirror asks for a moment INSIDE the DVR, not
        # the live edge. Segment durations are cumulative from the playlist
        # start, so bracket that second and centre a bounded window on it.
        elapsed = 0.0
        for index, entry in enumerate(segs):
            inf = next(
                (line for line in entry if line.strip().startswith("#EXTINF:")), ""
            )
            match = re.match(r"#EXTINF:([\d.]+)", inf.strip())
            dur = float(match.group(1)) if match else 0.0
            if elapsed + dur >= dvr_start:
                first_kept = max(
                    0,
                    min(
                        len(segs) - LIVE_DVR_WINDOW_SEGMENTS,
                        index - LIVE_DVR_WINDOW_SEGMENTS // 2,
                    ),
                )
                break
            elapsed += dur
    out = list(header)
    out.append(f"#EXT-X-MEDIA-SEQUENCE:{seq0 + first_kept}")
    for entry in segs[first_kept:]:
        out.extend(entry)
    if _dvr_has_stopped(session, seq0 + len(segs), _playlist_target_duration(header)):
        # The broadcast ended: without ENDLIST hls.js reloads a list that will
        # never advance, forever.
        out.append("#EXT-X-ENDLIST")
    # No ENDLIST otherwise on purpose: that is what makes hls.js read this as a
    # stream instead of a finished VOD that opens at segment 0.
    return "\n".join(out) + "\n"


# How long an unchanged DVR must stay unchanged before its list is declared
# finished, in multiples of #EXT-X-TARGETDURATION. A live DVR rewrites its
# manifest every few seconds; a factor of 4 at 6 s segments means 24 s of no
# movement, which no running broadcast produces but an ended one always does.
LIVE_DVR_STOPPED_FACTOR = 4.0


def _playlist_target_duration(header: List[str]) -> float:
    for line in header:
        s = line.strip()
        if s.startswith("#EXT-X-TARGETDURATION:"):
            try:
                return float(s.split(":", 1)[1].strip())
            except ValueError:
                return 0.0
    return 0.0


def _dvr_has_stopped(
    session: PreviewSession, total: int, target_duration: float
) -> bool:
    """True when this session's DVR has not grown for LONGER than a live DVR can
    plausibly stand still. Stateful on purpose: one unchanged count proves
    nothing (two reloads can land inside the same segment), a count unchanged
    across LIVE_DVR_STOPPED_FACTOR target durations does."""
    now = time.time()
    state = getattr(session, "_live_dvr_state", None)
    if not state or state[0] != total:
        try:
            session._live_dvr_state = (total, now)
        except Exception:  # noqa: BLE001 - a frozen dataclass simply never ends
            return False
        return False
    window = max(10.0, LIVE_DVR_STOPPED_FACTOR * (target_duration or 2.0))
    return (now - state[1]) > window
