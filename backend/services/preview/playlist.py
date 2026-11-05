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
import re
import time
from typing import TYPE_CHECKING, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

if TYPE_CHECKING:  # session.py imports this module; never the other way round.
    from services.preview.session import PreviewSession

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


def _resource_id(session: PreviewSession, upstream: str) -> str:
    # Stable per-URL id within session so playlist re-fetches stay consistent.
    digest = hashlib.sha256(upstream.encode()).hexdigest()[:16]
    session.resource_map[digest] = upstream
    return digest


def _proxy_url(session: PreviewSession, upstream: str) -> str:
    rid = _resource_id(session, upstream)
    return f"/api/preview/hls/{session.session_id}/resource?id={rid}"


def _parse_playlist_assets(text: str, playlist_url: str) -> Tuple[list[str], list[str]]:
    """Return (init/key URLs, media segment URLs in playlist order)."""
    base = playlist_url.rsplit("/", 1)[0] + "/"
    inits: list[str] = []
    segments: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            if 'URI="' in stripped:
                m = _URI_IN_TAG.search(stripped)
                if m:
                    inits.append(urljoin(playlist_url, m.group(1)))
            continue
        segments.append(urljoin(base, stripped))
    return inits, segments
def _segment_index_for_time(text: str, target_sec: float) -> int:
    """Map a VOD timestamp to a segment index using EXTINF durations."""
    index = 0
    pos = 0.0
    pending_duration: Optional[float] = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF:"):
            pending_duration = float(stripped.split(":")[1].split(",")[0])
        elif stripped and not stripped.startswith("#") and pending_duration is not None:
            if target_sec < pos + pending_duration or index == 0:
                return index
            pos += pending_duration
            index += 1
            pending_duration = None
    return max(0, index - 1)
def _playlist_total_duration(text: str) -> float:
    """Sum EXTINF durations — the current playable length of a media playlist.

    Works for both live (no ENDLIST, grows) and completed VOD playlists.
    """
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
) -> str:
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
                return f'URI="{_proxy_url(session, abs_url)}"'

            return _URI_IN_TAG.sub(_sub, line)
        return line
    abs_url = _resolve_playlist_uri(stripped, base, playlist_url)
    # A relative segment shares the playlist's host; only an absolute URI can
    # bring in a new one, and that test is a cheap prefix compare.
    if base_host and abs_url.startswith(base):
        host = base_host
    else:
        host = urlparse(abs_url).hostname or ""
    if host:
        session.allowed_hosts.add(host)
    return _proxy_url(session, abs_url)


_EXTINF_RE = re.compile(r"#EXTINF:")
_MEDIA_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)")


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


def _rewrite_playlist(content: str, session: PreviewSession, playlist_url: str) -> str:
    base = playlist_url.rsplit("/", 1)[0] + "/"
    m = _ORIGIN_RE.match(playlist_url)
    base_host = (urlparse(m.group(1)).hostname or "") if m else ""
    # Trim BEFORE rewriting: a live DVR playlist is re-fetched every few seconds
    # while the player is open, and rewriting all 3 098 lines to throw away
    # 3 078 of them cost ~1 s of CPU per reload (32 324 urlparse calls measured
    # on this very function). The kept tail is all that needs a URL rewrite.
    trimmed = _trim_live_dvr_playlist(content, session, playlist_url)
    out = [
        _rewrite_playlist_line(line, session, playlist_url, base, base_host)
        for line in trimmed.splitlines()
    ]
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
