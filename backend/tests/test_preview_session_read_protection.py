"""A preview session that is still being READ is never destroyed.

Measured defect (runs/TC-20261022-vodrip-live-stall.md): the live popup streamed
from a session while the warm wave kept creating new ones. Two paths destroyed
it underneath the player — an explicit `DELETE` (3 s grace, timer fires
regardless of reads) and the soft LRU (`LRU_SIZE_HARD_LIMIT = 12`, victims picked
by `last_access` with no idle test). Every later segment 404'd, the `<video>`
fired `emptied` and never recovered: the owner's "nada que eu clico como preview
carrega de verdade".

These tests pin the rule both paths must obey, and the ceiling that stops
protection from becoming a leak.
"""
from __future__ import annotations

import os
import secrets
import tempfile
import time
from pathlib import Path

os.environ.setdefault(
    "VODRIP_ARCHIVE_DB",
    str(Path(tempfile.mkdtemp(prefix="preview-protect-")) / "archive.db"),
)
os.environ.setdefault(
    "VODRIP_APP_DATA", str(Path(tempfile.mkdtemp(prefix="preview-protect-app-")))
)
os.environ.setdefault(
    "VODRIP_DATA_DIR", str(Path(tempfile.mkdtemp(prefix="preview-protect-data-")))
)

import pytest  # noqa: E402

from services.preview import session as preview_session  # noqa: E402
from services.preview.session import (  # noqa: E402
    _MAX_SESSIONS,
    _SESSION_CLOSED_MAX_LINGER_SEC,
    _SESSION_READ_PROTECT_SEC,
    PreviewManager,
    PreviewSession,
)


class _NoTimer:
    """Stand-in for threading.Timer: these tests drive the reaper explicitly.

    A real timer would fire 3 s into the test and race the assertions; the
    behaviour under test is the DECISION to re-arm or wipe, not the clock.
    """

    def __init__(self, *args, **kwargs):
        self.daemon = False
        self.args = args

    def start(self):
        return None


@pytest.fixture()
def manager(monkeypatch, tmp_path):
    monkeypatch.setattr(preview_session.threading, "Timer", _NoTimer)
    m = PreviewManager()
    m._sessions.clear()
    m._max_sessions = 12
    return m


def _session(manager, *, age_sec: float = 0.0, closed: bool = False) -> PreviewSession:
    sid = secrets.token_hex(8)
    cache_dir = Path(tempfile.gettempdir()) / "vodrip-preview-protect" / sid
    cache_dir.mkdir(parents=True, exist_ok=True)
    s = PreviewSession(
        session_id=sid,
        vod_url="https://x/watch/1",
        master_url=f"/api/preview/hls/{sid}/master.m3u8",
        entry_url="https://x/p.mp4",
        platform="Twitch",
        cache_dir=cache_dir,
        kind="hls",
        is_live=True,
    )
    s.last_access = time.time() - age_sec
    if closed:
        s.closed = True
        s.closed_at = time.time() - age_sec
    manager._sessions[sid] = s
    return s


# --- the DELETE path ------------------------------------------------------

def test_delete_keeps_answering_while_the_player_is_still_reading(manager):
    """RED before the fix: `delete_session` armed a 3 s timer and the wipe ran
    even though the player was mid-stream, so the next segment 404'd."""
    s = _session(manager)
    assert manager.delete_session(s.session_id) is True

    # The player keeps fetching: it is still there, and the read is recorded.
    for _ in range(3):
        assert manager.get_session(s.session_id) is not None
        assert time.time() - manager._sessions[s.session_id].last_access < 1.0

    # The reaper must NOT wipe a session read within the protect window.
    manager._finalize_delete(s.session_id)
    assert manager.get_session(s.session_id) is not None


def test_closed_session_is_wiped_once_the_reads_stop(manager):
    """The other side of the rule: protection is idle-based, not immortal."""
    s = _session(manager)
    manager.delete_session(s.session_id)
    stale = time.time() - _SESSION_READ_PROTECT_SEC - 1
    s.last_access = stale
    s.closed_at = stale

    manager._finalize_delete(s.session_id)
    assert manager._sessions.get(s.session_id) is None


def test_closed_session_cannot_pin_its_cache_past_the_linger_ceiling(manager):
    """A leaked id that keeps polling must not keep a cache dir forever."""
    s = _session(manager)
    manager.delete_session(s.session_id)
    s.last_access = time.time()                      # still being read...
    s.closed_at = time.time() - _SESSION_CLOSED_MAX_LINGER_SEC - 1  # ...but old

    manager._finalize_delete(s.session_id)
    assert manager._sessions.get(s.session_id) is None


def test_cleanup_pass_uses_the_same_idle_rule_as_the_timer(manager):
    """Two reapers, one rule: `_cleanup_stale_sessions` must not be the quieter
    path that a DELETE can hide behind."""
    live = _session(manager, closed=True)
    idle = _session(manager, age_sec=_SESSION_READ_PROTECT_SEC + 1, closed=True)

    manager._cleanup_stale_sessions()

    assert manager._sessions.get(live.session_id) is not None
    assert manager._sessions.get(idle.session_id) is None


def test_get_session_touches_a_closed_session_so_the_reaper_can_see_the_read(manager):
    s = _session(manager, age_sec=5.0)
    manager.delete_session(s.session_id)
    s.last_access = time.time() - 5.0

    manager.get_session(s.session_id)

    assert time.time() - manager._sessions[s.session_id].last_access < 1.0


# --- the LRU path ---------------------------------------------------------

def test_lru_does_not_evict_a_warm_session_to_make_room(manager):
    """RED before the fix: creating one more session while 12 were hot evicted
    the coldest hot session — i.e. the one the user was watching."""
    hot = [_session(manager) for _ in range(12)]
    manager._enforce_session_lru_locked()
    assert len(manager._sessions) == 12

    _session(manager)  # the warm wave asks for one more
    manager._enforce_session_lru_locked()

    assert len(manager._sessions) == 13, "a hot session was evicted for a warm one"
    assert all(s.session_id in manager._sessions for s in hot)


def test_lru_evicts_the_coldest_idle_session_first(manager):
    cold = _session(manager, age_sec=_SESSION_READ_PROTECT_SEC + 60)
    for _ in range(12):
        _session(manager)

    manager._enforce_session_lru_locked()

    assert cold.session_id not in manager._sessions
    assert len(manager._sessions) == 12


def test_lru_hard_cap_still_bounds_memory(manager):
    """Protection must never become a leak: past `_MAX_SESSIONS` the coldest go
    regardless of how recently they were read."""
    for _ in range(_MAX_SESSIONS + 5):
        _session(manager)

    manager._enforce_session_lru_locked()

    assert len(manager._sessions) == _MAX_SESSIONS
