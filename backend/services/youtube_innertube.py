"""Fast YouTube preview/info via InnerTube multi-client fallback (~400ms vs ~3s yt-dlp)."""
from __future__ import annotations

import logging
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Optional
from urllib.parse import parse_qs, urljoin, urlparse

import requests

from services.http_body import body_text
from services.youtube_fingerprint import youtube_http_headers

logger = logging.getLogger(__name__)

import os


_INNERTUBE_PLAYER_URL = (
    "https://www.youtube.com/youtubei/v1/player"
    "?key=AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
)
_STREAM_HEADERS = youtube_http_headers(
    extra={"Referer": "https://www.youtube.com/", "Origin": "https://www.youtube.com"},
)
_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)")
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_VIDEO_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{11}$")
_CONNECT_TIMEOUT_SEC = 0.9
_READ_TIMEOUT_PLAYER_SEC = 2.0
_READ_TIMEOUT_MANIFEST_SEC = 8.0
_TV_TIMEOUT_SEC = 1.1
_RACE_TIMEOUT_SEC = 2.5
_PREVIEW_INNERTUBE_READ_SEC = 1.5
_PREVIEW_INNERTUBE_RACE_SEC = 2.0
# The publish-date backfill is metadata, not playback: a preview keeps whatever
# lands inside this wall bound and moves on. Measured 2026-10-19 — an unbounded
# backfill put ~2.7 s inside a 4.6 s cold click while the race itself took 250 ms.
_PREVIEW_CREATED_AT_WALL_SEC = 1.0
# The clients a LIVE probe races (2026-11-01). A live badge/preview needs ONE
# live answer, not the full itag table, and the table is what costs the seconds:
# measured on @gaules (live, vid Pu7xsoh-K6k) the 9-profile race spent 1 788 ms
# while ANDROID alone answered live in 249-298 ms with 6 HLS rungs
# (144..1080). Racing these three answered live in 289-380 ms warm / 1 612 ms
# on the first shot of a process. A miss falls through to the normal chain, so
# narrowing the table here can never deny an answer the full table can give.
_LIVE_FAST_CLIENTS: tuple[str, ...] = ("ANDROID", "ANDROID_VR", "VISIONOS")

if TYPE_CHECKING:
    from services.youtube_session import YouTubeSession

FailureKind = Literal["ok", "retry", "fatal"]


# --- adaptive rate governor (predictive, in front of yt_gate) ---------------
# InnerTube is where YouTube rate-limits us, and the app never saw a Helix
# header or a quota header to key off — every signal is a reactive bot wall
# after the fact. So the budget is learned from our own history and enforced
# HERE, at the one /player POST, which is 100% of InnerTube egress.
#
# The pacing sleep deliberately does NOT live at the POST. A single
# ``innertube_extract_info`` races every client profile in parallel under a
# ``_RACE_TIMEOUT_SEC`` (2.5s) wall, so a thread that slept up to
# ``MAX_AUTO_WAIT_S`` (30s) inside ``_player_request`` would blow the race
# budget and turn pacing into a guaranteed extract miss. Pacing therefore
# happens ONCE at the entry point, before the race starts, where a background
# caller is genuinely queueing rather than racing a socket; metering happens
# per real POST, which is what the limiter actually counts.


def _governor_admit(source: str, kind: str) -> None:
    """Meter one InnerTube request against the learned YouTube budget.

    Consumes exactly one token from the caller's pool and learns the trip rate.
    Never sleeps and never raises: the AUTO/USER split is enforced here (AUTO
    cannot hold more than 0.70x the ceiling, so background work structurally
    cannot spend the on-demand reserve), and a USER caller is never made to
    wait. Advisory only — a dry pool slows us down, it never fails a fetch.
    """
    try:
        from services.rate_budget import acquire

        acquire("youtube", source, kind=kind)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 — the governor is advisory, never a new failure mode
        logger.debug("rate_budget: admission check failed", exc_info=True)


def _governor_pace(source: str, kind: str) -> None:
    """Pace one whole extract against the budget. Only AUTO ever waits.

    Uses ``backoff_seconds`` (advisory, consumes no token) so the wait cannot
    double-count against the per-POST metering in ``_governor_admit``. The
    wait is bounded by ``MAX_AUTO_WAIT_S`` and we proceed afterwards, so an
    exhausted budget delays ingest; it never turns a metadata call into a
    failure. A USER caller returns immediately — on-demand work is never made
    to queue behind background work.
    """
    try:
        from services.rate_budget import MAX_AUTO_WAIT_S, backoff_seconds

        if str(source or "").strip().lower() != "auto":
            return
        # The owner outranks the archive. While a click is in flight, an AUTO
        # extract waits for a quiet moment instead of starting another TLS
        # handshake + POST (measured 2026-10-20: eight innerTube threads doing
        # exactly that, GIL included, while a preview click waited). Bounded so
        # background ingest still advances when the app is merely left open.
        from services.user_activity import wait_until_idle

        wait_until_idle(max_wait_s=10.0)
        wait = min(MAX_AUTO_WAIT_S, backoff_seconds("youtube", "auto"))
        if wait > 0:
            logger.debug("rate_budget: pacing YouTube %s for %.1fs (AUTO pool dry)", kind, wait)
            time.sleep(wait)
    except Exception:  # noqa: BLE001 - advisory only, never a new failure mode
        logger.debug("rate_budget: pacing check failed", exc_info=True)


def _governor_note_limit(status: Optional[int], source: str, kind: str) -> None:
    """Fold a real InnerTube limit response into the learned ceiling.

    This is the YouTube half of the governor's learning loop: the event drops
    the ceiling immediately, and ``yt_gate`` stays the reactive freeze that
    stops us hammering during the fallout. Both halves never raise.
    """
    try:
        from services.rate_budget import note_limit

        note_limit("youtube", kind=kind, status=status, source=source)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 — instrumentation must never break a fetch
        logger.debug("rate_budget: note_limit failed", exc_info=True)


@dataclass(frozen=True)
class _ClientProfile:
    name: str
    context: dict[str, Any]
    headers: dict[str, str]


# InnerTube client matrix — pinned to yt-dlp master INNERTUBE_CLIENTS
# (_base.py, verified against the installed 2026.08.19). These versions ARE the
# product: the race/merge machinery below is client-agnostic, so this table is
# the only place YouTube's per-client gating is tracked. Frozen builds cannot
# self-heal through yt-dlp updates, so drift here is permanent once shipped.
#
# ANDROID_VR keeps master's 1.65.10 but is demoted to LEGACY-FALLBACK position
# in every order below. yt-dlp dropped it from its default clients in 2026.08.19
# and its own note reads "Since 2026.08.17, ALL formats (including live HLS and
# itag 18) are 403'd with version 1.65.10". It still answers from a clean IP
# today — that is the trap: a load-bearing dependency on it fails silently
# server-side, with no code change and no test failure to point at.
_CLIENT_PROFILES: tuple[_ClientProfile, ...] = (
    _ClientProfile(
        "TVHTML5",
        {
            "clientName": "TVHTML5",
            "clientVersion": "7.20260707.07.00",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (ChromiumStylePlatform) Cobalt/25.lts.30.1034943-gold"
                " (unlike Gecko), Unknown_TV_Unknown_0/Unknown (Unknown, Unknown)"
            ),
        },
    ),
    _ClientProfile(
        "MWEB",
        {
            "clientName": "MWEB",
            "clientVersion": "2.20260708.05.00",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (iPad; CPU OS 16_7_10 like Mac OS X)"
                " AppleWebKit/605.1.15 (KHTML, like Gecko)"
                " Version/16.6 Mobile/15E148 Safari/604.1,gzip(gfe)"
            ),
        },
    ),
    _ClientProfile(
        "ANDROID",
        {
            "clientName": "ANDROID",
            "clientVersion": "21.26.364",
            "androidSdkVersion": 30,
            "osName": "Android",
            "osVersion": "11",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "com.google.android.youtube/21.26.364"
                " (Linux; U; Android 11) gzip"
            ),
        },
    ),
    _ClientProfile(
        # Legacy fallback (last in every order) — see the note above.
        # yt-dlp also warns: '"Made for kids" videos aren't available with
        # this client'.
        "ANDROID_VR",
        {
            "clientName": "ANDROID_VR",
            "clientVersion": "1.65.10",
            "deviceMake": "Oculus",
            "deviceModel": "Quest 3",
            "osName": "Android",
            "osVersion": "12L",
            "androidSdkVersion": 32,
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "com.google.android.apps.youtube.vr.oculus/1.65.10"
                " (Linux; U; Android 12L; eureka-user Build/SQ3A.220605.009.A1) gzip"
            ),
        },
    ),
    _ClientProfile(
        "IOS",
        {
            "clientName": "IOS",
            "clientVersion": "21.26.4",
            "deviceMake": "Apple",
            "deviceModel": "iPhone16,2",
            "osName": "iPhone",
            "osVersion": "18.3.2.22D82",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "com.google.ios.youtube/21.26.4"
                " (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"
            ),
        },
    ),
    _ClientProfile(
        # yt-dlp's current default anonymous client (_DEFAULT_CLIENTS =
        # ('visionos', 'web')) — token-free HLS on a datacenter IP.
        # '"Made for kids" videos aren't available with this client'.
        "VISIONOS",
        {
            "clientName": "VISIONOS",
            "clientVersion": "1.02",
            "deviceMake": "Apple",
            "deviceModel": "RealityDevice17,1",
            "osName": "visionOS",
            "osVersion": "26.5.23O471",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3)"
                " AppleWebKit/605.1.15 (KHTML, like Gecko)"
                " Version/26.0 Safari/605.1.15"
            ),
        },
    ),
    _ClientProfile(
        "WEB",
        {
            "clientName": "WEB",
            "clientVersion": "2.20260708.00.00",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                " AppleWebKit/537.36 (KHTML, like Gecko)"
                " Chrome/131.0.0.0 Safari/537.36"
            ),
        },
    ),
    _ClientProfile(
        # Same clientName/version as WEB — the Safari UA is the whole point.
        # yt-dlp note: 'Since 2026.07, HLS formats are only returned with some
        # logged-in or "trusted" sessions'.
        "WEB_SAFARI",
        {
            "clientName": "WEB",
            "clientVersion": "2.20260708.00.00",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
                " AppleWebKit/605.1.15 (KHTML, like Gecko)"
                " Version/15.5 Safari/605.1.15,gzip(gfe)"
            ),
        },
    ),
    _ClientProfile(
        # Embed-only client (head of yt-dlp _DEFAULT_AUTHED_CLIENTS). Sends
        # clientScreen=EMBED — see _enrich_client_context. Reachable for
        # embeddable videos where the watch-page clients are POT-gated.
        "WEB_EMBEDDED",
        {
            "clientName": "WEB_EMBEDDED_PLAYER",
            "clientVersion": "2.20260708.00.00",
            "hl": "en",
            "gl": "US",
        },
        {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                " AppleWebKit/537.36 (KHTML, like Gecko)"
                " Chrome/131.0.0.0 Safari/537.36"
            ),
        },
    ),
)

_PROFILE_BY_NAME = {p.name: p for p in _CLIENT_PROFILES}

# Probe order for the parallel race and the sequential merge collector.
# Token-free clients that actually return streams from a datacenter IP lead
# (IOS/VISIONOS give HLS, ANDROID gives muxed 360p + the adaptive ladder);
# TVHTML5/MWEB/WEB are POT-gated anonymously but win with cookies;
# WEB_EMBEDDED and ANDROID_VR are the last-resort fallbacks.
_CLIENT_ORDER: tuple[str, ...] = (
    "WEB_SAFARI",
    "IOS",
    "VISIONOS",
    "ANDROID",
    "TVHTML5",
    "MWEB",
    "WEB",
    "WEB_EMBEDDED",
    "ANDROID_VR",
)

# Anonymous muxed-360p ladder (innertube_extract_360p_anonymous). Only clients
# that return a progressive itag-18 tier without cookies/POT belong here —
# measured live: ANDROID 21.26.364 -> progressive [360] + 29 adaptive,
# IOS/VISIONOS -> HLS/adaptive only, WEB/TVHTML5/MWEB -> gated.
_ANON_360P_ORDER: tuple[str, ...] = ("ANDROID", "ANDROID_VR")
# Anonymous clients that answer a VOD with a real HLS master
# (``streamingData.hlsManifestUrl``) instead of DASH-only ladders.
#
# Measured 2026-11-01 on this box, per profile, for a DASH-only video
# (dQw4w9WgXcQ - its muxed progressive URL answers 403):
#   VISIONOS  ok  1 389 ms  hlsManifestUrl=True
#   IOS       ok  2 733 ms  hlsManifestUrl=True
#   ANDROID   ok  3 557 ms  hlsManifestUrl=False
#   ANDROID_VR ok 3 305 ms  hlsManifestUrl=False
# The HLS master then served 34 848 B in 537 ms and its first variant playlist
# 49 060 B in 729 ms, segments included - anonymously, with no PO token and no
# n-signature. That is the whole difference between a mux (`wait_mux 1 831 ->
# mux_ready 8 242 ms`, 24 969 ms observed) and a playlist the player can attach
# to in one round trip.
_ANON_HLS_ORDER: tuple[str, ...] = ("VISIONOS", "IOS")


_ANON_SERVE_VERDICT: dict[str, tuple[float, bool]] = {}
_ANON_SERVE_VERDICT_TTL_SEC = 600.0
_ANON_SERVE_VERDICT_LOCK = threading.Lock()


def _anon_verdict_get(vid: str) -> Optional[bool]:
    with _ANON_SERVE_VERDICT_LOCK:
        hit = _ANON_SERVE_VERDICT.get(vid)
    if not hit:
        return None
    stamp, ok = hit
    if time.monotonic() - stamp > _ANON_SERVE_VERDICT_TTL_SEC:
        with _ANON_SERVE_VERDICT_LOCK:
            _ANON_SERVE_VERDICT.pop(vid, None)
        return None
    return ok


def _anon_verdict_put(vid: str, ok: bool) -> None:
    with _ANON_SERVE_VERDICT_LOCK:
        _ANON_SERVE_VERDICT[vid] = (time.monotonic(), ok)
        if len(_ANON_SERVE_VERDICT) > 256:
            oldest = min(_ANON_SERVE_VERDICT.items(), key=lambda kv: kv[1][0])[0]
            _ANON_SERVE_VERDICT.pop(oldest, None)


def anon_answer_serves_bytes(info: dict[str, Any], timeout: float = 1.5) -> bool:
    """Does this ladder answer's muxed URL actually return media?

    `False` means YouTube answered with a NON-2xx status: a refusal that was
    OBSERVED. Anything inconclusive (timeout, DNS, reset) answers `True` - the
    caller uses this to cancel a working lane, so it must never act on doubt.

    The anonymous ladder builds googlevideo URLs itself: no PO token and no
    ``n=`` signature. YouTube ACCEPTS those for some clients and 403s them
    outright for others, and the 403 is invisible until the browser asks - the
    session then sits at readyState 0 with one 403 in the log ("NO MEDIA").

    Measured 2026-10-31 on this box: ``innertube_extract_360p_anonymous`` fell
    through to ANDROID_VR and returned a ``c=ANDROID_VR`` URL with no ``n=``;
    googlevideo answered **403 in 60-80 ms** for it, while a yt-dlp extract of
    the same video minted ``c=WEB&n=...`` and answered **206**. The ladder's own
    docstring assumes "no signing is required for the itag=18 path" - that is
    no longer true, so the answer has to be PROVEN before it is trusted.

    One range request for a single byte: ~60-150 ms on the healthy path, and it
    warms the connection the player is about to use anyway.
    """
    formats = (info or {}).get("formats") or []
    url = ""
    for fmt in formats:
        if fmt.get("acodec") in ("none", None) or fmt.get("vcodec") in ("none", None):
            continue
        url = fmt.get("url") or ""
        if url:
            break
    if not url:
        # A DASH-only answer (video-only formats plus `_preview_audio_format`)
        # is a legitimate shape the window-HLS mux plays, and its URLs carry the
        # same signature requirement as any other. Prove the first URL there is
        # rather than declaring the whole lane unusable: refusing it here makes
        # every click on such a video pay the slower yt-dlp lane.
        for fmt in formats:
            url = fmt.get("url") or ""
            if url:
                break
    if not url:
        return False
    # Only a googlevideo URL carries the signature requirement this check exists
    # for. A CDN/muxed file has nothing to prove, and probing it would add a
    # round trip to a lane that is already correct.
    if "googlevideo" not in url:
        return True
    # The verdict is cached per URL, NOT per video. The ladder walks clients
    # (`_ANON_360P_ORDER`) and every client builds a DIFFERENT URL for the same
    # video, so a per-video key would both poison the next client's fallback
    # with the previous client's 403 and let a `True` earned by one URL vouch
    # for an unproven one. Same URL inside ten minutes: free.
    known = _anon_verdict_get(url)
    if known is not None:
        return known
    headers = dict((info or {}).get("http_headers") or {})
    headers["Range"] = "bytes=0-0"
    try:
        # The repo mandates `services.http_opener` for outbound requests: a raw
        # urlopen here was caught twice by py-spy holding the GIL inside
        # `ssl._load_windows_store_certs`.
        from services import http_opener

        req = urllib.request.Request(
            url, headers={k: v for k, v in headers.items() if isinstance(v, str)}
        )
        with http_opener.open_url(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            head = resp.read(7)
            # `headers` is not guaranteed by the opener contract: a wrapper (and
            # this module's own test fake) may return a response without it, and
            # `resp.headers.get` then raised INSIDE the try below - which the
            # `except Exception: unproven` arm swallowed, so the proof answered
            # the benefit of the doubt, NEVER cached its verdict (measured: the
            # same URL was re-probed on every call) and could not spot a
            # playlist dressed as media. Read it defensively; an absent header
            # is "no content type", not a failed proof.
            _hdrs = getattr(resp, "headers", None) or {}
            ctype = ((_hdrs.get("Content-Type") if hasattr(_hdrs, "get") else None) or "").lower()
            ok = status in (200, 206)
            # A 200 IS NOT PROOF OF MEDIA (2026-10-31). One muxed tier of the
            # card's video answered 200 with `application/vnd.apple.mpegurl` and
            # a body starting `#EXTM3U`; the session was then built as
            # kind=progressive and the player received a PLAYLIST as its MP4 -
            # 1 KB twice and never a frame (card arm 10 988 ms / NO MEDIA on the
            # owner's instance). The proof has to look at WHAT came back.
            if ok and ("mpegurl" in ctype or head.startswith(b"#EXTM3U")):
                logger.info(
                    "ladder URL returns a PLAYLIST, not media (ctype=%s): %s",
                    ctype or "-",
                    url[:80],
                )
                ok = False
    except urllib.error.HTTPError as exc:
        # An OBSERVED refusal: the CDN answered, and the answer was no. This is
        # the case the proof exists for (403 `c=ANDROID_VR` with no `n=`, while
        # the yt-dlp-minted `c=WEB&n=...` answered 206 for the same video).
        #
        # ONE REFUSAL IS NOT THE VERDICT. Measured 2026-11-22 on this box: a
        # single freshly signed googlevideo URL answered 403 on its first
        # attempt and 206 on the next eleven. Acting on the first answer made
        # `progressive-first declined: the muxed URL was REFUSED` fire on a
        # playable URL, so the click fell back to the window-HLS lane and paid
        # an extra extract (measured: `open→playable=4391 ms` on a 360p row
        # whose progressive file was serving bytes). The same rule as
        # `preview.proxy`: reopen the SAME url once before believing a refusal.
        logger.info("anonymous ladder URL REFUSED: HTTP %s (reopening once)", exc.code)
        try:
            req2 = urllib.request.Request(
                url, headers={k: v for k, v in headers.items() if isinstance(v, str)}
            )
            with http_opener.open_url(req2, timeout=timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                head = resp.read(7)
                _hdrs = getattr(resp, "headers", None) or {}
                ctype = ((_hdrs.get("Content-Type") if hasattr(_hdrs, "get") else None) or "").lower()
                ok = status in (200, 206) and not (
                    "mpegurl" in ctype or head.startswith(b"#EXTM3U")
                )
            logger.info("anonymous ladder reopen answered %s: ok=%s", status, ok)
        except urllib.error.HTTPError as exc2:
            # A SECOND observed refusal is the verdict. This arm is why the
            # reopen must distinguish a refusal from a blip: an `except Exception`
            # here read the reopen's own HTTPError as "unproven" and answered
            # `True` for a URL that refused twice.
            logger.info(
                "anonymous ladder URL refused twice (HTTP %s, then %s): dead",
                exc.code,
                exc2.code,
            )
            _anon_verdict_put(url, False)
            return False
        except Exception as exc2:  # noqa: BLE001 - a blip is not a refusal
            logger.info(
                "anonymous ladder URL refused once (HTTP %s), reopen failed (%s) - unproven",
                exc.code,
                str(exc2)[:60],
            )
            # NOT CACHED as "healthy": an unproven URL gets the benefit of the
            # doubt (the caller only cancels a lane on a proven refusal), but a
            # later call must re-probe rather than inherit this doubt.
            return True
        if ok:
            _anon_verdict_put(url, True)
            return True
        # REFUSED TWICE: that is an observed answer, and it is the verdict.
        logger.info("anonymous ladder URL refused twice: dead")
        _anon_verdict_put(url, False)
        return False
    except Exception as exc:  # noqa: BLE001 - a blip is not a refusal
        # A TIMEOUT or a DNS failure proves nothing about the URL: the caller
        # only acts on a REFUSAL it actually saw, so an unproven answer is
        # given the benefit of the doubt and left to the player. Refusing here
        # would turn a transient blip into "this preview cannot work".
        logger.info("anonymous ladder URL not fetchable (unproven): %s", str(exc)[:80])
        return True
    _anon_verdict_put(url, ok)
    return ok


def extract_video_id(url: str) -> Optional[str]:
    """Pull an 11-char YouTube video id from a URL or bare id."""
    raw = (url or "").strip()
    if _VIDEO_ID_RE.fullmatch(raw):
        return raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().replace("www.", "")
    if host == "youtu.be":
        vid = parsed.path.strip("/").split("/")[0]
        return vid if _VIDEO_ID_RE.fullmatch(vid) else None
    if host in ("youtube.com", "m.youtube.com", "music.youtube.com"):
        qs = parse_qs(parsed.query)
        if qs.get("v"):
            vid = qs["v"][0]
            return vid if _VIDEO_ID_RE.fullmatch(vid) else None
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed"):
            vid = parts[1]
            return vid if _VIDEO_ID_RE.fullmatch(vid) else None
    return None


def canonical_youtube_watch_url(url: str) -> Optional[str]:
    """One watch URL per video id — warm/cache/dedup must not split shorts vs watch."""
    vid = extract_video_id(url)
    if not vid:
        return None
    return f"https://www.youtube.com/watch?v={vid}"


def youtube_watch_url_to_key(url: str) -> Optional[str]:
    """Return a canonical cache key for a YouTube URL, or None for non-video URLs."""
    return extract_video_id(url)


def _parse_hls_variants(master_text: str, master_url: str) -> list[dict[str, Any]]:
    """Turn an HLS master playlist into yt-dlp-shaped format entries."""
    formats: list[dict[str, Any]] = []
    lines = master_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            res_m = _RESOLUTION_RE.search(line)
            bw_m = _BANDWIDTH_RE.search(line)
            height = int(res_m.group(2)) if res_m else 0
            width = int(res_m.group(1)) if res_m else 0
            bandwidth = int(bw_m.group(1)) if bw_m else 0
            if i + 1 < len(lines):
                uri = lines[i + 1].strip()
                if uri and not uri.startswith("#"):
                    formats.append({
                        "format_id": f"hls-{height or len(formats)}",
                        "url": urljoin(master_url, uri),
                        "protocol": "m3u8_native",
                        "ext": "mp4",
                        "height": height,
                        "width": width,
                        "tbr": (bandwidth / 1000.0) if bandwidth else None,
                        "vcodec": "avc1",
                        "acodec": "mp4a",
                        "http_headers": dict(_STREAM_HEADERS),
                    })
                    i += 2
                    continue
        i += 1
    formats.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
    return formats


def _is_sabr_stream_url(url: str) -> bool:
    """YouTube SABR (serverAbrStreamingUrl) returns vnd.yt-ump protobuf — not MP4/HLS."""
    return bool(url) and "sabr" in url.lower()


def _formats_from_streaming_progressive(streaming: dict[str, Any]) -> list[dict[str, Any]]:
    """Muxed progressive URLs from streamingData.formats (e.g. ANDROID_VR itag 18)."""
    formats: list[dict[str, Any]] = []
    for fmt in streaming.get("formats") or []:
        if not isinstance(fmt, dict):
            # YouTube occasionally returns null entries (partial/bot-gated JSON) —
            # a crash here silently kills the anon fast path for the video.
            continue
        url = (fmt.get("url") or "").strip()
        if not url or _is_sabr_stream_url(url):
            continue
        mime = (fmt.get("mimeType") or "").lower()
        if "video" not in mime:
            continue
        if not any(c in mime for c in ("mp4a", "opus", "audio")):
            continue
        itag = fmt.get("itag")
        height = int(fmt.get("height") or 0)
        width = int(fmt.get("width") or 0)
        bitrate = fmt.get("bitrate") or fmt.get("averageBitrate") or 0
        formats.append({
            "format_id": f"progressive-{itag or len(formats)}",
            "url": url,
            "protocol": "https",
            "ext": "mp4",
            "height": height,
            "width": width,
            "tbr": (int(bitrate) / 1000.0) if bitrate else None,
            "vcodec": "avc1",
            "acodec": "mp4a",
            "http_headers": dict(_STREAM_HEADERS),
        })
    formats.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
    return formats


# `codecs="..."` prefix -> the family name the rest of the codebase tests for
# (`str.startswith`). Ordered longest-first inside a family so `avc3` is not
# swallowed by `avc1` and `vp09` is reported as vp9.
_CODEC_FAMILIES: tuple[tuple[str, str], ...] = (
    ("avc1", "avc1"),
    ("avc3", "avc1"),
    ("hev1", "hevc"),
    ("hvc1", "hevc"),
    ("av01", "av01"),
    ("vp09", "vp9"),
    ("vp9", "vp9"),
    ("vp08", "vp8"),
    ("vp8", "vp8"),
    ("mp4a", "mp4a"),
    ("opus", "opus"),
    ("vorbis", "vorbis"),
)


def _codecs_from_mime(mime: str) -> tuple[str, str]:
    """Infer vcodec/acodec from a YouTube mimeType string.

    The family comes from the `codecs="..."` parameter when the mime carries one.
    MEASURED 2026-11-10: this function answered `avc1` for EVERY video mime, so a
    144p AV1 row (`video/mp4; codecs="av01.0.05M.08"`, itag 394) was indistinguishable
    from H.264 - `_dash_video_needs_transcode` never saw an `av01` it tests for,
    and `prog_head.dash_pair` picked that tier as if a `-c copy` would work (the
    mux then produced a file with no readable `moov`).
    Unknown families keep the historical default (video -> avc1, audio -> mp4a):
    a mime that says nothing about codecs must not lose its old answer.
    """
    m = (mime or "").lower()
    vcodec = "none"
    acodec = "none"
    codecs = ""
    marker = 'codecs="'
    at = m.find(marker)
    if at >= 0:
        end = m.find('"', at + len(marker))
        codecs = m[at + len(marker): end if end >= 0 else len(m)]
    for token in [t.strip() for t in codecs.split(",") if t.strip()]:
        family = next((name for prefix, name in _CODEC_FAMILIES
                       if token.startswith(prefix)), "")
        if not family:
            continue
        if family in ("mp4a", "opus", "vorbis"):
            acodec = family
        else:
            vcodec = family
    if "video" in m:
        if vcodec == "none":
            vcodec = "avc1"
    if acodec == "none":
        if "mp4a" in m or "opus" in m:
            acodec = "mp4a" if "mp4a" in m else "opus"
        elif "audio" in m and "video" not in m:
            acodec = "mp4a"
    return vcodec, acodec


def _format_from_raw_adaptive(raw: dict, *, audio_only: bool = False) -> dict[str, Any]:
    url = (raw.get("url") or "").strip()
    mime = raw.get("mimeType") or ""
    vcodec, acodec = _codecs_from_mime(mime)
    if audio_only:
        vcodec = "none"
    itag = raw.get("itag")
    height = int(raw.get("height") or 0)
    width = int(raw.get("width") or 0)
    bitrate = raw.get("bitrate") or raw.get("averageBitrate") or 0
    fid = f"audio-{itag}" if audio_only else f"adaptive-{itag or len(url)}"
    return {
        "format_id": fid,
        "url": url,
        "protocol": "https",
        "ext": "m4a" if audio_only else "mp4",
        "height": height,
        "width": width,
        "tbr": (int(bitrate) / 1000.0) if bitrate else None,
        "vcodec": vcodec,
        "acodec": acodec,
        "http_headers": dict(_STREAM_HEADERS),
    }


def _audio_acont(raw_or_url) -> str:
    """The `acont=` marker YouTube stamps on a stream URL ("original", "dubbed-auto")."""
    url = raw_or_url if isinstance(raw_or_url, str) else str(
        (raw_or_url or {}).get("url") or ""
    )
    if "acont" not in url:
        return ""
    for sep in ("acont=", "acont%3D"):
        idx = url.find(sep)
        if idx >= 0:
            tail = url[idx + len(sep):]
            return tail.split("&")[0].split(":")[0].split("%")[0].strip().lower()
    return ""


def _is_auto_dubbed_audio(raw: dict) -> bool:
    """YouTube ships dub tracks beside the original — never treat one as the original.

    Measured 2026-11-08 (`watch?v=qwujrEgoPk4`): the original pt-BR track is
    61.4 kbps and the English auto-dub is 78.7 kbit/s, so a bitrate-ordered pick
    plays the dub (the owner's "youtube ta iniciando com dublagem EM ESPANHOL").
    Three markers say which is which; all three are checked here.
    """
    if raw.get("isAutoDubbed") is True:
        return True
    track = raw.get("audioTrack") if isinstance(raw.get("audioTrack"), dict) else {}
    if track.get("isAutoDubbed") is True or track.get("is_auto_dubbed") is True:
        return True
    name = f"{track.get('displayName') or ''} {track.get('id') or ''}".lower()
    if "dub" in name or "auto-translated" in name:
        return True
    return _audio_acont(raw) == "dubbed-auto"


def _is_original_audio(raw: dict) -> bool:
    track = raw.get("audioTrack") if isinstance(raw.get("audioTrack"), dict) else {}
    name = str(track.get("displayName") or "").lower()
    return (
        "original" in name
        or _audio_acont(raw) == "original"
        or track.get("audioIsDefault") is True and not _is_auto_dubbed_audio(raw)
    )


def _pick_best_audio_format(streaming: dict[str, Any]) -> Optional[dict[str, Any]]:
    best_orig: Optional[dict[str, Any]] = None
    best_orig_br = -1
    best_any: Optional[dict[str, Any]] = None
    best_any_br = -1
    for raw in streaming.get("adaptiveFormats") or []:
        mime = (raw.get("mimeType") or "").lower()
        if "audio" not in mime or "video" in mime:
            continue
        url = (raw.get("url") or "").strip()
        if not url or _is_sabr_stream_url(url):
            continue
        br = int(raw.get("bitrate") or raw.get("averageBitrate") or 0)
        fmt = _format_from_raw_adaptive(raw, audio_only=True)
        if _is_auto_dubbed_audio(raw):
            if br > best_any_br:
                best_any_br = br
                best_any = fmt
        elif _is_original_audio(raw):
            # The ORIGINAL wins even when a dub is bigger: a dubbed preview is
            # a wrong preview, and the dub is usually the higher bitrate.
            if br > best_orig_br:
                best_orig_br = br
                best_orig = fmt
        elif br > best_orig_br:
            best_orig_br = br
            best_orig = fmt
    return best_orig or best_any


def _formats_from_player_streaming(data: dict) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]], Optional[str]]:
    """Extract all usable formats + best audio + hls master URL from player response."""
    streaming = data.get("streamingData") or {}
    out: list[dict[str, Any]] = []
    out.extend(_formats_from_streaming_progressive(streaming))
    out.extend(_streaming_url_formats(streaming))
    adaptive = _formats_from_adaptive(streaming)
    out.extend(adaptive)
    audio = _pick_best_audio_format(streaming)
    hls = (streaming.get("hlsManifestUrl") or "").strip() or None
    return out, audio, hls


def _dedupe_youtube_formats(formats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per height — prefer muxed/HLS over video-only DASH."""
    by_height: dict[int, dict[str, Any]] = {}
    extras: list[dict[str, Any]] = []

    def _score(fmt: dict) -> tuple[int, int, int, int]:
        muxed = fmt.get("acodec") not in ("none", None)
        proto = (fmt.get("protocol") or "").lower()
        hls = proto in ("m3u8", "m3u8_native", "m3u8_ffmpeg") or fmt.get("format_id") == "hls-master"
        url = (fmt.get("url") or "").lower()
        webm = "mime=video%2fwebm" in url or "mime=video/webm" in url
        # A DUBBED PROGRESSIVE STREAM IS A WRONG PREVIEW. A muxed format carries
        # its own audio, so when YouTube stamps `acont=dubbed-auto` on one, the
        # player would speak the dub for the whole video (owner report
        # 2026-11-08). Rank the original above an unmarked track, and both
        # above a dub, whatever their bitrate.
        acont = _audio_acont(fmt)
        audio_tier = 2 if acont == "original" else 0 if acont == "dubbed-auto" else 1
        return (
            audio_tier,
            2 if hls else 1 if muxed else 0,
            0 if webm else 1,
            int(fmt.get("tbr") or 0),
        )

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        url = (fmt.get("url") or "").strip()
        if not url or _is_sabr_stream_url(url):
            continue
        height = int(fmt.get("height") or 0)
        if height <= 0:
            if (fmt.get("format_id") or "") == "hls-master":
                extras.append(fmt)
            continue
        prev = by_height.get(height)
        if prev is None or _score(fmt) > _score(prev):
            by_height[height] = fmt
    merged = sorted(by_height.values(), key=lambda f: int(f.get("height") or 0), reverse=True)
    return extras + merged


def _formats_from_adaptive(streaming: dict[str, Any]) -> list[dict[str, Any]]:
    """Build yt-dlp-shaped formats from streamingData.adaptiveFormats (DASH/mp4)."""
    formats: list[dict[str, Any]] = []
    for fmt in streaming.get("adaptiveFormats") or []:
        if not isinstance(fmt, dict):
            continue
        url = fmt.get("url") or ""
        if not url:
            continue
        mime = (fmt.get("mimeType") or "").lower()
        if "video" not in mime and "mpegurl" not in mime:
            continue
        height = int(fmt.get("height") or 0)
        width = int(fmt.get("width") or 0)
        vcodec, acodec = _codecs_from_mime(fmt.get("mimeType") or "")
        if "mpegurl" in mime or ".m3u8" in url:
            protocol = "m3u8_native"
            ext = "mp4"
        else:
            protocol = "https"
            ext = "mp4"
        bitrate = fmt.get("bitrate") or fmt.get("averageBitrate") or 0
        formats.append({
            "format_id": f"adaptive-{fmt.get('itag') or len(formats)}",
            "url": url,
            "protocol": protocol,
            "ext": ext,
            "height": height,
            "width": width,
            "tbr": (int(bitrate) / 1000.0) if bitrate else None,
            "vcodec": vcodec,
            "acodec": acodec,
            "http_headers": dict(_STREAM_HEADERS),
        })
    formats.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
    return formats


def _format_from_streaming_url(url: str, format_id: str, *, height: int = 0) -> dict[str, Any]:
    """Single HLS master or muxed ABR URL from streamingData."""
    lower = url.lower()
    if ".m3u8" in lower or "/api/manifest/hls" in lower or "mpegurl" in lower:
        protocol = "m3u8_native"
    else:
        protocol = "https"
    return {
        "format_id": format_id,
        "url": url,
        "protocol": protocol,
        "ext": "mp4",
        "height": height,
        "width": 0,
        "vcodec": "avc1",
        "acodec": "mp4a",
        "http_headers": dict(_STREAM_HEADERS),
    }


def _streaming_url_formats(streaming: dict[str, Any]) -> list[dict[str, Any]]:
    """HLS master only — serverAbrStreamingUrl is SABR (not proxyable as MP4)."""
    out: list[dict[str, Any]] = []
    hls = (streaming.get("hlsManifestUrl") or "").strip()
    if hls:
        out.append(_format_from_streaming_url(hls, "hls-master"))
    return out


# Last non-OK playability per video — lets callers turn a generic
# "all clients exhausted" into the real reason ("Video unavailable").
# Aggregated deterministically across the parallel probe race: any
# definitive-fatal probe wins; else any soft probe wins (see
# _record_playability). bounded FIFO; only the last ~256 videos
# tracked. Upgrade path: per-attempt return value plumbing through
# _race_profiles.
_LAST_PLAYABILITY: dict[str, tuple[str, str, str]] = {}
# When each record was written (time.monotonic), keyed the same way and evicted
# with it. A record is only usable as evidence about a URL while it is fresh:
# the reader (youtube_diag.structured_playability) is classifying a failure
# that just happened, so a ten-minute-old record must not relabel a different
# error. monotonic, not wall clock: a clock step must not make a fresh record
# look stale.
_PLAYABILITY_AT: dict[str, float] = {}


def _record_playability(
    video_id: Optional[str], status: Optional[str], reason: Optional[str], kind: str
) -> None:
    """Aggregate per-probe playability verdicts deterministically.

    Probes race across every client in _CLIENT_ORDER in parallel and can
    disagree — a bot-gated WEB probe reports 'Video unavailable' while ANDROID
    plays the same video.
    The old last-writer-wins storage made the verdict probe-order-dependent.
    Rule: any definitive-fatal probe wins; else any soft ('retry') probe
    wins; 'ok' is never recorded here (callers only pass non-ok). The stored
    (status, reason) is the first at the winning severity; a later fatal
    probe refreshes it so user messages stay fresh.
    """
    if not video_id:
        return
    if len(_LAST_PLAYABILITY) > 256:
        _oldest = next(iter(_LAST_PLAYABILITY))
        _LAST_PLAYABILITY.pop(_oldest, None)
        _PLAYABILITY_AT.pop(_oldest, None)
    prev = _LAST_PLAYABILITY.get(video_id)
    if prev is None:
        _LAST_PLAYABILITY[video_id] = (status or "", reason or "", kind)
        _PLAYABILITY_AT[video_id] = time.monotonic()
        return
    _prev_status, _prev_reason, prev_kind = prev
    if kind == "fatal" and prev_kind != "fatal":
        # Definitive beats soft — upgrade and carry the fatal probe's message.
        _LAST_PLAYABILITY[video_id] = (status or "", reason or "", "fatal")
        _PLAYABILITY_AT[video_id] = time.monotonic()
    # A soft probe never downgrades a stored fatal (and equal severities keep
    # the first record — deterministic).


def innertube_last_playability(video_id: Optional[str]) -> tuple[str, str, str]:
    """(status, reason, kind) of the last non-OK playability for a video, or blanks."""
    if not video_id:
        return ("", "", "")
    return _LAST_PLAYABILITY.get(video_id) or ("", "", "")


def innertube_playability_verdict(
    video_id: Optional[str], *, max_age_s: float = 300.0
) -> Optional[tuple[str, str, str]]:
    """(kind, status, reason) of a RECENT playability record, or None.

    Unlike innertube_last_playability this refuses to answer when there is no
    record, when the record is older than max_age_s, or when the kind is
    something other than "fatal"/"retry". A caller that turns this into a
    user-facing status code must not be handed a guess.

    "kind" is the locale-independent half of the record and the reason this
    function exists: the reason string is YouTube's own text, and a dead video
    answers "Este video nao esta disponivel" in pt-BR, which matches no phrase
    in the English table in services/youtube_diag.py. Measured 2026-10-11: that
    turned a dead video into a hard HTTP 500 with a retry message.
    """
    if not video_id:
        return None
    rec = _LAST_PLAYABILITY.get(video_id)
    if rec is None:
        return None
    if rec[2] not in ("fatal", "retry"):
        return None
    at = _PLAYABILITY_AT.get(video_id)
    if at is None or (time.monotonic() - at) > max_age_s:
        return None
    return (rec[2], rec[0], rec[1])


def _classify_http(status_code: int) -> FailureKind:
    if status_code in (403, 429, 500, 502, 503, 504):
        return "retry"
    if status_code == 404:
        return "fatal"
    return "ok"


# Transient gate markers — the video is fine, YouTube wants proof (sign-in /
# bot check / consent). These respond with the same generic "Video
# unavailable" reason as dead videos, but other clients, cookies, or POT can
# still play them, so they MUST classify SOFT (retryable).
_SOFT_PLAYABILITY_MARKERS = (
    "sign in to confirm",  # "Sign in to confirm you're not a bot"
    "confirm you're not",
    "not a bot",
    "confirm your age",    # soft age gate — sign-in satisfies it
    "age-gate",
    "consent",
    "playback on other websites has been disabled by the video owner",
)

# Definitive "video is gone / hard-blocked" markers — retrying other clients
# or yt-dlp cannot recover these.
_DEFINITIVE_PLAYABILITY_MARKERS = (
    "removed by the uploader",
    "video removed",
    "this video has been removed",
    "removed",
    "private",
    "members only",
    "join this channel",
    "deleted",
    "no longer available",
    "age-restricted",
    "not available in your country",
    "not available in this country",
    "not available in your region",
    "not available in your location",
)


def _classify_playability(status: Optional[str], reason: Optional[str]) -> FailureKind:
    if not status or status == "OK":
        return "ok"
    reason_l = (reason or "").lower()
    # Transient gates first — a gate reason wins even when it also carries
    # the generic "unavailable" wording the dead-video cases share.
    if any(k in reason_l for k in _SOFT_PLAYABILITY_MARKERS):
        return "retry"
    # Permanently gone / hard-blocked — retrying other clients or yt-dlp just
    # burns 15-30s. Checked before the LOGIN_REQUIRED soft rule so a private
    # or members-only video stays fatal regardless of status.
    if any(k in reason_l for k in _DEFINITIVE_PLAYABILITY_MARKERS):
        return "fatal"
    if status == "LOGIN_REQUIRED":
        # Plain sign-in gate with no bot/consent/definitive markers — soft.
        return "retry"
    if status == "LIVE_STREAM_OFFLINE":
        return "fatal"
    # "ERROR" is AMBIGUOUS and the bare phrase "This video is unavailable" does
    # not disambiguate it. Measured 2026-10-12 on this box: the warm lane logged
    #   cold preview resolve failed for UU6Rrs6y6Ec  after 25.3s: This video is unavailable
    #   cold preview resolve failed for 26he4HN565U after 26.3s: This video is unavailable
    #   cold preview resolve failed for jNQXAC9IVRw after 25.3s: This video is unavailable
    # while the click path resolved the SAME three videos in 953 / 4,296 / 5,688 ms
    # (UU6Rrs6y6Ec even answered anonymously in 953 ms). A bot-gated request
    # returns ERROR with exactly this wording, so branding it definitive made
    # _record_playability (any fatal probe wins, never downgraded) mark a live
    # video dead for the life of the process, abort the warm, and leave every
    # click paying a full cold resolve.
    #
    # Nothing is lost by falling through: _DEFINITIVE_PLAYABILITY_MARKERS above
    # already carries every wording a genuinely dead video uses — "removed by the
    # uploader", "video removed", "this video has been removed", "private",
    # "members only", "deleted", "no longer available", age and region blocks.
    # A truly removed video still returns fatal there, one branch earlier.
    if status in ("ERROR", "UNPLAYABLE", "CONTENT_CHECK_REQUIRED"):
        return "retry"
    return "retry"


def _merge_headers(profile: _ClientProfile, session: Optional["YouTubeSession"]) -> dict[str, str]:
    headers = dict(_STREAM_HEADERS)
    headers.update(profile.headers)
    headers["X-Youtube-Client-Name"] = str(profile.context.get("clientName", ""))
    headers["X-Youtube-Client-Version"] = str(profile.context.get("clientVersion", ""))
    if session and session.cookie_header:
        headers["Cookie"] = session.cookie_header
    return headers


def _enrich_client_context(client: dict[str, Any], profile_name: str) -> dict[str, Any]:
    out = dict(client)
    # omit hl/gl — forced en/US triggers translated titles and auto-dubbed audio
    out.pop("hl", None)
    out.pop("gl", None)
    # WEB_EMBEDDED_PLAYER only plays with the embed screen; every other client
    # here is a watch-page client.
    out["clientScreen"] = "EMBED" if profile_name == "WEB_EMBEDDED" else "WATCH"
    out["utcOffsetMinutes"] = -180
    return out


def _profiles_for_session(session: Optional["YouTubeSession"]) -> tuple[_ClientProfile, ...]:
    """WEB_SAFARI HLS first, then mobile/TV fallbacks, legacy clients last."""
    return tuple(_PROFILE_BY_NAME[n] for n in _CLIENT_ORDER if n in _PROFILE_BY_NAME)


def _player_body(
    video_id: str,
    profile: _ClientProfile,
    session: Optional["YouTubeSession"],
) -> dict[str, Any]:
    client = _enrich_client_context(dict(profile.context), profile.name)
    if session and session.visitor_data:
        client["visitorData"] = session.visitor_data
    body: dict[str, Any] = {
        "context": {"client": client},
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
        "playbackContext": {
            "contentPlaybackContext": {
                "html5Preference": "HTML5_PREF_WANTS",
                "signatureTimestamp": 0,
            },
        },
    }
    _pid_raw = (os.environ.get("YOUTUBE_INNERTUBE_PLAYER_ID") or "").strip()
    if _pid_raw:
        _pid = _pid_raw.split(",")[0].strip()
        if _pid:
            body["playbackContext"]["contentPlaybackContext"]["signatureTimestamp"] = (
                int(_pid) if _pid.isdigit() else _pid
            )
    if session and session.po_token:
        body["serviceIntegrityDimensions"] = {"poToken": session.po_token}
    return body


def _http_for(session: Optional["YouTubeSession"]) -> requests.Session:
    from services.youtube_session import http_session_for

    return http_session_for(session)


def _player_request(
    video_id: str,
    profile: _ClientProfile,
    read_timeout: float,
    session: Optional["YouTubeSession"] = None,
    http: Optional[requests.Session] = None,
    source: str = "auto",
) -> tuple[Optional[dict], int, FailureKind]:
    body = _player_body(video_id, profile, session)
    headers = _merge_headers(profile, session)
    client = http or _http_for(session)
    timeout = (_CONNECT_TIMEOUT_SEC, read_timeout)
    # Meter this POST against the learned budget. No sleep here — see the
    # module note above: the client race owns a 2.5s wall it must not lose.
    _governor_admit(source, "innertube_player")
    try:
        resp = client.post(
            _INNERTUBE_PLAYER_URL,
            json=body,
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        logger.debug("InnerTube %s network error %s: %s", profile.name, video_id, exc)
        return None, 0, "retry"

    http_kind = _classify_http(resp.status_code)
    if http_kind != "ok":
        logger.debug(
            "InnerTube %s HTTP %s for %s", profile.name, resp.status_code, video_id,
        )
        if resp.status_code == 429:
            _governor_note_limit(429, source, "innertube_player")
        return None, resp.status_code, http_kind

    try:
        data = resp.json()
    except ValueError as exc:
        logger.debug("InnerTube %s bad JSON %s: %s", profile.name, video_id, exc)
        return None, resp.status_code, "retry"

    play = data.get("playabilityStatus") or {}
    pb_kind = _classify_playability(play.get("status"), play.get("reason"))
    if pb_kind != "ok":
        _record_playability(video_id, play.get("status"), play.get("reason"), pb_kind)
        logger.debug(
            "InnerTube %s playability %s (%s) for %s",
            profile.name, play.get("status"), play.get("reason"), video_id,
        )
        return data, resp.status_code, pb_kind

    streaming = data.get("streamingData") or {}
    if (
        not streaming.get("hlsManifestUrl")
        and not streaming.get("adaptiveFormats")
        and not streaming.get("formats")
    ):
        logger.debug("InnerTube %s missing streamingData for %s", profile.name, video_id)
        return data, resp.status_code, "retry"

    return data, resp.status_code, "ok"


def _created_at_from_player_data(data: dict) -> Optional[str]:
    """Publish/upload date from player microformat (not in videoDetails)."""
    from datetime import datetime, timezone

    micro = (data.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    for key in ("publishDate", "uploadDate"):
        raw = micro.get(key)
        if not raw:
            continue
        s = str(raw).strip()
        if not s:
            continue
        if re.match(r"^\d{8}$", s):
            try:
                return datetime.strptime(s, "%Y%m%d").replace(tzinfo=timezone.utc).isoformat()
            except ValueError:
                continue
        if re.match(r"^\d{4}-\d{2}-\d{2}", s):
            if "T" in s:
                try:
                    norm = s.replace("Z", "+00:00")
                    dt = datetime.fromisoformat(norm)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt.astimezone(timezone.utc).isoformat()
                except ValueError:
                    logger.debug("youtube_innertube: swallowed in a best-effort path", exc_info=True)
            return f"{s}T00:00:00+00:00"
    return None


def _language_from_player_data(data: dict) -> Optional[str]:
    """Audio language of a player response (≈ Data API defaultAudioLanguage).

    The player response has no defaultAudioLanguage field; the audio track
    language lives on captionTracks entries whose vssId is 'a.<lang>'
    (auto-dubbed/translated tracks are 'a.<lang>.<kind>' — skipped). When no
    audio track is listed, the first caption track's languageCode is the
    closest proxy. Returns a lowercase ISO-ish code or None."""
    caps = (data.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}
    tracks = caps.get("captionTracks") or []
    for t in tracks:
        vss = str(t.get("vssId") or "")
        if vss.startswith("a.") and "." not in vss[len("a."):]:
            code = t.get("languageCode")
            if code is not None:
                value = str(code).strip().lower()
                if value:
                    return value
    for t in tracks:
        code = t.get("languageCode")
        if code is not None:
            value = str(code).strip().lower()
            if value:
                return value
    return None


def _info_from_player_data(
    data: dict,
    video_id: str,
    master_text: Optional[str],
    master_url: Optional[str],
    adaptive_formats: Optional[list[dict[str, Any]]] = None,
) -> Optional[dict]:
    formats: list[dict[str, Any]] = []
    if master_text and master_url:
        formats = _parse_hls_variants(master_text, master_url)
    elif master_url and not master_text:
        formats = [_format_from_streaming_url(master_url, "hls-master")]
    if not formats and adaptive_formats:
        formats = _dedupe_youtube_formats(adaptive_formats)
    if not formats:
        return None

    details = data.get("videoDetails") or {}
    thumbs = details.get("thumbnail", {}).get("thumbnails") or []
    thumb = thumbs[-1].get("url") if thumbs else None
    length = details.get("lengthSeconds")
    try:
        duration = int(length) if length is not None else None
    except (TypeError, ValueError):
        duration = None

    views = details.get("viewCount")
    try:
        view_count = int(views) if views is not None else None
    except (TypeError, ValueError):
        view_count = None

    created_at = _created_at_from_player_data(data)
    upload_date = None
    if created_at and len(created_at) >= 10 and created_at[4] == "-":
        upload_date = created_at[:10].replace("-", "")

    micro = (data.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    lbd = micro.get("liveBroadcastDetails") or {}
    # TWO DIFFERENT QUESTIONS, and the preview paid for conflating them.
    # `isLiveContent` means "this video IS OR WAS a stream" — an archived
    # broadcast carries it forever (measured 2026-11-07 on a finished NASA
    # stream, `25JEQqgv5I4`: `isLive=None`, `isLiveContent=True`,
    # `lengthSeconds='32957'`), while a broadcast happening right now carries
    # `isLive=True` and `lengthSeconds='0'` (measured on `jiua2V9q9V0`).
    # Reporting the first as `is_live` made every recorded stream look live to
    # the preview, which then trimmed a finished recording to its last 20
    # segments. `was_live` is what a finished broadcast IS.
    live_now = bool(details.get("isLive") is True or lbd.get("isLiveNow") is True)
    ever_live = bool(live_now or details.get("isLiveContent"))
    is_live = live_now
    live_status = "is_live" if live_now else ("was_live" if ever_live else None)

    return {
        "id": video_id,
        "title": details.get("title"),
        "duration": duration,
        "uploader": details.get("author"),
        "channel": details.get("author"),
        "view_count": view_count,
        "created_at": created_at,
        "upload_date": upload_date,
        "thumbnail": thumb,
        "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
        "extractor": "youtube",
        "formats": formats,
        "channel_id": details.get("channelId") or "",
        "http_headers": dict(_STREAM_HEADERS),
        "is_live": is_live,
        "live_status": live_status,
        # WS-3 platform clue: audio language from the caption track list.
        "language": _language_from_player_data(data),
    }


def _resolve_profile(
    video_id: str,
    profile: _ClientProfile,
    session: Optional["YouTubeSession"],
    read_timeout: float,
    source: str = "auto",
) -> Optional[dict[str, Any]]:
    http = _http_for(session)
    data, _status, kind = _player_request(
        video_id, profile, read_timeout, session=session, http=http, source=source,
    )
    if kind == "fatal" or kind != "ok" or not data:
        return None

    streaming = data.get("streamingData") or {}
    master_url = streaming.get("hlsManifestUrl")
    progressive = _formats_from_streaming_progressive(streaming)
    adaptive = _formats_from_adaptive(streaming)
    url_formats = _streaming_url_formats(streaming)
    audio = _pick_best_audio_format(streaming)

    def _info(*args, **kwargs):
        """_info_from_player_data + the best audio-only format attached.

        The audio format is NOT in ``adaptive`` (it is skipped there) — it is
        carried as ``_preview_audio_format`` so DASH video-only tiers can be
        muxed with audio downstream (window-HLS). Without it, a fast profile
        win collapses the preview to the sole muxed 360p tier.
        """
        info = _info_from_player_data(*args, **kwargs)
        if info and audio:
            info["_preview_audio_format"] = audio
        return info

    if master_url:
        manifest_headers = _merge_headers(profile, session)
        try:
            manifest = http.get(
                master_url,
                headers=manifest_headers,
                timeout=(_CONNECT_TIMEOUT_SEC, _READ_TIMEOUT_MANIFEST_SEC),
            )
            if manifest.status_code in (403, 429):
                logger.debug(
                    "InnerTube %s manifest HTTP %s for %s",
                    profile.name, manifest.status_code, video_id,
                )
            else:
                manifest.raise_for_status()
                info = _info(
                    data, video_id, body_text(manifest), master_url, adaptive_formats=adaptive,
                )
                if info:
                    logger.debug("InnerTube %s HLS succeeded for %s", profile.name, video_id)
                    return info
        except requests.RequestException as exc:
            logger.debug(
                "InnerTube %s manifest fetch failed %s: %s", profile.name, video_id, exc,
            )
        # Manifest text fetch failed — still expose master URL for HLS preview (muxed + seekable).
        info = _info(
            data,
            video_id,
            None,
            master_url,
            adaptive_formats=url_formats or adaptive,
        )
        if info:
            logger.debug("InnerTube %s HLS master URL (unparsed) for %s", profile.name, video_id)
            return info

    if progressive:
        # Muxed progressive MP4s (e.g. ANDROID_VR itag 18) + the adaptive DASH
        # ladder — the muxed 360p tier plays instantly while the adaptive
        # heights (up to 1080p) stay selectable via DASH mux.
        info = _info(
            data, video_id, None, None, adaptive_formats=progressive + adaptive,
        )
        if info:
            logger.debug("InnerTube %s progressive formats for %s", profile.name, video_id)
            return info

    if url_formats:
        info = _info(
            data, video_id, None, None, adaptive_formats=url_formats + adaptive,
        )
        if info:
            logger.debug("InnerTube %s streaming URL formats for %s", profile.name, video_id)
            return info

    if adaptive:
        info = _info(data, video_id, None, None, adaptive_formats=adaptive)
        if info:
            logger.debug("InnerTube %s adaptiveFormats succeeded for %s", profile.name, video_id)
            return info

    return None


# Reused pools. Building one per CALL was the measured thread churn: every
# `_race_profiles` built an executor sized to the profile table, so one live
# resolve created and destroyed 9 OS threads and the live API showed 150
# DISTINCT thread ids in 6.3 s (`watcher profile <pid>`, 76 alive at once)
# while it burned 11 s of CPU in an 18 s window. The work per slot is short
# (a player request is 250-2000 ms) but it is not rare, so the threads live for
# the process lifetime instead of the call.
#
# Sizing: one race needs len(_CLIENT_ORDER) slots, and the caller side already
# bounds how many races are in flight (routers/live.py runs at most 3 channel
# fetches at once, plus a preview arm). A pool of exactly the profile count
# would make a second concurrent race queue behind the first race's reads and
# then miss its own wall_timeout — a denial of an answer the old per-call pool
# could always give — so the pool carries that caller-side ceiling.
_RACE_CONCURRENCY = 4
_RACE_POOL = ThreadPoolExecutor(
    max_workers=len(_CLIENT_ORDER) * _RACE_CONCURRENCY,
    thread_name_prefix="innertube",
)
# Publish-date backfill: a metadata request that a preview abandons after
# `wall_timeout`. Same reasoning, and 4 slots because an abandoned call keeps
# running to its own read_timeout (2.5 s) after the click has moved on.
_META_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="yt-created")


def _race_profiles(
    profiles: tuple[_ClientProfile, ...],
    video_id: str,
    session: Optional["YouTubeSession"],
    read_timeout: float,
    wall_timeout: float,
    source: str = "auto",
) -> Optional[dict[str, Any]]:
    if not profiles:
        return None
    if len(profiles) == 1:
        return _resolve_profile(video_id, profiles[0], session, read_timeout, source)

    winner: Optional[dict[str, Any]] = None
    futures = {
        _RACE_POOL.submit(_resolve_profile, video_id, profile, session, read_timeout, source): profile
        for profile in profiles
    }
    try:
        for fut in as_completed(futures, timeout=wall_timeout):
            try:
                result = fut.result()
            except Exception as exc:
                profile = futures[fut]
                logger.debug("InnerTube race %s error %s: %s", profile.name, video_id, exc)
                continue
            if result:
                winner = result
                break
    except TimeoutError:
        logger.debug("InnerTube race timeout %s after %.1fs", video_id, wall_timeout)
    finally:
        # The losers are worthless once a winner is in hand: drop the ones that
        # never started so they cannot hold a pool slot the next race needs. A
        # running one ends on its own read_timeout.
        for fut in futures:
            fut.cancel()
    return winner


def _is_bot_gate(data: Optional[dict]) -> bool:
    """YouTube LOGIN_REQUIRED bot check — stop hammering all clients."""
    if not data:
        return False
    play = data.get("playabilityStatus") or {}
    if play.get("status") != "LOGIN_REQUIRED":
        return False
    reason = (play.get("reason") or "").lower()
    return "bot" in reason or "confirm you're not" in reason or "confirm you" in reason


# A bot wall is UNANIMOUS: every client that answered refused as a bot.
#
# The rule this replaces armed a process-wide 30-minute freeze after TWO
# refusals anywhere in a walk over many clients. Two clients that do not
# serve a video is not an IP-level wall, and the freeze it armed stops the
# archive worker and channel previews for half an hour. Measured 2026-10-12:
# 160 of the 162 gate arms in the API log came from this line, all inside one
# ~80-minute burst, and no production code could clear the freeze afterwards
# (clear_youtube_gate had test-only callers). A client that fails for a
# non-bot reason counts as an attempt and breaks unanimity, because we then
# do not know whether the wall is real.
_BOT_GATE_UNANIMOUS_MIN = 3


def _bot_wall_is_unanimous(bot_hits: int, client_attempts: int) -> bool:
    """True only when at least N clients answered and every one was gated."""
    return bot_hits >= _BOT_GATE_UNANIMOUS_MIN and bot_hits == client_attempts

def _collect_merged_innertube_info(
    video_id: str,
    session: Optional["YouTubeSession"],
    read_timeout: float,
    source: str = "auto",
) -> Optional[dict[str, Any]]:
    """Merge formats from every InnerTube client in _CLIENT_ORDER.

    Unlike the race, this walk is sequential, so its cost multiplies with the
    size of the client table. Each probe is therefore clamped to the player
    read timeout — a player response that hasn't landed in that window isn't
    coming before the caller's budget expires anyway, and one hung client must
    not cost 9x the table's worth of wall time.
    """
    http = _http_for(session)
    all_formats: list[dict[str, Any]] = []
    audio_fmt: Optional[dict[str, Any]] = None
    hls_url: Optional[str] = None
    meta_data: Optional[dict] = None

    bot_hits = 0
    client_attempts = 0
    # read_timeout is a per-request SOCKET read timeout, not a wall-clock
    # budget: this walk is sequential over _CLIENT_ORDER, and a client that
    # drips bytes overruns a read timeout without limit, so the overrun is
    # paid once per client. Measured live 2026-10-12 on a cold preview click:
    # read_timeout=12.0 returned after 142,048 ms with 8 formats -- 8.3x the
    # table's nominal worst case (8 x _READ_TIMEOUT_PLAYER_SEC +
    # _TV_TIMEOUT_SEC = 17.1 s) -- while the HTTP request abandoned at ~27 s
    # and told the user "This video is unavailable." The deadline below is the
    # wall-clock bound this function's docstring always claimed existed; a
    # break still returns every format the earlier clients already gave us.
    deadline = time.monotonic() + max(0.1, float(read_timeout))
    for name in _CLIENT_ORDER:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            logger.debug(
                "merged innertube walk spent its %.1fs wall budget on %s; "
                "returning %d format(s) from the clients that answered",
                read_timeout,
                video_id,
                len(all_formats),
            )
            break
        profile = _PROFILE_BY_NAME.get(name)
        if not profile:
            continue
        if name == "TVHTML5":
            timeout = min(remaining, _TV_TIMEOUT_SEC)
        else:
            timeout = min(remaining, _READ_TIMEOUT_PLAYER_SEC)
        data, _status, kind = _player_request(
            video_id, profile, timeout, session=session, http=http, source=source,
        )
        if kind != "ok" or not data:
            client_attempts += 1
            if _is_bot_gate(data):
                bot_hits += 1
                if _bot_wall_is_unanimous(bot_hits, client_attempts):
                    # IP-level bot wall: arm the process-wide YouTube gate so
                    # the (in-process fallback) archive worker stops
                    # hammering and requeues its YouTube jobs; interactive
                    # requests keep failing fast and never wait on it.
                    try:
                        from services.yt_gate import note_youtube_gate

                        # origin=source: a wall met by a user's own click is
                        # evidence about that click; one met by a background
                        # walk is a guess. The preview resolve reads the
                        # difference (services/yt_gate.gate_armed_by).
                        note_youtube_gate(
                            "innertube LOGIN_REQUIRED bot gate", origin=source,
                        )
                    except Exception:
                        logger.debug("youtube_innertube: swallowed in a best-effort path", exc_info=True)
                    # A bot wall is a rate limit with a different name: teach
                    # the governor from it too, so the ceiling drops before we
                    # spend another request finding the same wall.
                    _governor_note_limit(429, source, "innertube_bot_gate")
                    break
            continue
        if meta_data is None:
            meta_data = data
        partial, audio, hls = _formats_from_player_streaming(data)
        all_formats.extend(partial)
        if audio and audio_fmt is None:
            audio_fmt = audio
        if hls and hls_url is None:
            hls_url = hls

    if not meta_data:
        from services.youtube_diag import log_extract_fail
        log_extract_fail(video_id, "innertube_no_playable_client", session)
        return None

    merged = _dedupe_youtube_formats(all_formats)
    video_heights = [f for f in merged if int(f.get("height") or 0) > 0]

    # Prefer HLS when any client returned a manifest — avoids DASH mux 403s in preview.
    if hls_url:
        headers = dict(_STREAM_HEADERS)
        if session and session.cookie_header:
            headers["Cookie"] = session.cookie_header
        try:
            manifest = http.get(
                hls_url,
                headers=headers,
                timeout=(_CONNECT_TIMEOUT_SEC, _READ_TIMEOUT_MANIFEST_SEC),
            )
            if manifest.status_code == 200:
                info = _info_from_player_data(
                    meta_data, video_id, body_text(manifest), hls_url,
                    adaptive_formats=merged,
                )
                if info:
                    if audio_fmt:
                        info["_preview_audio_format"] = audio_fmt
                    return info
        except requests.RequestException as exc:
            logger.debug("merged HLS manifest fetch failed %s: %s", video_id, exc)
        info = _info_from_player_data(
            meta_data, video_id, None, hls_url, adaptive_formats=merged,
        )
        if info:
            if audio_fmt:
                info["_preview_audio_format"] = audio_fmt
            return info

    # Multiple DASH heights — progressive proxy + mux (no HLS manifest worked).
    if len(video_heights) >= 2:
        info = _info_from_player_data(
            meta_data, video_id, None, None, adaptive_formats=merged,
        )
        if info:
            if audio_fmt:
                info["_preview_audio_format"] = audio_fmt
            return info

    if not merged:
        return None
    info = _info_from_player_data(meta_data, video_id, None, None, adaptive_formats=merged)
    if info and audio_fmt:
        info["_preview_audio_format"] = audio_fmt
    return info


def _set_youtube_availability_from_playability(
    out: dict[str, Any],
    data: dict[str, Any],
) -> None:
    """Set availability in `out` based on player response playabilityStatus."""
    ps = data.get("playabilityStatus") or {}
    if ps.get("status") == "UNPLAYABLE":
        reason = (ps.get("reason") or "").lower()
        if "member" in reason or "join" in reason:
            out["availability"] = "subscriber_only"
        else:
            out["availability"] = ""  # non-member unplayable
    else:
        out["availability"] = ""  # playable — not restricted




def innertube_video_row_metadata(
    video_id: str,
    session: Optional["YouTubeSession"] = None,
    read_timeout: float = 2.0,
) -> Optional[dict[str, Any]]:
    """Lightweight player call for channel list rows (date/views/duration only)."""
    if session is None:
        from services.youtube_session import youtube_session_from_settings
        session = youtube_session_from_settings(video_id=video_id)
    out: dict[str, Any] = {}
    for name in ("WEB", "IOS", "ANDROID"):
        profile = _PROFILE_BY_NAME.get(name)
        if not profile:
            continue
        data, _status, kind = _player_request(
            video_id, profile, read_timeout, session=session,
        )
        if not data:
            continue
        # Extract created_at from ANY response (even fatal/bot-gated) — the
        # microformat dates are valid metadata regardless of playability.
        details = data.get("videoDetails") or {}
        if not out.get("created_at"):
            created = _created_at_from_player_data(data)
            if created:
                out["created_at"] = created
        if kind == "fatal":
            continue
        if out.get("views") is None:
            views = details.get("viewCount")
            try:
                if views is not None:
                    out["views"] = int(views)
            except (TypeError, ValueError):
                logger.debug("youtube_innertube: swallowed in a best-effort path", exc_info=True)
        if not out.get("duration"):
            length = details.get("lengthSeconds")
            try:
                if length is not None:
                    out["duration"] = int(length)
            except (TypeError, ValueError):
                logger.debug("youtube_innertube: swallowed in a best-effort path", exc_info=True)
        # Detect member-only from playabilityStatus — do this early so it's always populated
        if "availability" not in out:
            _set_youtube_availability_from_playability(out, data)
        # Break only when we have all metadata; availability alone is not enough to stop
        if out.get("created_at") and out.get("views") is not None and out.get("duration"):
            break
    if not out:
        return None
    return out


def innertube_video_language(
    video_id: str,
    session: Optional["YouTubeSession"] = None,
    read_timeout: float = 3.0,
) -> Optional[str]:
    """Audio language clue for one video (WS-3, no API key).

    Reuses the existing innertube multi-profile race: the language comes
    from captionTracks' audio-track vssId, so playability failures on one
    profile fall through to the next. Best-effort — returns None on any
    failure."""
    if session is None:
        from services.youtube_session import youtube_session_from_settings
        session = youtube_session_from_settings(video_id=video_id)
    for name in ("IOS", "ANDROID", "WEB", "WEB_SAFARI"):
        profile = _PROFILE_BY_NAME.get(name)
        if not profile:
            continue
        try:
            data, _status, _kind = _player_request(
                video_id, profile, read_timeout, session=session,
            )
        except Exception as exc:
            logger.debug("innertube_video_language: %s probe failed: %s", name, exc)
            continue
        if not data:
            continue
        lang = _language_from_player_data(data)
        if lang:
            return lang
    return None


def innertube_channel_language(video_ids: list[str]) -> Optional[str]:
    """Language clue for a YouTube channel: probe its newest videos' audio.

    Tries up to 3 of the newest video ids (the channel's current language is
    best reflected by recent uploads) and returns the first language found.
    Best-effort; [] input yields None."""
    for vid in (video_ids or [])[:3]:
        lang = innertube_video_language(vid)
        if lang:
            return lang
    return None
def _original_language_from_player(data: Optional[dict]) -> Optional[str]:
    """Original (non-translated) audio language from a player response.

    captionTracks.defaultTranslationSourceTrackIndices points at the tracks
    that YouTube generates translations FROM — i.e. the original-language
    caption(s). Fall back to the first track when the field is absent.
    Returns a lowercase 2-letter code ('pt', 'en', ...) or None when the
    response carries no caption tracks (age-gated/member-only/offline)."""
    tr = ((data or {}).get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}
    tracks = tr.get("captionTracks") or []
    if not tracks:
        return None
    src = tr.get("defaultTranslationSourceTrackIndices") or []
    idx = src[0] if src else None
    if idx is None or not (0 <= idx < len(tracks)):
        idx = 0
    code = str(tracks[idx].get("languageCode") or "").strip().lower().split("-")[0]
    return code if re.fullmatch(r"[a-z]{2}", code) else None


_ORIGINAL_META_CACHE: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}
_ORIGINAL_META_LOCK = threading.Lock()
# Title/language are immutable once a video exists; the DB persistence path
# only stores a result when language resolves to pt/en, so videos without
# caption tracks (language=None) re-paid the full 3-client probe (~1.4 s) on
# EVERY /api/info/video click. The memo makes the repeat click free.
_ORIGINAL_META_TTL_SEC = 6 * 3600


def innertube_original_meta(
    video_id: str,
    *,
    read_timeout: float = 4.0,
) -> Optional[dict[str, Any]]:
    """Original (non-auto-translated) title + language for one YouTube video.

    Source decision (WS-4, verified on real gaveta/mandiocaa/srdoglol videos
    whose stored titles are English-translated):
      1. InnerTube player with NO hl/gl (the repo's production fetch —
         _enrich_client_context strips hl/gl; forcing en/US is exactly what
         triggers translated titles). Returns the authored title for the
         serving language.  CHOSEN.
      2. yt-dlp --extractor-args "youtube:lang=pt" / hl param — REJECTED: the
         player endpoint ignores hl (verified: lang en/pt/None all return the
         same title; only the browse/playlist endpoints honor it, and those
         only cover the most recent ~300 videos per channel walk).
      3. YouTube Data API videos.list?part=snippet (defaultAudioLanguage /
         defaultLanguage) — REJECTED: needs an API key with quota; the repo
         only has the public InnerTube web key (AIzaSyAO_...) which is not
         authorized for the v3 endpoint.
    Language: _original_language_from_player (defaultTranslationSourceTrack
    Indices -> captionTracks), verified pt for PT channels and en for EN
    channels (e.g. Rick Astley).

    Returns {"title": str|None, "language": str|None} or None when every
    client request failed. The title is the player's serving-language copy:
    it equals the ORIGINAL title only when the serving language matches the
    video's original language — backfill_original_titles enforces that with
    the language field. a viewer whose IP language differs from the
    video's original gets a translated title here; upgrade path = per-video
    watch-page fetch with hl=<language> (the only endpoint that localizes
    per video, at the cost of a ~1.4 MB page)."""
    now = time.time()
    with _ORIGINAL_META_LOCK:
        hit = _ORIGINAL_META_CACHE.get(video_id)
        if hit and (now - hit[0]) < _ORIGINAL_META_TTL_SEC:
            return hit[1]
    result = _innertube_original_meta_uncached(video_id, read_timeout=read_timeout)
    with _ORIGINAL_META_LOCK:
        if len(_ORIGINAL_META_CACHE) >= 256:
            # Key on the timestamp only: comparing full (ts, meta) tuples falls
            # through to the dict when two stores share a time.time() tick
            # (Windows granularity ~15 ms) -> TypeError on the whole click.
            oldest = min(_ORIGINAL_META_CACHE, key=lambda k: _ORIGINAL_META_CACHE[k][0])
            _ORIGINAL_META_CACHE.pop(oldest, None)
        _ORIGINAL_META_CACHE[video_id] = (time.time(), result)
    return result


def _innertube_original_meta_uncached(
    video_id: str,
    *,
    read_timeout: float = 4.0,
) -> Optional[dict[str, Any]]:
    title: Optional[str] = None
    language: Optional[str] = None
    for name in ("IOS", "ANDROID", "WEB"):
        profile = _PROFILE_BY_NAME.get(name)
        if profile is None:
            continue
        try:
            data, _status, _kind = _player_request(
                video_id, profile, read_timeout, session=None
            )
        except Exception as exc:
            logger.debug("original-meta %s request failed %s: %s", name, video_id, exc)
            continue
        if not data:
            continue
        if title is None:
            details = data.get("videoDetails") or {}
            t = details.get("title")
            if isinstance(t, str) and t.strip():
                title = t
        if language is None:
            language = _original_language_from_player(data)
        if title is not None and language is not None:
            break
    if title is None and language is None:
        return None
    return {"title": title, "language": language}


def _ensure_info_created_at(
    info: Optional[dict[str, Any]],
    video_id: str,
    session: Optional["YouTubeSession"],
    *,
    wall_timeout: Optional[float] = None,
) -> None:
    """IOS race winners often lack publishDate — backfill from WEB microformat.

    ``wall_timeout`` bounds the whole backfill, not each socket read. The
    metadata call's own ``read_timeout`` is per-READ, so a slow microformat
    response overruns it without limit: measured 2026-10-19 on a cold preview,
    the InnerTube race itself finished in ~250 ms (8 profiles in parallel) and
    this backfill then took ~2.7 s of a 4.6 s click. Playback does not need
    ``created_at`` — only list rows do, and every consumer already treats it as
    optional (``preview/warm.py`` falls back through published_at/upload_date/"").
    Preview callers therefore pass a bound and keep whatever arrives in time.
    """
    if not info or info.get("created_at") or info.get("upload_date"):
        return
    meta: Optional[dict[str, Any]] = None
    if wall_timeout is None:
        meta = innertube_video_row_metadata(video_id, session=session, read_timeout=2.5)
    else:
        fut = _META_POOL.submit(
            innertube_video_row_metadata,
            video_id,
            session=session,
            read_timeout=2.5,
        )
        try:
            meta = fut.result(timeout=wall_timeout)
        except FuturesTimeoutError:
            logger.debug(
                "created_at backfill exceeded %.1fs for %s — leaving it unset",
                wall_timeout,
                video_id,
            )
            meta = None
        except Exception:
            logger.debug(
                "created_at backfill failed for %s — leaving it unset",
                video_id,
                exc_info=True,
            )
            meta = None
        finally:
            # Abandon a still-running metadata call: it cannot be cancelled, but
            # it must not hold the click — and a QUEUED one is dropped from the
            # shared pool so it cannot hold a slot either. Its own read_timeout
            # ends the running case.
            fut.cancel()
    if not meta or not meta.get("created_at"):
        return
    info["created_at"] = meta["created_at"]
    ca = str(meta["created_at"])
    if len(ca) >= 10 and ca[4] == "-":
        info["upload_date"] = ca[:10].replace("-", "")


def innertube_extract_info(
    url: str,
    timeout: Optional[float] = None,
    session: Optional["YouTubeSession"] = None,
    *,
    allow_session_refresh: bool = True,
    preview_fast: bool = False,
    live_fast: bool = False,
    live_head_only: bool = False,
    source: str = "auto",
) -> Optional[dict[str, Any]]:
    """Resolve YouTube metadata + streams via merged InnerTube clients.

    *source* ('auto' background worker / 'user' on-demand) tags the adaptive
    rate governor. It defaults to 'auto' on purpose: an unlabelled egress is
    background work, and AUTO is the pool that is allowed to wait. Only
    background callers are ever paced, and only for a bounded moment.

    ``live_head_only`` stops after the FIRST live client: one request, no
    narrow race, no full table. A caller that is already running its own
    extract must use it, or the same video's egress goes out twice.
    """
    # A LIVE probe is exempt (2026-11-01): the pace is what an AUTO pool that a
    # 45-channel refresh wave has drained adds in front of a badge, and it was
    # measured at 9 259.9 ms for a resolve whose own work is 0.3-1.6 s
    # (backoff_s 5.65 reported mid-probe). One request per poll is not the load
    # the budget exists to bound, and the per-POST admission in _player_request
    # still counts it.
    if not live_fast:
        # Pace the extract as a whole, once, before the profile race starts. The
        # per-POST metering happens in _player_request; this only supplies the
        # wait, so the two cannot double-charge the same request.
        _governor_pace(source, "innertube_extract")
    video_id = extract_video_id(url)
    if session is None:
        from services.youtube_session import youtube_session_from_settings
        session = youtube_session_from_settings(video_id=video_id)

    if session and video_id and not session.po_token:
        from services.youtube_session import resolve_video_po_token, YouTubeSession
        auto_po = resolve_video_po_token(video_id)
        if auto_po:
            session = YouTubeSession(
                visitor_data=session.visitor_data,
                po_token=auto_po,
                cookie_header=session.cookie_header,
                cookies_from_browser=session.cookies_from_browser,
                anonymous=session.anonymous,
                cookie_file=session.cookie_file,
                http_session=session.http_session,
            )

    if not video_id:
        return None

    if live_fast:
        # ONE client first, then the narrow race, then the full chain.
        # Measured on the same live video: ANDROID alone answered live in
        # 249-298 ms (4/4), the 3-client race in 289-380 ms warm but 1 612 ms
        # on a process's first shot, the 9-client race in 1 788 ms. A live
        # badge only needs one live answer, so pay for one client and escalate
        # only on a miss — the fall-through means narrowing can never deny an
        # answer the full table can give.
        head = _PROFILE_BY_NAME.get(_LIVE_FAST_CLIENTS[0])
        if head is not None:
            info = _resolve_profile(
                video_id, head, session, _READ_TIMEOUT_PLAYER_SEC, source
            )
            if info:
                from services.youtube_diag import log_extract_ok

                log_extract_ok(video_id, "innertube_live_head", info, session)
                return info
        if live_head_only:
            # ONE request, then out. The preview races this against its own auth
            # chain, so escalating to the narrow race and then the full table
            # here would issue the chain's own egress a second time — on the
            # videos where the head client is refused, which is exactly the
            # rate-limited case. A miss is the caller's fall-through.
            from services.youtube_diag import log_extract_fail

            log_extract_fail(video_id, "innertube_live_head_miss", session)
            return None
        profiles = tuple(
            _PROFILE_BY_NAME[n] for n in _LIVE_FAST_CLIENTS if n in _PROFILE_BY_NAME
        )
        info = _race_profiles(
            profiles, video_id, session, _READ_TIMEOUT_PLAYER_SEC, _RACE_TIMEOUT_SEC, source
        )
        if info:
            from services.youtube_diag import log_extract_ok

            log_extract_ok(video_id, "innertube_live_fast", info, session)
            return info

    if preview_fast:
        read_timeout = _PREVIEW_INNERTUBE_READ_SEC
        wall_timeout = _PREVIEW_INNERTUBE_RACE_SEC
    else:
        read_timeout = timeout if timeout is not None else _READ_TIMEOUT_PLAYER_SEC
        wall_timeout = _RACE_TIMEOUT_SEC
    profiles = _profiles_for_session(session)
    info = _race_profiles(profiles, video_id, session, read_timeout, wall_timeout, source)
    if info:
        # A preview is opening a player, not filling a list row: bound the
        # metadata backfill so a slow microformat cannot add seconds that the
        # race itself never spent.
        _ensure_info_created_at(
            info,
            video_id,
            session,
            wall_timeout=_PREVIEW_CREATED_AT_WALL_SEC if preview_fast else None,
        )
        from services.youtube_diag import log_extract_ok
        log_extract_ok(video_id, "innertube_race", info, session)
        return info

    if preview_fast:
        from services.youtube_diag import log_extract_fail
        log_extract_fail(video_id, "innertube_preview_race_miss", session)
        return None

    info = _collect_merged_innertube_info(video_id, session, read_timeout, source)
    if info:
        _ensure_info_created_at(info, video_id, session)
        from services.youtube_diag import log_extract_ok
        log_extract_ok(video_id, "innertube", info, session)
        return info

    # outer cached_extract_info retry already re-bootstraps — avoid double hammer
    if allow_session_refresh and session and getattr(session, "anonymous", True):
        from services.youtube_session import invalidate_anonymous_session, youtube_session_from_settings

        invalidate_anonymous_session()
        fresh = youtube_session_from_settings(video_id=video_id)
        info = _race_profiles(
            _profiles_for_session(fresh), video_id, fresh, read_timeout, _RACE_TIMEOUT_SEC, source,
        )
        if info:
            _ensure_info_created_at(info, video_id, fresh)
            from services.youtube_diag import log_extract_ok
            log_extract_ok(video_id, "innertube_race_fresh", info, fresh)
            return info
        info = _collect_merged_innertube_info(video_id, fresh, read_timeout, source)
        if info:
            _ensure_info_created_at(info, video_id, fresh)
            from services.youtube_diag import log_extract_ok
            log_extract_ok(video_id, "innertube_fresh", info, fresh)
            return info

    try:
        from deps import settings_mgr
        auto_auth = getattr(settings_mgr.get(), "youtube_auto_auth", True)
    except Exception:
        auto_auth = True
    if auto_auth and session and not getattr(session, "anonymous", True):
        from services.youtube_auth import strengthen_youtube_session

        strong = strengthen_youtube_session(
            session, video_id, auto_auth=auto_auth, fetch_pot=False,
        )
        if strong is not session:
            info = _collect_merged_innertube_info(video_id, strong, read_timeout, source)
            if info:
                from services.youtube_diag import log_extract_ok
                log_extract_ok(video_id, "innertube_strengthened", info, strong)
                return info

    from services.youtube_diag import log_extract_fail
    log_extract_fail(video_id, "innertube_exhausted", session)
    logger.debug("InnerTube all clients exhausted for %s", video_id)
    return None


def _anon_360p_info_from_player(
    data: dict[str, Any],
    video_id: str,
) -> tuple[Optional[dict[str, Any]], int]:
    """Build the 360p preview info from one player response.

    Returns (info, ladder_size) — ladder_size is the count of adaptive tiers
    that actually carry a URL. It is part of the result because the clients
    differ in more than height: measured live, ANDROID_VR returns the muxed
    360p plus a 22-tier adaptive ladder, while ANDROID returns the muxed 360p
    with adaptiveFormats entries that have no url at all (0 usable tiers). A
    muxed-only win is still a playable preview, but it is a strictly worse
    answer, so the caller keeps looking.
    """
    streaming = data.get("streamingData") or {}
    progressive = _formats_from_streaming_progressive(streaming)
    url_formats = _streaming_url_formats(streaming)
    adaptive = _formats_from_adaptive(streaming)
    fmt_360_muxed = next(
        (f for f in progressive if int(f.get("height") or 0) == 360),
        None,
    )
    fmt_360_url = next(
        (f for f in url_formats if int(f.get("height") or 0) == 360),
        None,
    )
    fmt_360 = fmt_360_muxed or fmt_360_url
    if fmt_360 is None:
        logger.debug(
            "anonymous 360p InnerTube returned no 360p format for %s (have %d progressive, %d adaptive)",
            video_id, len(progressive), len(adaptive),
        )
        return None, 0
    formats_for_info = [fmt_360]
    formats_for_info.extend(adaptive)
    info = _info_from_player_data(
        data, video_id, None, None, adaptive_formats=formats_for_info
    )
    if not info:
        logger.debug("anonymous 360p _info_from_player_data failed for %s", video_id)
        return None, 0
    # The adaptive ladder is video-only — attach the audio stream so DASH
    # tiers stay muxable (window-HLS) instead of collapsing to 360p muxed.
    audio = _pick_best_audio_format(streaming)
    if audio:
        info["_preview_audio_format"] = audio
    return info, len(adaptive)


def _info_carries_hls_master(info: Optional[dict[str, Any]]) -> bool:
    """True when this answer's media is an HLS playlist, not a DASH ladder."""
    for fmt in (info or {}).get("formats") or []:
        if (fmt.get("format_id") or "") == "hls-master":
            return True
        if (fmt.get("protocol") or "").lower() in ("m3u8", "m3u8_native", "m3u8_ffmpeg"):
            return True
    return False


def innertube_extract_anon_preview(
    url: str, *, read_timeout: float = 3.0
) -> Optional[dict[str, Any]]:
    """Anonymous preview answer: YouTube HLS first, muxed 360p ladder second.

    Both are token-free, but only one of them PLAYS. The 360p ladder answers a
    single unsigned URL that YouTube 403s for the clients that can still be
    reached anonymously (see ``anon_answer_serves_bytes``), which drops the
    click into the local window-HLS ffmpeg mux. The HLS clients hand back a
    ``manifest.googlevideo.com`` master whose variants need no signature, so
    the preview becomes a playlist attach instead of a mux.

    Returns None when neither tier answers; the caller keeps its own fallback
    chain. Never raises.
    """
    video_id = extract_video_id(url)
    if not video_id:
        return None
    profiles = tuple(
        p for p in (_PROFILE_BY_NAME.get(n) for n in _ANON_HLS_ORDER) if p is not None
    )
    # RACE the HLS clients, do not walk them. Both answer the same master, and
    # the walk paid the slower one's latency on top of the faster one's: measured
    # 2026-11-01, the same call took 8 890 ms cold and 2 526 ms warm, and the
    # per-profile table above has VISIONOS at 1 389 ms and IOS at 2 733 ms, so a
    # failing VISIONOS put 2.7 s of extra wall clock in front of every click that
    # needed this tier. The race is the same one the auth path already uses.
    winner = _race_profiles(
        profiles, video_id, None, read_timeout, read_timeout + 1.0, source="user"
    )
    if winner and _info_carries_hls_master(winner):
        from services.youtube_diag import log_extract_ok

        log_extract_ok(video_id, "innertube_anonymous_hls", winner, None)
        return winner
    return innertube_extract_360p_anonymous(url, read_timeout=read_timeout)


def innertube_extract_360p_anonymous(url: str, *, read_timeout: float = 3.0) -> Optional[dict[str, Any]]:
    """Anonymous InnerTube extract for 360p preview — no cookies, no POT.

    bypasses the auth-tower (cookies/POT/visitor_data) for previews.
    Walks _ANON_360P_ORDER — the clients that return a muxed progressive 360p
    tier without a token — and takes the first that also yields an adaptive
    ladder, falling back to the first muxed-only answer. The URL it returns is
    fetchable directly from the browser proxy; no signing is required for the
    360p itag=18 path on public videos.

    ANDROID_VR used to be the only client here. It is now the LAST attempt:
    yt-dlp dropped it from its defaults in 2026.08.19 and 403s every format at
    1.65.10 since 2026.08.17, so building the fast path on it alone means the
    preview ladder dies server-side with no code change to blame. ANDROID leads
    instead — same muxed 360p, ~150ms, and it survives the ANDROID_VR 403 wave.

    Returns None on any failure (bot-gate, video unavailable, network). Caller
    should fall back to the full auth path (innertube_extract_info).
    """
    video_id = extract_video_id(url)
    if not video_id:
        return None
    muxed_only: Optional[dict[str, Any]] = None
    for name in _ANON_360P_ORDER:
        profile = _PROFILE_BY_NAME.get(name)
        if profile is None:
            continue
        try:
            data, _status, kind = _player_request(
                video_id, profile, read_timeout, session=None
            )
        except Exception as exc:
            logger.debug("anonymous 360p %s request failed %s: %s", name, video_id, exc)
            continue
        if kind != "ok" or not data:
            play = (data or {}).get("playabilityStatus") or {}
            logger.debug(
                "anonymous 360p %s rejected for %s: status=%s reason=%s",
                name, video_id, play.get("status"), (play.get("reason") or "")[:60],
            )
            continue
        info, ladder = _anon_360p_info_from_player(data, video_id)
        if info is None:
            continue
        # PROVE the answer before handing it to a click: the ladder's URLs are
        # unsigned, and an unsigned URL that 403s is a preview that never paints.
        if not anon_answer_serves_bytes(info):
            logger.info("anonymous 360p %s answer unusable for %s - next client", name, video_id)
            continue
        if ladder:
            from services.youtube_diag import log_extract_ok

            log_extract_ok(video_id, "innertube_anonymous_360p", info, None)
            return info
        if muxed_only is None:
            muxed_only = info
    if muxed_only is None:
        return None
    from services.youtube_diag import log_extract_ok

    log_extract_ok(video_id, "innertube_anonymous_360p", muxed_only, None)
    return muxed_only


assert _info_carries_hls_master({"formats": [{"format_id": "hls-master"}]})
assert not _info_carries_hls_master({"formats": [{"format_id": "18", "protocol": "https"}]})
assert extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
assert extract_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
assert canonical_youtube_watch_url("https://www.youtube.com/shorts/dQw4w9WgXcQ") == (
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
)
assert "hl" not in _enrich_client_context({"hl": "en", "gl": "US"}, "WEB")
assert _is_auto_dubbed_audio({"audioTrack": {"isAutoDubbed": True}}) is True
assert not _is_auto_dubbed_audio({"audioTrack": {"displayName": "Portuguese"}})
_sample_master = (
    "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n"
    "https://example.com/720.m3u8\n"
)
_parsed = _parse_hls_variants(_sample_master, "https://example.com/master.m3u8")
assert len(_parsed) == 1 and _parsed[0]["height"] == 720
_prog = _formats_from_streaming_progressive({
    "formats": [{
        "url": "https://cdn.example/v.mp4",
        "mimeType": 'video/mp4; codecs="avc1.42001E, mp4a.40.2"',
        "itag": 18,
        "height": 360,
    }],
})
assert len(_prog) == 1 and _prog[0]["format_id"] == "progressive-18"
assert _is_sabr_stream_url("https://x.googlevideo.com/videoplayback?sabr=1")
assert _classify_playability("LOGIN_REQUIRED", None) == "retry"
# "Confirm your age" is a soft sign-in age gate — the video plays after
# confirming (unlike the hard "age-restricted" block, which is fatal).
assert _classify_playability("LOGIN_REQUIRED", "Confirm your age") == "retry"
assert _classify_playability("LOGIN_REQUIRED", "Video unavailable") == "retry"
assert _classify_playability(
    "LOGIN_REQUIRED", "Sign in to confirm you're not a bot"
) == "retry"
assert _classify_playability("LIVE_STREAM_OFFLINE", None) == "fatal"
# The bare phrase is NOT definitive: a bot-gated request returns it for a video
# that plays. Measured 2026-10-12 (three videos branded fatal here resolved in
# 953 / 4,296 / 5,688 ms on the click path). A real removal names itself and
# stays fatal on the next lines.
assert _classify_playability("ERROR", "This video is unavailable") == "retry"
assert _classify_playability("ERROR", "Video removed by the uploader") == "fatal"
assert _classify_playability("ERROR", "This video is private.") == "fatal"
assert _classify_playability("ERROR", "This video is age-restricted") == "fatal"
assert _classify_playability("UNPLAYABLE", "This video is available to members only") == "fatal"
_record_playability("abc12345678", "ERROR", "This video is unavailable", "fatal")
assert innertube_last_playability("abc12345678") == ("ERROR", "This video is unavailable", "fatal")
# Deterministic multi-probe aggregation: a late soft probe must not downgrade
# a definitive fatal; a fatal after a soft upgrades the stored verdict.
_record_playability("abc12345678", "LOGIN_REQUIRED", "Video unavailable", "retry")
assert innertube_last_playability("abc12345678") == ("ERROR", "This video is unavailable", "fatal"), (
    "soft probe must not overwrite a definitive fatal"
)
_record_playability("soft00000001", "LOGIN_REQUIRED", "Video unavailable", "retry")
assert innertube_last_playability("soft00000001")[2] == "retry"
_record_playability("soft00000001", "ERROR", "Video removed by the uploader", "fatal")
assert innertube_last_playability("soft00000001") == ("ERROR", "Video removed by the uploader", "fatal")
assert innertube_last_playability(None) == ("", "", "")
assert innertube_last_playability("unknown0000") == ("", "", "")
assert _profiles_for_session(None)[0].name == "WEB_SAFARI"
assert "WEB_SAFARI" in _PROFILE_BY_NAME
# Client-table invariants (Gap 1). These are the assertions a stale table
# breaks, which is exactly how the versions rot: ANDROID_VR must never lead a
# ladder again, and every name in the order tuples must resolve to a profile.
assert set(_CLIENT_ORDER) == set(_PROFILE_BY_NAME), "client order must cover the table"
assert _CLIENT_ORDER[-1] == "ANDROID_VR", "legacy client must stay last in the ladder"
assert _ANON_360P_ORDER[-1] == "ANDROID_VR", "legacy client must stay last in the 360p ladder"
assert _PROFILE_BY_NAME["WEB_SAFARI"].context["clientName"] == "WEB"
assert _PROFILE_BY_NAME["WEB_EMBEDDED"].context["clientName"] == "WEB_EMBEDDED_PLAYER"
assert _enrich_client_context({}, "WEB_EMBEDDED")["clientScreen"] == "EMBED"
assert _enrich_client_context({}, "IOS")["clientScreen"] == "WATCH"
# WS-4 original-language rule: the translation-source track wins over track
# order; en-US normalizes to en; empty/absent captions yield None.
_orig_lang_pt = {
    "captions": {
        "playerCaptionsTracklistRenderer": {
            "captionTracks": [{"languageCode": "pt", "vssId": "a.pt", "kind": "asr"}],
            "defaultTranslationSourceTrackIndices": [0],
        }
    }
}
assert _original_language_from_player(_orig_lang_pt) == "pt"
assert _original_language_from_player({
    "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [
        {"languageCode": "en-US", "vssId": "a.en-US", "kind": "asr"},
        {"languageCode": "pt", "vssId": "a.pt", "kind": "asr"},
    ], "defaultTranslationSourceTrackIndices": [1]}}
}) == "pt", "translation-source index must win over track order"
assert _original_language_from_player({"captions": {"playerCaptionsTracklistRenderer": {"captionTracks": [
    {"languageCode": "en", "vssId": ".en", "kind": "standard"},
]}}}) == "en", "missing source indices fall back to the first track"
assert _original_language_from_player({}) is None
assert _original_language_from_player(None) is None
# cobalt-playerid self-check: env var overrides signatureTimestamp; re-read on every call
# so runtime os.environ mutations (debug toggles, .env reload) take effect.
if __name__ == "__main__":
    _probe_prof = _PROFILE_BY_NAME["TVHTML5"]
    _saved = os.environ.pop("YOUTUBE_INNERTUBE_PLAYER_ID", None)
    try:
        _body_default = _player_body("dQw4w9WgXcQ", _probe_prof, None)
        assert _body_default["playbackContext"]["contentPlaybackContext"]["signatureTimestamp"] == 0
        os.environ["YOUTUBE_INNERTUBE_PLAYER_ID"] = "12345"
        _body_env = _player_body("dQw4w9WgXcQ", _probe_prof, None)
        assert _body_env["playbackContext"]["contentPlaybackContext"]["signatureTimestamp"] == 12345, _body_env
        os.environ["YOUTUBE_INNERTUBE_PLAYER_ID"] = "12abc"
        _body_str = _player_body("dQw4w9WgXcQ", _probe_prof, None)
        assert _body_str["playbackContext"]["contentPlaybackContext"]["signatureTimestamp"] == "12abc", _body_str
        os.environ["YOUTUBE_INNERTUBE_PLAYER_ID"] = "999, 888"
        _body_multi = _player_body("dQw4w9WgXcQ", _probe_prof, None)
        assert _body_multi["playbackContext"]["contentPlaybackContext"]["signatureTimestamp"] == 999, _body_multi
    finally:
        if _saved is None:
            os.environ.pop("YOUTUBE_INNERTUBE_PLAYER_ID", None)
        else:
            os.environ["YOUTUBE_INNERTUBE_PLAYER_ID"] = _saved
    print("cobalt-playerid: ok")
