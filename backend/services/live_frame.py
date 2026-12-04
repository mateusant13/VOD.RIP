"""One live JPEG per tile beat — the strip's "atualiza a cada 30 segundos".

WHY THIS EXISTS (measured 2026-11-24, built UI + this box):

* The platform thumbnail URLs CANNOT refresh on a 30 s beat. Two requests 32 s
  apart, with different `vodrip_t` cache-busters, returned BYTE-IDENTICAL
  bodies (29 846 B, same digest), and both CDNs answered the same `expires`
  for different queries:
    `static-cdn.jtvnw.net/...jpg?vodrip_t=111` and `...?vodrip_t=222`
        -> `cache-control: max-age=300`, one `expires`
    `i.ytimg.com/vi/<id>/hqdefault.jpg?...`  -> `public, max-age=300`
  The query is not part of their cache key, so the strip's 30 s tick was
  re-reading the same cached frame (owner: "as thumbnails das lives nao tao
  atualizando a cada 30 segundos").
* The only source that IS live is our own preview rung: the live status already
  carries `preview_url` (a MEDIA playlist) per entry, and its newest segment is
  the last ~2 s of the broadcast. Measured on a 480p rung: playlist 976 ms /
  14 240 B, newest segment 672 ms / 336 520 B, ffmpeg frame ~200 ms — so one
  tile costs ~1.9 s upstream and the CALLER bounds how many tiles ask at once.
* The segment is fed to ffmpeg by URL (no temp video) using the same Twitch
  Origin rule the captions worker already proves: `*.ttvnw.net` CDNs 403 any
  request carrying `Origin`, so fetches go through `live_captions._fetch`.

Security: `src` comes from the client and would otherwise be an SSRF hole
(fetch `http://127.0.0.1:...`). Only the live CDNs this app resolves streams
from are allowed, by host suffix; everything else is refused before a socket
opens.
"""

from __future__ import annotations

import hashlib
import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

from services.live_captions import _fetch, _parse_media_playlist
from services.preview._state import preview_root
from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe
from services import hidden_spawn

logger = logging.getLogger(__name__)

# The 30 s beat the owner asked for. A frame is reused for the whole bucket, so
# two tabs (or a re-render inside the same bucket) cost one decode.
BUCKET_SEC = 30
_FFMPEG_TIMEOUT_S = 12.0

# Host suffixes of the live CDNs the resolver hands us. Kick serves from
# live-video.net / kick.com; Twitch from ttvnw.net / twitch.tv; YouTube from
# googlevideo.com / ytimg.com; carriers in between use the usual HLS CDNs.
_ALLOWED_SUFFIXES = (
    ".ttvnw.net",
    ".twitch.tv",
    ".live-video.net",
    ".kick.com",
    ".googlevideo.com",
    ".ytimg.com",
    ".youtube.com",
    ".cloudfront.net",
    ".akamaized.net",
    ".akamaihd.net",
    ".llnwd.net",
    ".fastly.net",
)

# One decode in flight per source+bucket: the strip can ask twice in a bucket
# (a remount, two tabs) and the second call must join, not run a second ffmpeg.
_inflight: dict[str, threading.Event] = {}
_inflight_lock = threading.Lock()


def allowed_src(src: str) -> bool:
    """True only for an https URL on a known live CDN host."""
    try:
        u = urlparse(src)
    except ValueError:
        return False
    if u.scheme != "https" or not u.hostname:
        return False
    host = u.hostname.lower()
    return any(host == s.lstrip(".") or host.endswith(s) for s in _ALLOWED_SUFFIXES)


def _cache_dir() -> Path:
    d = preview_root() / "live_frames"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_path(src: str, bucket: int) -> Path:
    digest = hashlib.sha1(src.encode("utf-8", "replace")).hexdigest()[:16]
    return _cache_dir() / f"{digest}-{bucket}.jpg"


def _prune(keep_buckets: int = 4) -> None:
    """Best-effort: drop frames older than the last few buckets (amortised on a
    successful decode, never on a single request)."""
    try:
        cutoff = time.time() - keep_buckets * BUCKET_SEC
        for p in _cache_dir().glob("*.jpg"):
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
    except OSError:
        # Best effort: a prune that cannot delete one bucket must not stop the rest.
        logger.debug("live_frame: prune skipped a frame", exc_info=True)


def _lowest_variant_url(text: str, base_url: str) -> Optional[str]:
    """The master playlist's LOWEST-bandwidth variant, or None when the text is
    already a media playlist. Lowest bandwidth is right for a 320 px tile: the
    smallest segment and the least upstream work."""
    if "#EXT-X-STREAM-INF" not in text:
        return None
    best_bw: Optional[int] = None
    best_uri: Optional[str] = None
    lines = [ln.strip() for ln in text.splitlines()]
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        m = re.search(r"BANDWIDTH=(\d+)", line)
        bw = int(m.group(1)) if m else 1 << 30
        uri = next((ln for ln in lines[i + 1 :] if ln and not ln.startswith("#")), None)
        if uri is None:
            continue
        if best_bw is None or bw < best_bw:
            best_bw, best_uri = bw, uri
    if not best_uri:
        return None
    return best_uri if best_uri.startswith("http") else urljoin(base_url, best_uri)


def _extract_frame(segment_url: str) -> Optional[bytes]:
    try:
        ffmpeg = _resolve_ffmpeg_exe()
    except Exception:  # pragma: no cover - missing install degrades to None
        logger.warning("live frame: ffmpeg unavailable")
        return None
    from services.http_fingerprint import BROWSER_USER_AGENT

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-user_agent", BROWSER_USER_AGENT,
        "-i", segment_url,
        "-frames:v", "1",
        "-vf", "scale=320:-2",
        "-f", "mjpeg",
        "-q:v", "6",
        "pipe:1",
    ]
    try:
        proc = hidden_spawn.run(
            cmd,
            capture_output=True,
            timeout=_FFMPEG_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.info("live frame: ffmpeg failed: %s", exc)
        return None
    data = proc.stdout or b""
    if proc.returncode != 0 or not data.startswith(b"\xff\xd8"):
        logger.info(
            "live frame: ffmpeg produced no JPEG (rc=%s, %s B, %s)",
            proc.returncode,
            len(data),
            (proc.stderr or b"")[-180:].decode("utf-8", "replace"),
        )
        return None
    return data


def frame_jpeg(src: str, bucket: Optional[int] = None) -> Optional[bytes]:
    """Newest JPEG for a live preview rung, or None when nothing decoded.

    `src` is the entry's `preview_url` (a media playlist; a master is resolved
    to its lowest variant). Never raises: every failure path means "the tile
    keeps its platform thumbnail".
    """
    if not allowed_src(src):
        return None
    if bucket is None:
        bucket = int(time.time() // BUCKET_SEC)
    cached = _cache_path(src, bucket)
    try:
        if cached.is_file() and cached.stat().st_size > 1024:
            return cached.read_bytes()
    except OSError:
        logger.debug("live_frame: cached frame unreadable, serving fresh", exc_info=True)

    key = f"{src}|{bucket}"
    with _inflight_lock:
        gate = _inflight.get(key)
        if gate is None:
            gate = threading.Event()
            _inflight[key] = gate
            mine = True
        else:
            mine = False
    if not mine:
        gate.wait(timeout=_FFMPEG_TIMEOUT_S + 15.0)
        try:
            return cached.read_bytes() if cached.is_file() else None
        except OSError:
            return None

    try:
        try:
            raw = _fetch(src, {})
        except Exception as exc:  # requests errors, timeouts, HTTP status
            logger.info("live frame: playlist failed: %s", exc)
            return None
        text = raw.decode("utf-8", "replace")
        media = _lowest_variant_url(text, src)
        if media:
            try:
                text = _fetch(media, {}).decode("utf-8", "replace")
            except Exception as exc:
                logger.info("live frame: variant failed: %s", exc)
                return None
            base = media
        else:
            base = src
        segments, _is_live = _parse_media_playlist(text, base)
        if segments:
            # A fragmented MP4 segment needs the playlist's init map. Let
            # FFmpeg resolve it through the same manifest the player uses.
            target = base if "#EXT-X-MAP:" in text else segments[-1]["uri"]
        elif "<MPD" in text[:400] or text.lstrip().startswith("<?xml"):
            # YouTube live hands out a DASH manifest, not an HLS playlist, and it
            # carries no `#EXTINF` for `_parse_media_playlist` to read. ffmpeg
            # decodes the manifest itself, so the frame comes straight from it.
            target = base
        else:
            return None
        data = _extract_frame(target)
        if not data:
            return None
        try:
            cached.write_bytes(data)
            _prune()
        except OSError:
            logger.debug("live_frame: frame cache write skipped", exc_info=True)
        return data
    finally:
        with _inflight_lock:
            ev = _inflight.pop(key, None)
        if ev is not None:
            ev.set()


def _selfcheck() -> None:
    assert allowed_src("https://sae11.playlist.ttvnw.net/v1/playlist/x.m3u8")
    assert allowed_src("https://b3817.j.cloudfront.hls.ttvnw.net/v1/segment/x.ts")
    assert not allowed_src("http://127.0.0.1:7903/api/x")
    assert not allowed_src("https://169.254.169.254/latest/meta-data/")
    assert not allowed_src("file:///etc/passwd")
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=800000\nhttps://a/lo.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3000000\nhttps://a/hi.m3u8\n"
    )
    assert _lowest_variant_url(master, "https://a/master.m3u8") == "https://a/lo.m3u8"
    segs, live = _parse_media_playlist(
        "#EXTM3U\n#EXTINF:2,\na.ts\n#EXTINF:2,\nb.ts\n", "https://h/p.m3u8"
    )
    assert live and segs[-1]["uri"] == "https://h/b.ts"


_selfcheck()
