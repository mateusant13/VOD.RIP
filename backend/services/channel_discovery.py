"""Auto-discovery of a channel's OTHER platform account.

Owner report 2026-11-23, verbatim: *"se 'cellbit' existe na twitch, mas o
cellbit no youtube tem um canal principal que nao usa mas escrito cellbit,
porem tem 'cellbitlives' onde ele ta fazendo live, deveria fazer uma
autodescoberta pra esse canal. nao necessariamente nesse 'hardcode' de apenas
inserir a palavra live no final."*

Why the naive approach fails: appending "live"/"lives" to the slug guesses a
name; measured 2026-11-23 the real accounts are `@CellbitLives`,
`@canalrodil`, `@livedorodil`, `@JBSniperPRIME` — no rule produces those.

Approach (measured on the same probe): ask YouTube's own channel search for the
display name, rank the returned handles by name similarity, then confirm each
candidate against `/@handle/live` with the existing `youtube_live_info`. Only a
handle that ANSWERS LIVE is persisted, so a wrong guess can never overwrite a
real slug. Probe run 2026-11-23 (`runs/tmp-probe/yt_live_search.py`): "cellbit"
→ 20 channel hits headed by `@CellbitVODS`, `@CellbitLives`; "titiltei" →
`@TiTiltei`, confirmed LIVE end-to-end by `yt_candidates_live.py`.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import urllib.parse

import requests

logger = logging.getLogger(__name__)

# sp=EgIQAg%3D%3D is YouTube's "Channel" type filter. The live-video filter
# (EgJAAQ) was tried first and is noisier: searching "rodil" returned a
# sleep-sounds channel called MrDissed, and channels live under a display name
# that differs from the search term never surface at all.
_CHANNEL_FILTER = "EgIQAg%253D%253D"
_SEARCH_URL = "https://www.youtube.com/results?search_query={q}&sp=" + _CHANNEL_FILTER
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ONE session for every search. `requests.get()` builds a Session per call, so
# each search paid a fresh TLS handshake AND a fresh SSL context, and on Windows
# a new `SSLContext` enumerates the entire certificate store — thousands of I/O
# ops per call. MEASURED 2026-11-26 (`py-spy record` on the boot of :7897 against
# the live data dir): 24.1 % of all samples sat in
# `autodiscover_channel -> discover_live_youtube -> search_channels ->
# requests.get -> ssl_wrap_socket`, inside an 8 s window of 348 114 I/O ops/s at
# 9 B/op. The pool keeps the connection and its context alive across channels.
from services.http_pool import requests_session_with_pool  # noqa: E402

_HTTP = requests_session_with_pool(8)
_MAX_CANDIDATES = 4
# Handles that exist but never carry the broadcast — VOD/clip mirrors rank high
# in YouTube's channel search for a streamer's name.
_NOISE = ("clips", "clip", "vods", "vod", "shorts", "fan", "archive")


def _norm(text: str) -> str:
    """Lowercase, strip accents/separators — 'TiTiltei' == 'titiltei'."""
    import unicodedata

    folded = unicodedata.normalize("NFKD", text or "")
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "", folded.lower())


def search_channels(name: str) -> list[str]:
    """Handles YouTube's own channel search returns for ``name``, best first.

    Ranked: exact normalized handle match, then a handle that STARTS with the
    name (cellbit → cellbitlives), then one that contains it; mirrors whose
    handle carries a VOD/clip word go last. A handle that only shares letters
    by accident ("rodil" → @rodilrodela) still ranks, because the liveness
    check — not the ranking — is what decides.
    """
    query = (name or "").strip()
    if not query:
        return []
    try:
        resp = _HTTP.get(
            _SEARCH_URL.format(q=urllib.parse.quote(query)),
            headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
            timeout=15,
        )
    except requests.RequestException as exc:
        logger.debug("channel search(%r) failed: %s", query, exc)
        return []
    if resp.status_code != 200:
        logger.debug("channel search(%r) HTTP %s", query, resp.status_code)
        return []
    match = re.search(r"var ytInitialData = (\{.*?\});</script>", resp.text, re.S)
    if not match:
        return []
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return []

    target = _norm(query)
    handles: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            renderer = node.get("channelRenderer") or node.get("gridChannelRenderer")
            if isinstance(renderer, dict):
                url = (
                    (renderer.get("navigationEndpoint") or {})
                    .get("browseEndpoint", {})
                    .get("canonicalBaseUrl")
                    or ""
                )
                if url.startswith("/@"):
                    handles.append(url[2:])
                    thumbs = ((renderer.get("thumbnail") or {}).get("thumbnails") or [])
                    if thumbs and isinstance(thumbs[0], dict) and thumbs[0].get("url"):
                        from services import archive_db

                        archive_db.upsert_channel_avatar(
                            "youtube", url[2:], thumbs[0]["url"]
                        )
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)

    def score(handle: str) -> tuple[int, int]:
        key = _norm(handle)
        if key == target:
            rank = 0
        elif key.startswith(target):
            rank = 1
        elif target in key:
            rank = 2
        else:
            rank = 3
        noise = 1 if any(word in key for word in _NOISE) else 0
        return (noise, rank)

    seen: set[str] = set()
    ranked: list[str] = []
    for handle in sorted(handles, key=score):
        low = handle.lower()
        if low in seen:
            continue
        seen.add(low)
        ranked.append(handle)
    return ranked


def discover_live_youtube(name: str, *, limit: int = _MAX_CANDIDATES) -> tuple[str, dict] | None:
    """Return ``(handle, live_info)`` for the first candidate that is LIVE.

    Liveness is the only confirmation this module trusts: a handle that does
    not answer `/live` is not persisted, so a stale or wrong top hit can never
    replace a working slug. Costs one channel-search request (~0.4 s) plus one
    `/live` resolve per candidate (0.9-2 s each, cheapest when the handle was
    seen live before — `youtube_live_info` remembers its videoId).
    """
    from services.live_capture import youtube_live_info

    for handle in search_channels(name)[:limit]:
        try:
            info = youtube_live_info(handle)
        except Exception as exc:  # noqa: BLE001 — a platform error is "not now"
            logger.debug("discover(%r) %s failed: %s", name, handle, exc)
            continue
        if info and info.get("url"):
            return handle, info
    return None


_ATTEMPT_LOCK = threading.Lock()
_LAST_ATTEMPT: dict[str, float] = {}
# One search per channel per half hour. Discovery is a live-lookup, not a poll:
# a channel offline for hours must not cost a YouTube search every 45 s cycle.
_RETRY_AFTER_SEC = 1800.0


def _cooldown_ok(channel_id: str) -> bool:
    import time

    now = time.time()
    with _ATTEMPT_LOCK:
        last = _LAST_ATTEMPT.get(channel_id, 0.0)
        if now - last < _RETRY_AFTER_SEC:
            return False
        _LAST_ATTEMPT[channel_id] = now
        if len(_LAST_ATTEMPT) > 512:
            _LAST_ATTEMPT.clear()
        return True


def autodiscover_channel(channel_id: str, *, claimed: bool = False) -> str | None:
    """Find and PERSIST the channel's YouTube handle, if it is live there now.

    Returns the handle it stored, or None. Called off the request path (a
    daemon thread from the live-status refresh); never raises.
    """
    from deps import settings_mgr

    if not channel_id:
        return None
    try:
        current = settings_mgr.get()
        rows = list(current.saved_channels or [])
        row = next(
            (c for c in rows if str(c.get("id") or "") == str(channel_id)), None
        )
        if row is None or (row.get("youtubeSlug") or "").strip():
            return None
        name = (
            (row.get("displayName") or "").strip()
            or (row.get("twitchSlug") or "").strip()
            or (row.get("kickSlug") or "").strip()
        )
        if not name or (not claimed and not _cooldown_ok(str(channel_id))):
            return None
        found = discover_live_youtube(name)
        if not found:
            logger.info("autodiscover(%s=%r): no LIVE youtube handle", channel_id, name)
            return None
        handle, _info = found
        fresh = list(settings_mgr.get().saved_channels or [])
        for item in fresh:
            if str(item.get("id") or "") == str(channel_id):
                item["youtubeSlug"] = handle
                break
        else:
            return None
        settings_mgr.save(current.model_copy(update={"saved_channels": fresh}))
        logger.info("autodiscover(%s=%r): youtubeSlug=%s", channel_id, name, handle)
        return handle
    except Exception:  # noqa: BLE001 — discovery must never break a poll
        logger.debug("autodiscover(%s) failed", channel_id, exc_info=True)
        return None


def request_discovery(channel_id: str) -> None:
    """Fire-and-forget `autodiscover_channel` on a daemon thread.

    The live-status poll calls this for channels that have no YouTube slug; the
    cooldown is checked HERE so a 45 s poll cycle cannot queue a thread per
    cycle, and the refresh path never waits on a YouTube search.
    """
    if not channel_id or not _cooldown_ok(str(channel_id)):
        return
    threading.Thread(
        target=autodiscover_channel,
        # `channel_id` was missing: every spawn died with
        # `TypeError: autodiscover_channel() missing 1 required positional
        # argument: 'channel_id'` — measured 2026-11-24 in the server log, one
        # traceback per channel per live-status cycle, and discovery therefore
        # never ran. `args` (not a kwarg named `channel_id`) because the
        # parameter is positional in the signature above.
        args=(str(channel_id),),
        kwargs={"claimed": True},
        name=f"autodiscover-{channel_id}",
        daemon=True,
    ).start()
