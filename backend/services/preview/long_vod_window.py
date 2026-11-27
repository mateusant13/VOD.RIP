"""Long-VOD media-playlist windowing: keep ``N`` segments, serve the rest on demand.

A finished VOD's media playlist lists EVERY segment. For a multi-hour Kick or
Twitch recording that is thousands of fragments in one body; the player parses
all of them, the proxy mints one ``resource_map`` entry per fragment, and the
browser cannot produce a first frame until the whole document (plus the first
fragment, which on these platforms is 4-6 MB at 10-12.5 s per segment) is in.

This module is the pure text half of the fix: given the playlist text and a
position in seconds, it returns the header plus the segment containing that
position and enough following segments to cover ``LONG_VOD_WINDOW_SEC``. Nothing
here owns state, touches the network, or knows about hls.js - callers
(`proxy._fetch_and_rewrite_playlist_streaming` for the raw upstream body,
`hls.proxy_playlist` for the raw-cache replay) supply the text and rewrite the
result through the existing `playlist._rewrite_playlist`, exactly like
`window_hls` feeds its muxed window through the same rewriter.

Measured 2026-11-08 from this box against the real upstreams (curl_cffi, no
proxy), which is where every constant below comes from:

    Kick   8.32 h  2 422 entries  185 685 B  target 15 s  segments 12.5 s
    Kick   1.97 h    570 entries   43 942 B  target 15 s  segments 12.5 s
    Twitch 9.55 h  3 437 entries   85 212 B  target 10 s  segments 10.0 s
    Twitch 4.79 h  1 710 entries  125 649 B  target 12 s  segments 10.0 s

so a long VOD here is ~10-12.5 s per segment, not the ~2 s the first estimate
assumed: a 9 h playlist is 2 400-3 400 entries, never 16 000.
"""
from __future__ import annotations

import hashlib
import logging
import threading
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Above this many entries the playlist is served as a window.
#
# Sits between the longest playlist measured as opening today (Twitch 4.79 h,
# 1 710 entries) and the arm that produced no first frame (Kick 8.32 h, 2 422).
# In media time that is ~5.5 h on Twitch and ~7 h on Kick, i.e. only recordings
# long enough that the whole-list body is the dominant part of the click. At or
# below it the bytes are passed through untouched, so nothing that plays today
# can regress.
LONG_VOD_WINDOW_SEGMENTS = 2_000
# Media covered by one window. 60 s is ~2 hls.js buffer lengths (default
# maxBufferLength 30 s) plus the segment the player opens on, so the window is
# enough to start and to keep playing across a natural stall.
LONG_VOD_WINDOW_SEC = 60.0
# Entry cap for the window: at 5 s segments 60 s is 12 entries, and a playlist
# with sub-second segments must not turn "60 s of media" into a thousand lines.
LONG_VOD_WINDOW_MAX_SEGMENTS = 12
# Platforms whose VOD playlist shape is the one measured above. YouTube is
# deliberately absent: its VOD path already muxes a local window
# (`window_hls`), and windowing its full playlist here would change the
# behaviour of a path that has its own client-side sliding logic.
LONG_VOD_WINDOW_PLATFORMS = frozenset({"Kick", "Twitch"})
# Session field this module owns (see `PreviewSession`, a plain dataclass).
_POSITION_ATTR = "long_vod_window_position"
_SERVED_ATTR = "long_vod_window_served"


def entry_count(text: str) -> int:
    """Number of media segments a playlist body lists."""
    return text.count("#EXTINF:")


def is_long_vod_playlist(text: str) -> bool:
    """True when *text* is a FINISHED playlist long enough to be served windowed.

    A growing VOD (no ENDLIST) is not: its tail moves, and the live edge already
    has its own trim (`playlist._trim_live_dvr_playlist`).
    """
    if "#EXT-X-ENDLIST" not in text:
        return False
    return entry_count(text) > LONG_VOD_WINDOW_SEGMENTS


def windowable(session, playlist_url: str) -> bool:
    """Session/URL-level gate: may *playlist_url* be served as a window?"""
    if getattr(session, "is_live", False):
        # Live DVR: the edge trim owns this body.
        return False
    if getattr(session, "dash_window_hls", False):
        # YouTube VOD: the local mux window owns this session.
        return False
    platform = getattr(session, "platform", "") or ""
    if platform not in LONG_VOD_WINDOW_PLATFORMS:
        return False
    if playlist_url and playlist_url == (getattr(session, "archive_entry_url", None) or ""):
        # The replay snapshot IS the DVR - cutting it would cut the archive.
        return False
    return True


def window_position(session) -> float:
    """The position the next window must contain.

    Unset means the session's own start: a trimmed preview opens at
    ``crop_start``, so that is the segment the first window has to carry.
    """
    stored = getattr(session, _POSITION_ATTR, None)
    try:
        if stored is not None:
            return max(0.0, float(stored))
        return max(0.0, float(getattr(session, "crop_start", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def set_window_position(session, position_sec: float) -> float:
    """Move the window start for this session; returns the stored value."""
    try:
        value = max(0.0, float(position_sec or 0.0))
    except (TypeError, ValueError):
        value = 0.0
    try:
        setattr(session, _POSITION_ATTR, value)
    except Exception:  # noqa: BLE001 - a session without the field keeps position 0
        logger.debug("long_vod_window: session rejected the position field", exc_info=True)
    return value


def mark_served(session) -> None:
    """Record that this session's playlist has actually been served windowed."""
    try:
        setattr(session, _SERVED_ATTR, True)
    except Exception:  # noqa: BLE001 - only the seek answer loses precision
        logger.debug("long_vod_window: session rejected the served flag", exc_info=True)


def was_served(session) -> bool:
    """True once a window has been served for this session (a seek is meaningful)."""
    return bool(getattr(session, _SERVED_ATTR, False))


def _parse_extinf(line: str) -> Optional[float]:
    try:
        return float(line.strip().split(":", 1)[1].split(",", 1)[0])
    except (IndexError, ValueError):
        return None


def _split(text: str):
    """(header, entries, durations, media_sequence, has_relative_byterange).

    ``entries`` is one list of lines per segment (its tags included), so a
    dropped segment takes its ``#EXT-X-BYTERANGE`` / ``#EXT-X-KEY`` with it and a
    kept one keeps them verbatim. Mirrors the split
    `playlist._trim_live_dvr_playlist` already uses. One pass: the duration of an
    entry and the offset-less-byterange refusal are decided here, next to the
    ``#EXTINF`` search that already has to happen.
    """
    header: List[str] = []
    entries: List[List[str]] = []
    durations: List[float] = []
    cur: List[str] = []
    seq0 = 0
    relative_range = False
    for line in text.splitlines():
        s = line.strip()
        if not s or s == "#EXT-X-ENDLIST":
            continue
        if s.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq0 = int(s.split(":", 1)[1].strip())
            except ValueError:
                seq0 = 0
            continue
        if s.startswith("#EXT-X-BYTERANGE:") and "@" not in s:
            # An offset-less range starts where the PREVIOUS sub-range ended: a
            # window that drops that fragment points at bytes that cannot be
            # resolved. Refuse the body rather than corrupt it.
            relative_range = True
        if s.startswith("#"):
            cur.append(line)
            continue
        cur.append(line)
        inf_at = next((i for i, x in enumerate(cur) if x.strip().startswith("#EXTINF")), -1)
        if inf_at < 0:
            header.extend(cur)
        elif inf_at and not entries:
            # Tags before the FIRST #EXTINF are header, not part of that segment
            # - this is what keeps #EXT-X-MAP alive through the window.
            header.extend(cur[:inf_at])
            entries.append(cur[inf_at:])
            durations.append(_parse_extinf(cur[inf_at]) or 0.0)
        else:
            entries.append(cur)
            durations.append(_parse_extinf(cur[inf_at]) or 0.0)
        cur = []
    if cur:
        header.extend(cur)
    return header, entries, durations, seq0, relative_range


# CONTENT-KEYED WINDOW CACHE. `window_playlist` used to split the WHOLE body and
# walk it on every serve, and a long VOD's media playlist is served REPEATEDLY
# with the SAME bytes: hls.js reloads it, the player re-asks after a pause, and
# the proxy's own cache hands the same body back. Measured 2026-11-15 on this
# box, 5 s segments, `_split` being 45-97 % of the whole call:
#   entries   body bytes   `_split`    sha256(body)   whole window_playlist
#     2 400       70 KB      10.0 ms      0.03 ms            10.1 ms
#     8 000      279 KB      63.0 ms      0.12 ms           108.0 ms
#    32 000     2.4  MB     188.0 ms      0.52 ms           185.0 ms
# so the answer for a 32 000-entry body costs ~185 ms of CPU **per serve**, all
# of it re-deriving bytes that did not change. The memo key holds the CONTENT
# hash plus every parameter that can change the answer (position and both
# shape knobs): a rotated signed token rewrites the body and must MISS, and a
# seek must land on a different window — see the negative arm in
# `tests/test_long_vod_window_cache.py`.
#
# The cached VALUE is the finished window (~1 KB), not the split (7.7 MiB for
# 32 000 entries), so this is cheaper in memory than caching the intermediate by
# a factor of ~7 000. Bounded: at most `_WINDOW_CACHE_MAX` windows per stream of
# asks, which is one playlist reloaded at a handful of positions.
_WINDOW_CACHE: Dict[tuple, Optional[Tuple[str, float]]] = {}
_WINDOW_CACHE_LOCK = threading.Lock()
_WINDOW_CACHE_MAX = 8


def _window_cache_key(
    text: str, position_sec: float, window_sec: float, max_segments: int
) -> tuple:
    """Everything that can change the window, plus the CONTENT of the body."""
    return (
        hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
        float(position_sec or 0.0),
        float(window_sec),
        int(max_segments),
    )


def window_playlist(
    text: str,
    position_sec: float,
    *,
    window_sec: float = LONG_VOD_WINDOW_SEC,
    max_segments: int = LONG_VOD_WINDOW_MAX_SEGMENTS,
) -> Optional[Tuple[str, float]]:
    """``(window_body, absolute_start_sec)`` containing *position_sec*, else None.

    None means "serve the body exactly as upstream sent it": not a finished
    playlist, at or below the threshold, or a shape the window would corrupt
    (an offset-less ``#EXT-X-BYTERANGE`` points at the previous sub-range, so a
    window that drops that fragment cannot be byte-correct - same refusal the
    live DVR trim makes, for the same reason).

    The start is the cumulative duration of the entries the window dropped, i.e.
    the media second of the first kept segment. It is the ONLY exact anchor a
    client can get: ``#EXT-X-MEDIA-SEQUENCE`` is an index, the segments are not
    perfectly uniform, and hls.js aligns a reloaded playlist on its own
    (measured 2026-11-08: seq 402 landed on 5050.15 s while the true start was
    ≤5000 s).

    Memoised on content (`_WINDOW_CACHE`): the answer is a pure function of the
    body and the three arguments below, and the same body is served many times.
    """
    key = _window_cache_key(text, position_sec, window_sec, max_segments)
    with _WINDOW_CACHE_LOCK:
        if key in _WINDOW_CACHE:
            return _WINDOW_CACHE[key]
    result = _window_playlist_uncached(
        text, position_sec, window_sec=window_sec, max_segments=max_segments
    )
    with _WINDOW_CACHE_LOCK:
        if len(_WINDOW_CACHE) >= _WINDOW_CACHE_MAX:
            _WINDOW_CACHE.clear()
        _WINDOW_CACHE[key] = result
    return result


def _window_playlist_uncached(
    text: str,
    position_sec: float,
    *,
    window_sec: float,
    max_segments: int,
) -> Optional[Tuple[str, float]]:
    """`window_playlist` without the memo — the actual work."""
    if not is_long_vod_playlist(text):
        return None
    header, entries, durations, seq0, relative_range = _split(text)
    if relative_range or len(entries) <= LONG_VOD_WINDOW_SEGMENTS:
        return None
    start = 0
    pos = 0.0
    target = max(0.0, float(position_sec or 0.0))
    while start < len(entries) - 1 and pos + durations[start] <= target:
        pos += durations[start]
        start += 1
    start_sec = pos

    kept: List[List[str]] = []
    covered = 0.0
    index = start
    while index < len(entries) and len(kept) < max(1, max_segments):
        kept.append(entries[index])
        covered += durations[index]
        index += 1
        if covered >= window_sec:
            break
    if not kept:  # pragma: no cover - start is always a valid index
        return None

    out: List[str] = list(header)
    # A key/map rotation that happened BEFORE the window would otherwise apply
    # to nothing inside it: carry the last value seen over the dropped entries.
    carried = {}
    for entry in entries[:start]:
        for line in entry:
            s = line.strip()
            for tag in ("#EXT-X-KEY:", "#EXT-X-MAP:"):
                if s.startswith(tag):
                    carried[tag] = line
    for tag, line in carried.items():
        if any(h.strip().startswith(tag) for h in header):
            continue
        if any(x.strip().startswith(tag) for x in kept[0]):
            continue
        out.append(line)

    dropped_discontinuities = sum(
        1
        for entry in entries[:start]
        for line in entry
        if line.strip() == "#EXT-X-DISCONTINUITY"
    )
    if dropped_discontinuities:
        bumped = f"#EXT-X-DISCONTINUITY-SEQUENCE:{dropped_discontinuities}"
        replaced = False
        for i, line in enumerate(out):
            if line.strip().startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
                try:
                    base = int(line.split(":", 1)[1].strip())
                except ValueError:
                    base = 0
                out[i] = f"#EXT-X-DISCONTINUITY-SEQUENCE:{base + dropped_discontinuities}"
                replaced = True
                break
        if not replaced:
            out.append(bumped)

    out.append(f"#EXT-X-MEDIA-SEQUENCE:{seq0 + start}")
    # The exact media second of the first kept segment. Every player ignores an
    # unknown tag; the preview client reads it to map its own (hls.js-aligned)
    # element timeline back to VOD time without guessing (see
    # `slideLongVodWindowHls`).
    out.append(f"#EXT-X-VODRIP-WINDOW-START:{start_sec:.3f}")
    for entry in kept:
        out.extend(entry)
    # The window is still a FINISHED VOD chunk: without ENDLIST hls.js would
    # reload a list that never grows. #EXT-X-PLAYLIST-TYPE stays as upstream
    # sends it (Kick/Twitch send EVENT + ENDLIST; hls.js keys `live` on ENDLIST).
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n", start_sec


# BYTE-LEVEL MEMO for the proxy's serve path. `_long_vod_window_body` decodes the
# whole body, calls `window_playlist`, then re-encodes — and on a 2.4 MB body the
# decode alone is 1.5 ms and each `entry_count` scan 1.3 ms, which the hit path
# was still paying on top of the (now cached) window itself. Measured
# 2026-11-15, 32 000-entry body, end to end through `hls._long_vod_window_body`:
# **177.6 ms cold -> 10.65 ms repeat**; with this memo the repeat is a dict get.
#
# A `None` result is cached too, and that is the COMMON case: `windowable` lets
# every Twitch/Kick VOD through, but a playlist at or below
# `LONG_VOD_WINDOW_SEGMENTS` is served unchanged — so without this every such
# serve re-scanned the body to answer "no".
_BODY_WINDOW_CACHE: Dict[tuple, Optional[Tuple[bytes, float, int, int]]] = {}
_BODY_WINDOW_CACHE_LOCK = threading.Lock()
_BODY_WINDOW_CACHE_MAX = 16


def window_body(
    body: bytes,
    position_sec: float,
    *,
    window_sec: float = LONG_VOD_WINDOW_SEC,
    max_segments: int = LONG_VOD_WINDOW_MAX_SEGMENTS,
) -> Optional[Tuple[bytes, float, int, int]]:
    """``(windowed_bytes, start_sec, upstream_entries, served_entries)`` or None.

    None means "serve *body* exactly as it is". Memoised on the CONTENT of *body*
    plus the parameters that can change the answer, so a rotated signature (new
    bytes) and a seek (new position) both miss. Negative arm:
    `tests/test_long_vod_window_cache.py`.
    """
    key = (
        hashlib.sha256(body).hexdigest(),
        float(position_sec or 0.0),
        float(window_sec),
        int(max_segments),
    )
    with _BODY_WINDOW_CACHE_LOCK:
        if key in _BODY_WINDOW_CACHE:
            return _BODY_WINDOW_CACHE[key]
    text = body.decode("utf-8", "replace")
    window = window_playlist(
        text, position_sec, window_sec=window_sec, max_segments=max_segments
    )
    if window is None:
        result: Optional[Tuple[bytes, float, int, int]] = None
    else:
        windowed, start_sec = window
        windowed_bytes = windowed.encode("utf-8")
        result = (
            windowed_bytes,
            start_sec,
            entry_count(text),
            entry_count(windowed),
        )
    with _BODY_WINDOW_CACHE_LOCK:
        if len(_BODY_WINDOW_CACHE) >= _BODY_WINDOW_CACHE_MAX:
            _BODY_WINDOW_CACHE.clear()
        _BODY_WINDOW_CACHE[key] = result
    return result


if __name__ == "__main__":
    # Self-check: an 8 h VOD at 12.5 s per segment, as Kick serves it today.
    body = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:15",
            "#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-MAP:URI=\"init.mp4\""]
    for i in range(2_422):
        body.append("#EXTINF:12.500,")
        body.append(f"seg{i}.ts")
    body.append("#EXT-X-ENDLIST")
    source = "\n".join(body) + "\n"

    assert not is_long_vod_playlist(source.replace("#EXT-X-ENDLIST", ""))
    assert entry_count(source) == 2_422
    window, start_sec = window_playlist(source, 3600.0)
    assert start_sec == 3600.0, start_sec
    assert window.count("#EXTINF:") == 5, window.count("#EXTINF:")  # 60 s / 12.5 s
    first = window.split("#EXT-X-MEDIA-SEQUENCE:")[1].splitlines()[0]
    assert first == "288", first  # 3600 / 12.5
    assert "#EXT-X-ENDLIST" in window and "#EXT-X-PLAYLIST-TYPE:EVENT" in window
    assert window.count("#EXT-X-MAP:") == 1  # init survives the window
    assert "#EXTINF:12.500,\nseg288.ts" in window
    # Kick serves one #EXT-X-PROGRAM-DATE-TIME per fragment, before its #EXTINF:
    # the duration still comes from the entry's EXTINF, not its first line.
    stamped = source.replace(
        "#EXTINF:12.500,", "#EXT-X-PROGRAM-DATE-TIME:2026-10-27T16:59:35.174Z\n#EXTINF:12.500,"
    )
    pdt, pdt_start = window_playlist(stamped, 3600.0)
    assert pdt_start == 3600.0
    assert pdt is not None and pdt.count("#EXTINF:") == 5, pdt.count("#EXTINF:")
    assert pdt.split("#EXT-X-MEDIA-SEQUENCE:")[1].splitlines()[0] == "288"
    # Short playlist: untouched, byte for byte.
    short = "#EXTM3U\n#EXTINF:12.500,\nseg0.ts\n#EXT-X-ENDLIST\n"
    assert window_playlist(short, 0.0) is None
    # Offset-less byterange: refuse rather than mis-point bytes.
    rng = source.replace("#EXTINF:12.500,", "#EXT-X-BYTERANGE:812,\n#EXTINF:12.500,")
    assert window_playlist(rng, 3600.0) is None
    # Position past the end clamps onto the last segment.
    tail, tail_start = window_playlist(source, 99_999.0)
    assert tail is not None and "seg2421.ts" in tail
    print("long_vod_window: ok")
