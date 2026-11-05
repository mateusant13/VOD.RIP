"""YouTube progressive-head cache: `ftyp`+`moov`+opening media on disk.

The progressive preview points a `<video>` at googlevideo and the first thing the
browser needs is the container index (`moov`). On a multi-hour VOD that index
ends at 8.4 MB (measured 2026-10-21, `k3gYX1c0wKI`), so the warm downloads the
head once and every later click answers `loadedmetadata` from disk. This module
owns that cache end to end:

* where the heads live and how they are named (`_prog_head_dir`,
  `_prog_head_paths`), their TTL and their disk budget (`_prog_head_lookup`,
  `_prog_head_enforce_budget`);
* the box walk that decides how much of the head is worth keeping
  (`_prog_head_target`) and the `Range` arithmetic that serves it
  (`_prog_head_range`);
* the warm itself (`kickoff_youtube_prog_head_warm` / `_youtube_prog_head_warm`);
* the response that splices the cached head into the live upstream
  (`_try_prog_head_proxy`).

The dependency is one-way: `session.py` imports this module, never the reverse
(`PreviewSession` is a TYPE_CHECKING import only). What the moving code needed
from the session layer — the format/variant pickers, the cookie merge, the
upstream opener, the active-height probe — arrives as the frozen
`ProgHeadDeps` bundle built by `session._prog_head_deps()`. `preview_root` comes
from `_state`, and `_prog_head_dir` / `_PROG_HEAD_MAX_BYTES` are read here, so
tests that pin the root or the budget patch THIS module.

Extracted verbatim from `services/preview/session.py` (report.md #7).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, Optional, Tuple

from services.disk_hygiene import CACHE_MIN_FREE_BYTES, cache_free_deficit
from services.preview._state import (
    _YOUTUBE_WARM_INFLIGHT,
    _YOUTUBE_WARM_LOCK,
    preview_root,
)
from services.preview.warm import _FULL_WARM_BACKOFF_SEC, _warm_bot_gate_pause_until

if TYPE_CHECKING:  # session.py imports this module; never the other way round.
    from services.preview.session import PreviewSession

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProgHeadDeps:
    """The session-layer callables the warm and proxy paths borrow.

    Every one of these lives in `session.py` above this module's place in the
    import order, so they are injected instead of imported: the only alternative
    would be `import services.preview.session` from here, which is the cycle
    this extraction exists to avoid.
    """

    resolve_stream_info: Callable[..., Tuple]
    progressive_variants: Callable[[dict], List[dict]]
    pick_variant_by_height: Callable[[List[Tuple[int, str]], int], Optional[str]]
    merge_cookies: Callable[[dict, str], dict]
    total_from_content_range: Callable[[str], Optional[int]]
    open_upstream: Callable[..., object]
    active_height: Callable[["PreviewSession"], int]


def _prog_head_dir() -> Path:
    return preview_root() / "prog_head"
# A 2 MiB head is ~20-35 s of 360p: enough for instant start + early playback.
# It is NOT enough to answer `loadedmetadata`, which is the number the person
# actually feels - see _PROG_HEAD_MAX_FILE_BYTES.
_PROG_HEAD_BYTES = 2 * 1024 * 1024
# Ceiling while chasing a leading `moov`. Measured 2026-10-21 on a 7.5 h YouTube
# VOD (k3gYX1c0wKI): ftyp 24 B, then `moov` 8,407,304 B ending at 8,407,328 —
# so a browser pointed at the raw stream cannot answer `loadedmetadata` before
# it has pulled 8.4 MB, which is 8.0 s at the 1.9 MB/s this box got through the
# app's own proxy. The fixed 2 MiB head therefore cut off 6.4 MB short of the
# index it exists to deliver, and every progressive preview paid that 8 s.
# The cap stays bounded because a `moov` in a trailer (mdat first) must NOT be
# chased: that would download the whole VOD to reach the index. In that case the
# box walk below decides immediately and the 2 MiB playback head is kept.
_PROG_HEAD_MAX_FILE_BYTES = 64 * 1024 * 1024
# Below this the head is useless for instant start; derived so a future
# _PROG_HEAD_BYTES reduction can't silently self-delete every warm.
_PROG_HEAD_MIN_BYTES = _PROG_HEAD_BYTES // 4
_PROG_HEAD_MAX_BYTES = 256 * 1024 * 1024
_PROG_HEAD_TTL_SEC = 86400
_PROG_HEAD_MIN_EVICT_AGE_SEC = 180
# Wall-clock cap for ONE head download. The per-read timeout (10, 30) only
# bounds a single recv — a CDN trickle (0.00B/s crawling, observed on this
# IP) delivers bytes often enough to never trip it and pins one of the 2
# GESTURE_WARM_EXECUTOR workers for 27+ min. The head can now be as large as a
# leading moov (8.4 MB measured) instead of a fixed 2 MiB, and the ceiling is
# 64 MB: at the 1.9 MB/s this box measured through its own proxy that is 34 s,
# with 90 s leaving room for a link ten times slower. Exceeded = the warm gives
# up (worker freed, cache miss) rather than download for minutes.
_PROG_HEAD_STALL_S = 90.0
# How long the head stream waits for a splice opened in parallel with it. The
# head itself is small (8 MB measured) and the open is a HEAD-ish round trip, so
# a splice that has not opened by then is not coming; failing beats hanging a
# response that the player is already buffering.
_PROG_HEAD_SPLICE_JOIN_S = 30.0
# Top-level boxes that may precede a leading `moov` without meaning "the index
# is a trailer". Anything else (mdat in particular) settles the question at once.
_PROG_HEAD_PRELUDE_BOXES = (b"ftyp", b"styp", b"free", b"skip", b"wide")


def _prog_head_target(buf: bytes) -> Tuple[Optional[int], bool]:
    """How many leading bytes a browser needs before it can answer `loadedmetadata`.

    Returns ``(end_of_leading_moov, decided)``:

    * ``(N, True)``  — the leading boxes end with a complete `moov` at byte N.
      Everything before N is what the player must have before first frame.
    * ``(None, True)`` — a box other than the prelude appears first (`mdat`), so
      the index is a trailer. Chasing it would mean downloading the whole VOD,
      so the caller stops at the small playback head instead.
    * ``(None, False)`` — the prefix is still inside a box; read more.

    Pure on purpose: the warm loop below makes a network decision from it, and a
    wrong answer here either truncates the index it exists to deliver (the bug
    measured on 2026-10-21) or downloads gigabytes to reach a trailer.
    """
    off = 0
    while True:
        if off + 8 > len(buf):
            return None, False
        size = int.from_bytes(buf[off : off + 4], "big")
        box = buf[off + 4 : off + 8]
        header = 8
        if size == 1:
            if off + 16 > len(buf):
                return None, False
            size = int.from_bytes(buf[off + 8 : off + 16], "big")
            header = 16
        elif size == 0:
            # "box runs to EOF" - no usable index to bound the head with.
            return None, True
        if size < header:
            return None, True
        end = off + size
        if box == b"moov":
            if end > len(buf):
                return None, False
            return end, True
        if box not in _PROG_HEAD_PRELUDE_BOXES:
            return None, True
        if end > len(buf):
            return None, False
        off = end


def _prog_head_paths(video_id: str, height: int) -> Tuple[Path, Path]:
    base = _prog_head_dir() / f"{video_id}_{height}"
    return base.with_suffix(".bin"), base.with_suffix(".json")


def _prog_head_index_complete(video_id: str, height: int) -> bool:
    """True when the cached head carries the verdict on where the index ends.

    A head written before the box walk existed has no ``index_end`` key: it was
    truncated at a fixed 2 MiB and cannot be told apart from a complete one by
    size alone. Those heads are re-warmed instead of trusted, which is how the
    already-cached (and already-truncated) set upgrades itself instead of asking
    every click to wait for the TTL to expire.
    """
    _bin_path, meta_path = _prog_head_paths(video_id, height)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    return "index_end" in meta


def _prog_head_lookup(video_id: str, height: int) -> Optional[Tuple[Path, int]]:
    bin_path, meta_path = _prog_head_paths(video_id, height)
    try:
        if not bin_path.is_file() or not meta_path.is_file():
            return None
        if time.time() - bin_path.stat().st_mtime > _PROG_HEAD_TTL_SEC:
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        total = int(meta.get("total") or 0)
        if total <= 0 or bin_path.stat().st_size < _PROG_HEAD_MIN_BYTES:
            return None
        return bin_path, total
    except Exception:
        return None


def _prog_head_enforce_budget() -> None:
    """Age-graced LRU trim of the warm tier, shrunk by the volume's free-space
    deficit: the flat 256 MiB budget cannot see that the data volume is nearly
    full, so below CACHE_MIN_FREE_BYTES the same eviction must reclaim the
    difference. The grace window (files younger than _PROG_HEAD_MIN_EVICT_AGE_SEC
    are never candidates) is the existing "a click may be reading this right
    now" predicate and is untouched."""
    try:
        max_bytes = _PROG_HEAD_MAX_BYTES
        deficit = cache_free_deficit(_prog_head_dir())
        if deficit:
            max_bytes = max(0, _PROG_HEAD_MAX_BYTES - deficit)
            logger.warning(
                "prog head: only %.1fGB free on %s (floor %.1fGB) — shrinking "
                "the warm budget to %.1fMB",
                (CACHE_MIN_FREE_BYTES - deficit) / 2**30,
                _prog_head_dir().anchor or _prog_head_dir(),
                CACHE_MIN_FREE_BYTES / 2**30,
                max_bytes / 1e6,
            )
        cutoff = time.time() - _PROG_HEAD_MIN_EVICT_AGE_SEC
        files = [
            p
            for p in _prog_head_dir().glob("*.bin")
            if p.is_file() and p.stat().st_mtime <= cutoff
        ]
        if not files:
            return
        total = sum(p.stat().st_size for p in files)
        if total <= max_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files:
            if total <= max_bytes:
                break
            size = p.stat().st_size
            p.unlink(missing_ok=True)
            p.with_suffix(".json").unlink(missing_ok=True)
            total -= size
    except Exception:
        logger.debug("session: swallowed in a best-effort path", exc_info=True)


def kickoff_youtube_prog_head_warm(
    url: str,
    prefer_height: int,
    deps: ProgHeadDeps,
) -> None:
    """Background: download the head (ftyp+moov+opening media) of the muxed
    progressive tier so the browser's canplay path reads from disk."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id((url or "").strip())
    if not vid:
        return
    if _prog_head_lookup(vid, prefer_height) and _prog_head_index_complete(
        vid, prefer_height
    ):
        return
    key = f"proghead:{vid}:{prefer_height}"
    with _YOUTUBE_WARM_LOCK:
        if key in _YOUTUBE_WARM_INFLIGHT:
            return
        done = threading.Event()
        _YOUTUBE_WARM_INFLIGHT[key] = done

    def _run() -> None:
        from deps import WARM_WORK_SEMAPHORE
        if time.monotonic() < _warm_bot_gate_pause_until:
            return
        try:
            with WARM_WORK_SEMAPHORE:
                _youtube_prog_head_warm(
                    url, vid, prefer_height=prefer_height, deps=deps
                )
        finally:
            with _YOUTUBE_WARM_LOCK:
                ev = _YOUTUBE_WARM_INFLIGHT.pop(key, None)
            if ev is not None:
                ev.set()

    from deps import GESTURE_WARM_EXECUTOR

    GESTURE_WARM_EXECUTOR.submit(_run)


def _youtube_prog_head_warm(
    url: str, vid: str, prefer_height: int, deps: ProgHeadDeps
) -> bool:
    try:
        _raw, headers, _platform, variant_formats, kind, yt_info = (
            deps.resolve_stream_info(url, prefer_height=prefer_height)
        )
    except Exception as exc:
        from services.ytdlp_hls import _youtube_soft_neg_error

        if _youtube_soft_neg_error(exc):
            global _warm_bot_gate_pause_until
            if time.monotonic() >= _warm_bot_gate_pause_until:
                _warm_bot_gate_pause_until = time.monotonic() + _FULL_WARM_BACKOFF_SEC
                logger.warning(f"YouTube bot-gate detected; warm paused {int(_FULL_WARM_BACKOFF_SEC // 3600)}h")
        logger.debug("prog head warm resolve failed %s: %s", vid, exc)
        return False
    from services.youtube_innertube import _dedupe_youtube_formats

    merged = _dedupe_youtube_formats((yt_info or {}).get("formats") or [])
    muxed = deps.progressive_variants({"formats": merged})
    if not muxed:
        logger.info(
            "prog head warm: %s no muxed tier (info=%s merged=%d)",
            vid, "yes" if yt_info else "no", len(merged),
        )
        return False
    prog_url = deps.pick_variant_by_height(
        [(int(f.get("height") or 0), f.get("url") or "") for f in muxed],
        prefer_height,
    )
    if not prog_url:
        logger.info("prog head warm: %s no prog url at h=%d", vid, prefer_height)
        return False
    # Key the cache by the PICKED tier's real height, not the requested one:
    # _try_prog_head_proxy looks up by session_active_height (the tier actually
    # being played). Keying by request (360) while the only muxed tier is 640
    # made every click miss the warm cache and re-fetch the moov upstream (~3s).
    picked_height = next(
        (int(f.get("height") or 0) for f in muxed if (f.get("url") or "") == prog_url),
        prefer_height,
    )
    mux_hdrs = deps.merge_cookies(headers or {}, url)
    bin_path, meta_path = _prog_head_paths(vid, picked_height or prefer_height)
    # Free-space floor: the head is up to _PROG_HEAD_MAX_FILE_BYTES of a volume
    # the warm tier shares with the prefetch cache and the live preview. Below
    # the floor the warm refuses to GROW the tier (the grace-graced trim below
    # already ran on the previous warm) rather than download bytes the disk
    # does not have. Refusal, not failure: the next click simply goes upstream.
    deficit = cache_free_deficit(_prog_head_dir())
    if deficit:
        logger.warning(
            "prog head warm: refusing to grow the cache — only %.1fGB free on "
            "%s (floor %.1fGB); %s goes upstream",
            (CACHE_MIN_FREE_BYTES - deficit) / 2**30,
            _prog_head_dir().anchor or _prog_head_dir(),
            CACHE_MIN_FREE_BYTES / 2**30,
            vid,
        )
        _prog_head_enforce_budget()
        return False
    tmp = bin_path.with_suffix(".part")
    try:
        from curl_cffi import requests as cffi_requests

        _prog_head_dir().mkdir(parents=True, exist_ok=True)
        # Open-ended range: how much of it we keep is decided by the box walk
        # below, not by a fixed byte count (see _PROG_HEAD_MAX_FILE_BYTES).
        resp = cffi_requests.get(
            prog_url,
            headers={**mux_hdrs, "Range": "bytes=0-"},
            impersonate="chrome",
            stream=True,
            timeout=(10, 30),
        )
        try:
            if resp.status_code not in (200, 206):
                logger.info("prog head warm: %s upstream HTTP %s", vid, resp.status_code)
                return False
            total = deps.total_from_content_range(
                resp.headers.get("Content-Range", "")
            ) or 0
            written = 0
            # Bytes kept for the box walk. Bounded by the moov end (or by
            # _PROG_HEAD_BYTES once the walk says the index is a trailer), never
            # by the whole response: iter_content is drained only as far as the
            # decision needs.
            head = bytearray()
            target: Optional[int] = None
            decided = False
            stall_deadline = time.monotonic() + _PROG_HEAD_STALL_S
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=262144):
                    if not chunk:
                        break
                    if time.monotonic() > stall_deadline:
                        logger.info(
                            "prog head warm: %s stalled >%.0fs at %d bytes, aborting",
                            vid, _PROG_HEAD_STALL_S, written,
                        )
                        break
                    fh.write(chunk)
                    written += len(chunk)
                    if not decided:
                        head.extend(chunk)
                        target, decided = _prog_head_target(bytes(head))
                        if decided and target is None:
                            # Index is a trailer: keep the playback head only.
                            head = bytearray()
                    if decided:
                        need = target if target is not None else _PROG_HEAD_BYTES
                        if written >= need:
                            break
                    elif written >= _PROG_HEAD_MAX_FILE_BYTES:
                        logger.info(
                            "prog head warm: %s no leading moov in %d bytes — "
                            "keeping the playback head",
                            vid, written,
                        )
                        break
        finally:
            try:
                resp.close()
            except OSError:
                logger.debug("session: swallowed in a best-effort path", exc_info=True)
        if written < _PROG_HEAD_MIN_BYTES or not total:
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, bin_path)
        meta = {"total": total, "ts": time.time()}
        if decided:
            # The verdict, not just the bytes: `index_end` is the byte after the
            # leading moov (or 0 when the index is a trailer, so the head is the
            # playback head by design). Its ABSENCE means the walk did not
            # finish, and _prog_head_index_complete() re-warms those.
            meta["index_end"] = int(target or 0)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        _prog_head_enforce_budget()
        logger.info(
            "prog head warm: %s h=%d bytes=%d%s",
            vid,
            picked_height or prefer_height,
            written,
            f" (leading moov ends at {target})" if target else " (playback head only)",
        )
        return True
    except Exception as exc:
        logger.info("prog head warm failed %s: %s", vid, exc)
        tmp.unlink(missing_ok=True)
        return False


def _prog_head_range(
    range_header: Optional[str], head_len: int, total: int
) -> Optional[Tuple[int, int]]:
    """Resolve (start, end) for a head-spliced response, or None when the
    request lies entirely beyond the cached head (plain upstream path)."""
    start = 0
    end = total - 1
    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
        if not m:
            return None
        start = int(m.group(1))
        if m.group(2):
            end = min(end, int(m.group(2)))
    if start >= head_len or end < start:
        return None
    return start, end
assert _prog_head_range(None, 100, 1000) == (0, 999)
assert _prog_head_range("bytes=0-", 100, 1000) == (0, 999)
assert _prog_head_range("bytes=50-149", 100, 1000) == (50, 149)
assert _prog_head_range("bytes=50-5000", 100, 1000) == (50, 999)  # clamp to EOF
assert _prog_head_range("bytes=100-", 100, 1000) is None  # beyond head → upstream
assert _prog_head_range("bytes=500-100", 100, 1000) is None  # empty range
assert _prog_head_range("nonsense", 100, 1000) is None


def _try_prog_head_proxy(
    session: PreviewSession,
    range_header: Optional[str],
    deps: ProgHeadDeps,
) -> Optional[Tuple[Callable[[], object], str, dict, int, Callable[[], None]]]:
    """Serve the request's cached-head portion from disk, splicing the upstream
    for anything beyond. Returns None when no usable head cache exists."""
    from services.youtube_innertube import extract_video_id

    vid = extract_video_id(session.vod_url or "")
    if not vid:
        return None
    height = deps.active_height(session) or int(session.prefer_height or 360)
    found = _prog_head_lookup(vid, height)
    if not found:
        return None
    bin_path, total = found
    head_len = bin_path.stat().st_size
    bounds = _prog_head_range(range_header, head_len, total)
    if bounds is None:
        return None  # beyond the cached head — plain upstream path
    start, end = bounds

    def _generate():
        head_end = min(end, head_len - 1)
        remaining = head_end - start + 1
        # Measured 2026-10-21 (VOD k3gYX1c0wKI, 8.02 MB leading moov): the cached
        # head left the disk at 8.0 MB/s, and the FIRST byte past it cost 3.2 s —
        # a fresh mid-file range against googlevideo. The player had been reading
        # ahead, so that open landed inside the buffering window as a freeze
        # right after the cached head. Opening it WHILE the head is streaming
        # costs nothing on the first byte (a thread, not a wait) and removes the
        # stall from the splice point.
        splice_from = head_len if end >= head_len else None
        holder: dict = {}
        opener = None
        cancelled = threading.Event()
        if splice_from is not None:
            def _open_splice() -> None:
                try:
                    resp = deps.open_upstream(
                        session,
                        session.entry_url,
                        f"bytes={splice_from}-{'' if end == total - 1 else end}",
                    )
                    if cancelled.is_set():
                        try:
                            resp.close()
                        except OSError:
                            logger.debug("session: swallowed in a best-effort path", exc_info=True)
                        return
                    holder["resp"] = resp
                except Exception as exc:  # noqa: BLE001 — surfaced at the splice
                    holder["error"] = exc

            opener = threading.Thread(
                target=_open_splice, name="prog-head-splice", daemon=True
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

            opener.join(timeout=_PROG_HEAD_SPLICE_JOIN_S)
            resp = holder.get("resp")
            if resp is None:
                err = holder.get("error")
                if err is not None:
                    raise err
                raise RuntimeError("preview upstream splice did not open in time")
            # Wall-clock watchdog — same stall bound as segment fetches — AND a
            # BYTE BUDGET. The splice opens an upstream range and forwards what
            # comes back; when the upstream honours the range loosely (or answers
            # 200 with the whole body) the response carried MORE bytes than the
            # Content-Length we declared, and uvicorn raised
            # `RuntimeError: Response content longer than Content-Length`
            # mid-stream - the player then saw a truncated/garbled body (measured
            # 2026-10-31 in the dev stack's own traceback). The declared length is
            # the contract, so the generator enforces it.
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
    hdrs = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Range": f"bytes {start}-{end}/{total}",
        "Content-Length": str(end - start + 1),
    }
    if not range_header and start == 0 and end == total - 1:
        status = 200
        hdrs.pop("Content-Range", None)
    return _generate, "video/mp4", hdrs, status, lambda: None
# Import-time self-check: a missing prog-head must read as a miss. The root
# resolver now touches settings/deps (unreachable mid-import) — pin the root
# to the temp dir for the check only.
_orig_preview_root = preview_root
preview_root = lambda: Path(os.environ.get("TEMP") or "/tmp")  # type: ignore[assignment]
try:
    assert _prog_head_lookup("__none__", 360) is None
finally:
    preview_root = _orig_preview_root
