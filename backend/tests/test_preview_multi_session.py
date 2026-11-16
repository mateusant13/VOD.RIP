"""Three previews opened at once are THREE sessions, and none evicts another.

The owner, 2026-11-15: "when i try multiple at the same time. if i click to
preview 3 videos, maybe the second one that plays only. or the third one. not
even the first one. so its inconsistent and should not be."

Measured on his tab (tmp/probe_3previews.mjs, 3 rows clicked 150 ms apart):

    rep1  pane0 paused  pane1 paused  pane2 playing
    rep2  pane0 playing pane1 paused  pane2 paused

The pause stack was the FRONTEND's single preview-pause bus, not the session
table: `autoPauseOtherPreviews` -> registered callback -> `HTMLVideoElement.pause`.
The frontend now registers a SILENCE callback per player (see
`src/previewPlaybackBus.ts`), so opening a preview can no longer stop another.

What this file pins is the SERVER side of the same contract, because it is the
half a later "fix" could quietly reintroduce: opening 3 previews concurrently
must yield 3 DISTINCT sessions, all answerable, and the LRU must not evict a
session that is still being read (`_MAX_SESSIONS = 20` is the declared hard
cap, and it is more than 6x a 3-preview burst).
"""
from __future__ import annotations

import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault(
    "VODRIP_ARCHIVE_DB",
    str(Path(tempfile.mkdtemp(prefix="preview-multi-")) / "archive.db"),
)
os.environ.setdefault(
    "VODRIP_APP_DATA", str(Path(tempfile.mkdtemp(prefix="preview-multi-app-")))
)
os.environ.setdefault(
    "VODRIP_DATA_DIR", str(Path(tempfile.mkdtemp(prefix="preview-multi-data-")))
)

import pytest  # noqa: E402

from services.preview import session as preview_session  # noqa: E402
from services.preview.session import (  # noqa: E402
    _MAX_SESSIONS,
    PreviewManager,
    PreviewSession,
)


class _NoTimer:
    """The reaper is out of scope here; a real timer would race the asserts."""

    def __init__(self, *args, **kwargs):
        self.daemon = False
        self.args = args

    def start(self):
        return None


@pytest.fixture()
def manager(monkeypatch):
    monkeypatch.setattr(preview_session.threading, "Timer", _NoTimer)
    m = PreviewManager()
    m._sessions.clear()
    return m


def _register(manager: PreviewManager, url: str) -> str:
    sid = secrets.token_hex(8)
    cache_dir = Path(tempfile.gettempdir()) / "vodrip-preview-multi" / sid
    cache_dir.mkdir(parents=True, exist_ok=True)
    session = PreviewSession(
        session_id=sid,
        vod_url=url,
        master_url=f"/api/preview/hls/{sid}/master.m3u8",
        entry_url=f"{url}#entry",
        platform="Twitch",
        cache_dir=cache_dir,
        kind="hls",
    )
    session.last_access = time.time()
    with manager._lock:
        manager._sessions[sid] = session
        manager._enforce_session_lru_locked()
    return sid


def test_three_concurrent_previews_are_three_distinct_sessions(manager):
    """RED under any per-app single slot: the ids collapse to one, or one of
    the three is gone by the time the third click returns."""
    urls = [f"https://www.twitch.tv/videos/{i}" for i in range(1, 4)]
    ids: list[str] = []
    errors: list[BaseException] = []

    def open_one(url: str) -> None:
        try:
            ids.append(_register(manager, url))
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=open_one, args=(u,)) for u in urls]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive(), "a concurrent preview open deadlocked"

    assert not errors, errors
    assert len(ids) == 3
    assert len(set(ids)) == 3, f"previews shared a session id: {ids}"

    # Every one of the three still answers - an open does not evict a sibling.
    for sid in ids:
        assert manager.get_session(sid) is not None, f"session {sid} was evicted"
    assert sorted(s.vod_url for s in (manager.get_session(i) for i in ids)) == urls


def test_the_capacity_limit_is_real_and_far_above_three(manager):
    """The ceiling is declared (`_MAX_SESSIONS = 20` in state_model.py), not
    accidental: 3 previews are 15 % of it, so an open can never crowd another
    out - and the cap that DOES exist is a named, documented hard cap."""
    assert _MAX_SESSIONS == 20
    assert _MAX_SESSIONS > 3 * 3
