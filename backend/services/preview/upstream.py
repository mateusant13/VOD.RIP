"""Rows NO warm pass can serve: a persisted terminal verdict, one long TTL.

WHY (measured 2026-11-11 on this box, ledger `kd_preview/vod-warm-refresh.jsonl`,
3 524 captures): `bc9d7a60-f650-4b54-9c58-109da35ea730` was re-captured **84
times** between 2026-11-09 and 2026-11-11 and every attempt got the same answer —
`KickVideoUnavailable: private upstream (is_private)`. `run_pass` remembers a
failure as `dead` for `FAILED_COOLDOWN_SEC` (3600 s) and then FORGETS it, so a row
that can never be warmed paid one network round trip per hour forever. The same
shape reached the coverage gate as `resolver failed: ... members-only ...` and was
counted a REAL MISS, i.e. a defect of the leg, when it is a verdict about the ROW.

A terminal row is therefore its own class, with the reason it recorded, read on
the TTL discipline the rest of the preview classes use. It is a WARM-side fact
only: an interactive `create_session` still resolves the row (the owner may have
cookies that unlock it later, and a re-upload is real). The TTL is the same
honesty — after `UNAVAILABLE_TTL_SEC` the warm re-validates instead of trusting a
week-old verdict.

THE TAXONOMY IS THE PRODUCTION ONE, never a second copy:
* Twitch/Kick — `TwitchVodUnavailable`, `KickVideoUnavailable` (a `KickNotFound`):
  the platform answered "this row is gone, private or subscriber-only".
* YouTube — `ytdlp_hls._youtube_fatal_extract_error`, the warm chain's OWN test
  for members-only / private / removed. MEASURED 2026-11-10: "preview unavailable
  for this video" is deliberately NOT in that set — a soft bot gate answers with
  the same text, and treating it as terminal re-armed the 2h global pause 14
  times in a 12h window.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Dict, Optional

from services.preview._state import preview_root

logger = logging.getLogger(__name__)

#: How long a terminal verdict is trusted. A week, not forever: a re-upload, a
#: membership that lapses or a VOD the owner unprivates must be noticed without
#: an operator clearing a file by hand, and one re-capture a week is cheap next
#: to one an hour (measured: 84 attempts on one dead Kick row in 2.5 days).
UNAVAILABLE_TTL_SEC = 7 * 86400.0

_NAME = "upstream_unavailable.json"
_LOCK = threading.Lock()


def _path() -> Path:
    return preview_root() / _NAME


def _key(platform: str, vid: str) -> str:
    return f"{(platform or '').strip().lower()}_{vid}"


def terminal_reason(exc: BaseException) -> str:
    """The recorded reason when *exc* is a verdict about the ROW, else "".

    ONE predicate for the leg and the gate: an instrument that disagrees with
    production about "can anybody warm this" prices the leg for work it cannot do
    (the `hls_only` receipt made the same point about the muxed predicate).
    """
    if exc is None:
        return ""
    name = type(exc).__name__
    text = f"{name}: {str(exc) or ''}"[:240]
    if name in ("TwitchVodUnavailable", "KickVideoUnavailable", "KickNotFound"):
        return text
    try:
        from services.ytdlp_hls import _youtube_fatal_extract_error

        if _youtube_fatal_extract_error(exc):
            return text
    except Exception:  # noqa: BLE001 - a classifier must never raise
        logger.debug("upstream: YouTube terminal check unavailable", exc_info=True)
    return ""


def _fresh(entry) -> bool:
    try:
        return time.time() - float((entry or {}).get("ts") or 0) < UNAVAILABLE_TTL_SEC
    except (TypeError, ValueError):
        return False


# CONTENT-KEYED PARSE CACHE. `_load()` used to read AND `json.loads` the whole
# verdict file on every call, and it has two hot callers that call it in a LOOP:
# the warm leg asks once per planned row (369 rows measured on this box) and the
# coverage gate asks once per saved row. Measured 2026-11-15 on the real file
# (30 141 B, 164 entries): **0.225 ms per call**, i.e. 83 ms of pure re-parsing
# per warm pass, all of it for bytes that had not changed. The file only changes
# when this module writes it (`note_unavailable` / `forget`), so the cache key is
# the CONTENT hash, not the mtime: an mtime is 1 s coarse on some filesystems and
# a same-second rewrite is exactly the case that would serve a stale verdict.
# The hash is over the bytes actually parsed, so ANY change — a row added by this
# module, a row removed by an operator's hand-edit — produces a different key and
# a fresh parse. Negative arm: a changed file never serves the stored answer.
_PARSE_CACHE: Dict[str, Dict[str, dict]] = {}
_PARSE_CACHE_LOCK = threading.Lock()
# One entry is all that is ever needed (the file has one path), but 2 keeps the
# window in which the old body is still readable while the new one is written
# from thrashing the parse cache. Bounded, so this is not a growth path.
_PARSE_CACHE_MAX = 2


def _load() -> Dict[str, dict]:
    """The verdict map, stale entries dropped IN MEMORY (the file is rewritten on
    the next note, so a read never pays a write).

    The parse is content-keyed (`_PARSE_CACHE`): the bytes are still read — one
    stat-sized file — but `json.loads` and the freshness filter only run when the
    content hash changes. The returned dict is the shared, already-filtered map,
    so callers must not mutate it.
    """
    try:
        data = _path().read_bytes()
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001 - a lost verdict map restarts classification
        logger.debug("upstream: verdict map unreadable", exc_info=True)
        return {}
    key = hashlib.sha256(data).hexdigest()
    with _PARSE_CACHE_LOCK:
        cached = _PARSE_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        raw = json.loads(data.decode("utf-8"))
    except Exception:  # noqa: BLE001 - a lost verdict map restarts classification
        logger.debug("upstream: verdict map unreadable", exc_info=True)
        return {}
    if not isinstance(raw, dict):
        return {}
    parsed = {name: body for name, body in raw.items() if _fresh(body)}
    with _PARSE_CACHE_LOCK:
        if len(_PARSE_CACHE) >= _PARSE_CACHE_MAX:
            _PARSE_CACHE.clear()
        _PARSE_CACHE[key] = parsed
    return parsed


def note_unavailable(platform: str, vid: str, reason: str) -> None:
    """Persist "nobody can warm this row, and here is why" for the TTL."""
    if not vid:
        return
    try:
        with _LOCK:
            # `dict(...)`: `_load()` hands back the shared parse-cache map, and a
            # writer mutating it would make the cache disagree with the file.
            rows = dict(_load())
            rows[_key(platform, vid)] = {"ts": time.time(), "reason": str(reason or "")}
            path = _path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - a verdict write must never fail its caller
        logger.debug("upstream: could not record terminal verdict", exc_info=True)


def unavailable_reason(platform: str, vid: str) -> str:
    """The fresh reason this row is terminal, or "" — disk only, no network."""
    if not vid:
        return ""
    entry = _load().get(_key(platform, vid))
    return str((entry or {}).get("reason") or "") if entry else ""


def unavailable_keys() -> frozenset:
    """The fresh terminal keys, in `build_plan`'s vocabulary (`kick_<vid>`).

    The plan skips these rows AND does not spend one of the `PLAN_PER_PLATFORM`
    slots on them, exactly like a still-recording row: the next warmable VOD
    fills the slot instead.
    """
    return frozenset(_load())


def forget(platform: str, vid: str) -> None:
    """Drop a verdict (a head landed, or an operator proved the row warmable)."""
    try:
        with _LOCK:
            rows = dict(_load())  # `_load()` returns the shared parse-cache map
            if rows.pop(_key(platform, vid), None) is not None:
                path = _path()
                tmp = path.with_suffix(".part")
                tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - a verdict drop must never fail its caller
        logger.debug("upstream: could not drop terminal verdict", exc_info=True)
