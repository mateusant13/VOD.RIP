"""How many requests are inside the API RIGHT NOW, and on which route family.

MEASURED 2026-11-09 (receipt `runs/TC-20261109-stutter-worker-cap.md` §14a): the warm
gate's `held` cell read 20-30 s for entries that no server thread was holding —
py-spy on the API during a run found ZERO threads inside `archive_db`/sqlite3 in 18 of
20 dumps, with the other 2 in the asyncio proactor poll. A browser-side pending fetch
and a server-held one look identical from the page, so the number that decides "who is
holding this" has to come FROM the server.

Two surfaces, one counter:
  * `X-Vodrip-Inflight` on every response — the count at the moment that request was
    being served, so a client can attribute a slow fetch without a second call;
  * `GET /api/preview/inflight` — the same number plus the per-prefix breakdown.

The cost is two dict operations per request (enter/exit) and one header. It is a
counter, not a span: no clock is read, nothing is allocated per request beyond the
existing response object.
"""

from __future__ import annotations

import threading
from typing import Dict

_lock = threading.Lock()
_active: Dict[str, int] = {}
_total = 0

# Route families a person waits on. Anything else is folded into "other" so the
# breakdown stays a fixed handful of keys instead of one per URL.
_PREFIXES = (
    "/api/preview/",
    "/api/channel/",
    "/api/search",
    "/api/info",
    "/api/download",
    "/api/health",
)


def family_for(path: str) -> str:
    for prefix in _PREFIXES:
        if path.startswith(prefix):
            return prefix.rstrip("/")
    return "other"


def enter(path: str) -> str:
    """Record one request entering. Returns the family (the caller passes it to exit)."""
    global _total
    family = family_for(path)
    with _lock:
        _total += 1
        _active[family] = _active.get(family, 0) + 1
    return family


def exit(family: str) -> None:  # noqa: A001 - the name says what it does
    global _total
    with _lock:
        if _total > 0:
            _total -= 1
        left = _active.get(family, 0) - 1
        if left > 0:
            _active[family] = left
        else:
            _active.pop(family, None)


def snapshot() -> Dict[str, object]:
    """The count right now. Cheap enough to serve on every status poll."""
    with _lock:
        return {"total": _total, "by_family": dict(_active)}
