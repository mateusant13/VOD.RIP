"""One question background work must ask: is the owner using the app?

Measured 2026-10-20 on the live app. A cold preview click that resolves in
**2.6 s** in isolation answered in **8-23 s** inside the app, with py-spy
catching, at the same moment: eight ``innertube_*`` threads doing
``ssl_wrap_socket`` and InnerTube POSTs, ``archive-scheduler`` inside a yt-dlp
YouTube-tab extraction, and ``yt-display-warm`` inside
``yt_dlp/extractor/youtube/_video.py`` - several of them holding the GIL.

None of that work was wrong; it just started at the same instant as the click.
The rule this module encodes is narrow and deliberate:

    the owner outranks the archive.

``mark_user_activity()`` is called by the routes a person waits on.
Background chokepoints call ``wait_until_idle()`` before starting more work, or
consult ``user_is_active()`` to shrink their own per-pass budgets.

Deliberately tiny and dependency-free: it imports nothing from the app, never
holds a lock across work, and never raises. Background work that cannot import
it must keep working exactly as before.
"""
from __future__ import annotations


import logging

import threading
import time

logger = logging.getLogger(__name__)

# How long after the last user action the app still counts as "in use". Long
# enough to cover a click plus the playlist/segment burst that follows it,
# short enough that a background pass is not starved by a stray request.
QUIET_SEC = 8.0

_lock = threading.Lock()
_last_active = 0.0


def mark_user_activity() -> None:
    """Record that a person is waiting on the app right now. Never raises.

    The class this process runs at is NOT toggled here: `services.hidden_spawn`
    owns it (the API raises itself to ABOVE_NORMAL once at startup and keeps it
    there), so a click only needs to be recorded for `user_is_active`.
    """
    global _last_active
    try:
        with _lock:
            _last_active = time.monotonic()
    except Exception:  # noqa: BLE001 - a gate must never fail a request
        logger.debug("user_activity: swallowed in a best-effort path", exc_info=True)


def seconds_since_user_activity() -> float:
    """Seconds since the last marked action, or ``inf`` if none yet."""
    with _lock:
        last = _last_active
    if last <= 0.0:
        return float("inf")
    return max(0.0, time.monotonic() - last)


def user_is_active(quiet_sec: float = QUIET_SEC) -> bool:
    return seconds_since_user_activity() < quiet_sec


def wait_until_idle(
    *,
    quiet_sec: float = QUIET_SEC,
    max_wait_s: float = 120.0,
    poll_s: float = 0.5,
    stop: threading.Event | None = None,
) -> bool:
    """Block until the owner has been quiet for ``quiet_sec``.

    Returns True when background work may start now, False when ``max_wait_s``
    or ``stop`` ended the wait first. **Bounded on purpose**: callers proceed
    anyway (or skip this round), because the archive still has to advance when
    someone simply leaves the app open - a gate that can starve the archive is
    a bug, not caution.
    """
    deadline = time.monotonic() + max_wait_s
    while True:
        if stop is not None and stop.is_set():
            return False
        if not user_is_active(quiet_sec):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)


def reset_for_tests() -> None:
    """Clear the stamp so a test starts from "nobody is using the app"."""
    global _last_active
    with _lock:
        _last_active = 0.0
    global _transcribe_paused
    _transcribe_paused = False


# ─── Owner-controlled pause of TRANSCRIPTION work ───────────────────────────
# Owner order 2026-11-24: the switch stops ASR models and ffmpeg media work,
# NOT chat backfill. Verbatim: *"como assim vod sem wave? o transcricao tu ta
# contando tambem historico de chat, que e super barato de conseguir e que nao
# depende de modelos locais?"* Chat backfill is cheap network-only work and is
# the ONLY source of the chat heat waves in the UI, so it keeps running along
# with warm passes and prefetch while transcription is paused.
#
# The rule is narrow on purpose: this stops the model-heavy work the USER did
# not ask for; it never stops a request a click caused (a preview, a download,
# a search), and it never cancels a job in flight — only the next claim/top-up.
_transcribe_paused: bool | None = None
# One `os.stat` per claim attempt (mtime compare) is what makes a toggle from
# the UI reach a supervisor that never received the in-memory switch.
_pause_file_state: tuple[float, bool] | None = None


def _persisted_pause() -> bool | None:
    """The owner's switch as written to settings.json, or None when unreadable.

    MEASURED 2026-11-24 (owner: *"eu quero pausado, até que eu peça"*): the
    switch lived in ONE process's memory. The API saved it and called
    `set_transcribe_paused`, and every other process that runs background work —
    `worker_server`, its `archive_transcribe --once` child — had its own copy at
    the default False, so the pause changed nothing there: the supervisor kept
    respawning the child (1 653.6 MB of model reads each time) and the child
    kept claiming rows. Reading the file the API writes is what makes one
    switch mean one machine.
    """
    global _pause_file_state
    try:
        from services.settings import _get_appdata_dir

        path = _get_appdata_dir() / "settings.json"
        mtime = path.stat().st_mtime
    except Exception:  # noqa: BLE001 - a switch must never break background work
        return None
    cached = _pause_file_state
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        import json

        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if "transcribe_paused" in data:
            value = data["transcribe_paused"]
        else:
            # Migration reader only: services.settings rewrites this legacy key
            # on load; a detached process can still meet the old file first.
            value = data.get("background_paused")
        paused = bool(value)
    except Exception:  # noqa: BLE001 - a half-written file is not a switch
        return None
    _pause_file_state = (mtime, paused)
    return paused


def set_transcribe_paused(paused: bool) -> None:
    """Owner switch. Called by the settings save and at startup. Never raises."""
    global _transcribe_paused
    try:
        _transcribe_paused = bool(paused)
        logger.info("transcription %s by owner", "PAUSED" if _transcribe_paused else "resumed")
    except Exception:  # noqa: BLE001 - a switch must never fail a request
        logger.debug("user_activity: pause switch swallowed", exc_info=True)


def transcribe_paused() -> bool:
    """True when the owner paused model-heavy transcription work.

    ASR/ffmpeg chokepoints ask this BEFORE starting a unit of work; chat
    backfill, warm passes and prefetch must never consult it.

    A process that received the switch directly answers from memory. A process
    that did not (a detached supervisor, a `--once` child) answers from the
    persisted setting — see `_persisted_pause` for why that fallback exists.
    """
    if _transcribe_paused is not None:
        return _transcribe_paused
    persisted = _persisted_pause()
    return bool(persisted)
